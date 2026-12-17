"""
cip3_engine.py
==============
Motor de Cálculo de Cobertura de Tinta por Zonas y Generación CIP3 / PPF (Print Production Format)
para Preajuste de Tinteros en Máquina Offset y Digital.

Desarrollado para:
- CPIFP Salesianos Urnieta LHIPI
- CIFP Mendizabala LHII
- Departamento de Educación del Gobierno Vasco (Eusko Jaurlaritza)

Norma y Especificación Técnica:
- CIP3 / CIP4 Print Production Format (PPF) v3.0
- División estándar: 16, 24 o 32 llaves de tintero longitudinales (eje de cilindro)
- Estimación de consumo de tinta según superficie, tirada y peso de película (g/m²)
- Detección de zonas secas sin aporte de tinta (peligro de fricción/quemado de rodillos)
"""

from __future__ import annotations
import os
import time
import math
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

import pymupdf
from security_limits import bounded_render_dpi, release_pdf_memory
import numpy as np
from PIL import Image
from pdf_utils import atomic_output, iter_resources
from security_limits import MAX_RENDER_PIXELS, MAX_RENDER_EDGE
import pikepdf


# Factores de peso de capa de tinta estándar (g/m² a 100% de cobertura)
INK_FILM_WEIGHT = {
    "coated": 1.20,       # Papel estucado (Offset comercial estándar)
    "uncoated": 0.95,     # Papel no estucado / Offset natural (mayor absorción)
    "newspaper": 0.85,    # Papel prensa (rotativa)
    "carton": 1.30        # Cartoncillo para packaging
}


def _calc_ink_opening(cov: float) -> float:
    """Recommended ink key opening % with minimum 2.5% lubrication floor."""
    if cov <= 0.05:
        return 2.5
    return round(min(100.0, 3.5 + cov * 1.15), 1)


def _collect_spot_names_on_page(page: pikepdf.Page) -> List[str]:
    """Return sorted unique non-process spot ink names referenced on a PDF page."""
    process = {"Cyan", "Magenta", "Yellow", "Black", "All", "None"}
    names: set[str] = set()
    seen_forms: set[tuple[int, int]] = set()

    def scan_res(res_obj):
        if not hasattr(res_obj, "get"):
            return
        cs_dict = res_obj.get("/ColorSpace")
        if hasattr(cs_dict, "items"):
            for cs_v in cs_dict.values():
                if not isinstance(cs_v, pikepdf.Array) or len(cs_v) < 2:
                    continue
                cs_type = str(cs_v[0])
                if cs_type == "/Separation":
                    s_name = str(cs_v[1]).lstrip("/")
                    if s_name and s_name not in process:
                        names.add(s_name)
                elif cs_type == "/DeviceN" and isinstance(cs_v[1], pikepdf.Array):
                    for n in cs_v[1]:
                        s_name = str(n).lstrip("/")
                        if s_name and s_name not in process:
                            names.add(s_name)
        xobjs = res_obj.get("/XObject")
        if hasattr(xobjs, "values"):
            for xo in xobjs.values():
                if isinstance(xo, pikepdf.Stream) and str(xo.get("/Subtype", "")) == "/Form":
                    objgen = xo.objgen
                    if objgen in seen_forms:
                        continue
                    seen_forms.add(objgen)
                    scan_res(xo.get("/Resources"))

    scan_res(page.get("/Resources"))
    return sorted(names)


def _extract_spot_hex_color(pdf: pikepdf.Pdf, page: pikepdf.Page, spot_name: str) -> str:
    """Resolve an approximate sRGB hex swatch for a spot color from its PDF alternate transform."""
    import io
    seen_forms: set[tuple[int, int]] = set()

    def find_cs(res_obj):
        if not hasattr(res_obj, "get"):
            return None
        cs_dict = res_obj.get("/ColorSpace")
        if hasattr(cs_dict, "items"):
            for cs_v in cs_dict.values():
                if isinstance(cs_v, pikepdf.Array) and len(cs_v) >= 4 and str(cs_v[0]) == "/Separation":
                    if str(cs_v[1]).lstrip("/") == spot_name:
                        return cs_v
        xobjs = res_obj.get("/XObject")
        if hasattr(xobjs, "values"):
            for xo in xobjs.values():
                if isinstance(xo, pikepdf.Stream) and str(xo.get("/Subtype", "")) == "/Form":
                    if xo.objgen in seen_forms:
                        continue
                    seen_forms.add(xo.objgen)
                    found = find_cs(xo.get("/Resources"))
                    if found is not None:
                        return found
        return None

    cs_arr = find_cs(page.get("/Resources"))
    if cs_arr is None:
        return "#6366f1"
    try:
        with pikepdf.new() as swatch_pdf:
            sp = swatch_pdf.add_blank_page(page_size=(10, 10))
            alt_cs = swatch_pdf.copy_foreign(cs_arr[2]) if isinstance(cs_arr[2], (pikepdf.Stream, pikepdf.Array, pikepdf.Dictionary)) else cs_arr[2]
            tint_fn = swatch_pdf.copy_foreign(cs_arr[3]) if isinstance(cs_arr[3], (pikepdf.Stream, pikepdf.Dictionary)) else cs_arr[3]
            sp.Resources = pikepdf.Dictionary(
                ColorSpace=pikepdf.Dictionary(Sp=pikepdf.Array([
                    pikepdf.Name.Separation, cs_arr[1], alt_cs, tint_fn
                ]))
            )
            sp.Contents = swatch_pdf.make_stream(b"/Sp cs 1 scn 0 0 10 10 re f")
            buf = io.BytesIO()
            swatch_pdf.save(buf)
        with pymupdf.open(stream=buf.getvalue(), filetype="pdf") as sdoc:
            pix = sdoc[0].get_pixmap(colorspace=pymupdf.csRGB, alpha=False)
            r, g, b = pix.samples[0], pix.samples[1], pix.samples[2]
            return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return "#6366f1"


def _rewrite_spots_for_isolation(
    pdf: pikepdf.Pdf,
    silence_names: set[str],
    target_spot: Optional[str] = None,
) -> None:
    """Silence spot plates in silence_names (0% CMYK) and optionally map target_spot to [1,1,0,1] CMYK."""
    zero_fn = pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[0, 0, 0, 0], N=1)
    mark_fn = pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[1, 1, 0, 1], N=1)

    for _p_idx, res in iter_resources(pdf):
        cs_dict = res.get("/ColorSpace")
        if not hasattr(cs_dict, "items"):
            continue
        for cs_key, cs_v in list(cs_dict.items()):
            if not isinstance(cs_v, pikepdf.Array) or len(cs_v) < 4:
                continue
            cs_type = str(cs_v[0])
            if cs_type == "/Separation":
                s_name = str(cs_v[1]).lstrip("/")
                if target_spot and s_name == target_spot:
                    cs_dict[cs_key] = pikepdf.Array([
                        pikepdf.Name.Separation, cs_v[1], pikepdf.Name.DeviceCMYK, mark_fn
                    ])
                elif s_name in silence_names:
                    cs_dict[cs_key] = pikepdf.Array([
                        pikepdf.Name.Separation, cs_v[1], pikepdf.Name.DeviceCMYK, zero_fn
                    ])
            elif cs_type == "/DeviceN" and isinstance(cs_v[1], pikepdf.Array):
                dev_names = [str(n).lstrip("/") for n in cs_v[1]]
                if target_spot and target_spot in dev_names:
                    idx = dev_names.index(target_spot)
                    n_comps = len(dev_names)
                    c1 = [1, 1, 0, 1]
                    # Build PostScript calculator (Type 4) selecting component idx -> [c, c, 0, c]
                    pops_before = "pop " * (n_comps - 1 - idx)
                    pops_after = "exch pop " * idx
                    ps_code = f"{{ {pops_before}{pops_after}dup dup 0 exch }}".encode("ascii")
                    fn4 = pdf.make_stream(ps_code)
                    fn4[pikepdf.Name.FunctionType] = 4
                    fn4[pikepdf.Name.Domain] = [0, 1] * n_comps
                    fn4[pikepdf.Name.Range] = [0, 1, 0, 1, 0, 1, 0, 1]
                    cs_dict[cs_key] = pikepdf.Array([
                        pikepdf.Name.DeviceN, cs_v[1], pikepdf.Name.DeviceCMYK, fn4
                    ])
                elif any(dn in silence_names for dn in dev_names):
                    n_comps = len(dev_names)
                    ps_code = ("{ " + ("pop " * n_comps) + "0 0 0 0 }").encode("ascii")
                    fn4 = pdf.make_stream(ps_code)
                    fn4[pikepdf.Name.FunctionType] = 4
                    fn4[pikepdf.Name.Domain] = [0, 1] * n_comps
                    fn4[pikepdf.Name.Range] = [0, 1, 0, 1, 0, 1, 0, 1]
                    cs_dict[cs_key] = pikepdf.Array([
                        pikepdf.Name.DeviceN, cs_v[1], pikepdf.Name.DeviceCMYK, fn4
                    ])


def calculate_ink_zone_coverage(
    pdf_path: str,
    page_number: int = 0,
    num_zones: int = 32,
    run_length: int = 1000,
    paper_type: str = "coated"
) -> Dict[str, Any]:
    """
    Calcula el porcentaje de cobertura de tinta CMYK por franjas longitudinales (zonas de tintero)
    a lo largo del ancho del pliego y estima el consumo total de tinta para la tirada especificada.
    
    Retorna un diccionario con:
    - Metadatos del pliego (ancho, alto en mm y pt, superficie en m²)
    - Coberturas medias globales por color (%)
    - Estimación de consumo en gramos y kilogramos (C, M, Y, K)
    - Desglose por zona (1 a num_zones): ancho, % de cobertura y % de apertura recomendada
    - Alertas técnicas de fricción en rodillos para zonas sin tinta
    """
    if num_zones not in (16, 24, 32):
        raise ValueError("Selecciona 16, 24 o 32 zonas de tintero.")
    if not 1 <= run_length <= 10_000_000:
        raise ValueError("La tirada debe estar entre 1 y 10.000.000 ejemplares.")
    with pymupdf.open(pdf_path) as doc:
        if not 0 <= page_number < len(doc):
            raise ValueError("Página de cálculo CIP3 fuera de rango.")
        page = doc[page_number]
        w_pt, h_pt = page.rect.width, page.rect.height
        render_dpi = bounded_render_dpi(page.rect, 72)
        bleed_frac: Optional[Tuple[float, float, float, float]] = None
        bleed = page.bleedbox
        if bleed and not bleed.is_empty and w_pt > 0 and h_pt > 0:
            inter = bleed & page.rect
            if not inter.is_empty and inter.width > 1 and inter.height > 1 and (
                inter.width < w_pt - 0.5 or inter.height < h_pt - 0.5
            ):
                bleed_frac = (
                    max(0.0, (inter.x0 - page.rect.x0) / w_pt),
                    max(0.0, (inter.y0 - page.rect.y0) / h_pt),
                    min(1.0, (inter.x1 - page.rect.x0) / w_pt),
                    min(1.0, (inter.y1 - page.rect.y0) / h_pt),
                )

    spot_names: List[str] = []
    spot_hex_map: Dict[str, str] = {}
    try:
        with pikepdf.open(pdf_path) as pk_doc:
            if 0 <= page_number < len(pk_doc.pages):
                spot_names = _collect_spot_names_on_page(pk_doc.pages[page_number])[:8]
                for sn in spot_names:
                    spot_hex_map[sn] = _extract_spot_hex_color(pk_doc, pk_doc.pages[page_number], sn)
    except Exception:
        spot_names = []

    import io
    import subprocess
    import tempfile
    from PIL import Image
    from separations_viewer import (
        _collect_spot_names,
        _plate_has_significant_ink,
        _render_cmyk_pixmap_array,
        _save_pdf_to_bytes,
        _silence_spots_in_pdf,
    )

    with pikepdf.open(pdf_path) as pk_src:
        pk_single = pikepdf.new()
        pk_single.pages.append(pk_src.pages[page_number])
        pk_single.remove_unreferenced_resources()
        _silence_spots_in_pdf(pk_single, {"All"}, normalize_icc=False)
        single_no_all_bytes = _save_pdf_to_bytes(pk_single)

    arr: Optional[np.ndarray] = None
    spot_arrays: Dict[str, np.ndarray] = {}
    img_h = img_w = 0

    try:
        from font_vectorizer import find_ghostscript
        gs_bin = find_ghostscript()
    except Exception:
        gs_bin = None

    if gs_bin:
        gs_dpi = max(24, min(int(round(render_dpi)), 72))
        with tempfile.TemporaryDirectory(prefix="intelliprint_cip3_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            in_pdf = tmp_path / "page.pdf"
            in_pdf.write_bytes(single_no_all_bytes)
            out_pattern = tmp_path / "plate_%d.tif"
            cmd = [
                gs_bin,
                "-q",
                "-dNOPAUSE",
                "-dBATCH",
                "-dSAFER",
                f"-r{gs_dpi}",
                "-dOverrideICC=true",
                "-dMaxBitmap=50000000",
                "-sDEVICE=tiffsep",
                "-o",
                str(out_pattern),
                str(in_pdf),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            except Exception:
                proc = None
            if proc is not None and proc.returncode == 0:
                cmyk_planes: List[np.ndarray] = []
                ok_cmyk = True
                for gs_name in ("Cyan", "Magenta", "Yellow", "Black"):
                    tif_file = tmp_path / f"plate_1({gs_name}).tif"
                    if not tif_file.exists():
                        ok_cmyk = False
                        break
                    with Image.open(tif_file) as im:
                        ink = (255 - np.asarray(im, dtype=np.uint8)).copy()
                    cmyk_planes.append(ink)
                if ok_cmyk and len(cmyk_planes) == 4:
                    img_h, img_w = cmyk_planes[0].shape[:2]
                    arr = np.stack(cmyk_planes, axis=-1)
                    for sn in spot_names:
                        sp_file = tmp_path / f"plate_1({sn}).tif"
                        if sp_file.exists():
                            with Image.open(sp_file) as im_sp:
                                sp_ink = (255 - np.asarray(im_sp, dtype=np.uint8)).copy()
                            if sp_ink.shape[:2] == (img_h, img_w):
                                spot_arrays[sn] = sp_ink

    if arr is None:
        # Fallback con PyMuPDF normalizado (sin OutputIntents, sin /All, sin spots en CMYK)
        with pikepdf.open(io.BytesIO(single_no_all_bytes)) as pk_fb:
            fb_silence = _collect_spot_names(pk_fb) | {"All"}
            _silence_spots_in_pdf(pk_fb, fb_silence, normalize_icc=True)
            base_bytes = _save_pdf_to_bytes(pk_fb)
        arr, _ = _render_cmyk_pixmap_array(base_bytes, 0, dpi=int(round(render_dpi)), show_boxes=False, clip_to_bleed=False)
        img_h, img_w = arr.shape[:2]

        if spot_names:
            all_spots = set(spot_names)
            for sn in spot_names:
                try:
                    with pikepdf.open(io.BytesIO(single_no_all_bytes)) as pk_sp:
                        _rewrite_spots_for_isolation(pk_sp, silence_names=all_spots - {sn}, target_spot=sn)
                        _silence_spots_in_pdf(pk_sp, set(), normalize_icc=True)
                        sp_bytes = _save_pdf_to_bytes(pk_sp)
                    sp_arr, _ = _render_cmyk_pixmap_array(sp_bytes, 0, dpi=int(round(render_dpi)), show_boxes=False, clip_to_bleed=False)
                    if sp_arr.shape[:2] == arr.shape[:2]:
                        diff_c = np.maximum(0, sp_arr[..., 0].astype(np.int16) - arr[..., 0].astype(np.int16))
                        diff_m = np.maximum(0, sp_arr[..., 1].astype(np.int16) - arr[..., 1].astype(np.int16))
                        diff_k = np.maximum(0, sp_arr[..., 3].astype(np.int16) - arr[..., 3].astype(np.int16))
                        spot_arrays[sn] = np.maximum(diff_c, np.maximum(diff_m, diff_k)).clip(0, 255).astype(np.uint8)
                except Exception:
                    continue
                finally:
                    release_pdf_memory()

    del single_no_all_bytes
    if bleed_frac is not None and img_w > 0 and img_h > 0:
        bx0 = max(0, min(img_w - 1, int(round(bleed_frac[0] * img_w))))
        by0 = max(0, min(img_h - 1, int(round(bleed_frac[1] * img_h))))
        bx1 = max(bx0 + 1, min(img_w, int(round(bleed_frac[2] * img_w))))
        by1 = max(by0 + 1, min(img_h, int(round(bleed_frac[3] * img_h))))
        ink_roi = arr[by0:by1, bx0:bx1, :]
    else:
        ink_roi = arr

    active_process_plates: List[str] = []
    for ch_idx, ch_code in enumerate(("C", "M", "Y", "K")):
        if _plate_has_significant_ink(ink_roi[..., ch_idx]):
            active_process_plates.append(ch_code)
        else:
            arr[..., ch_idx] = 0

    w_mm = round(w_pt * 25.4 / 72.0, 1)
    h_mm = round(h_pt * 25.4 / 72.0, 1)
    sheet_area_m2 = (w_pt * 0.000352778) * (h_pt * 0.000352778)
    
    # Calcular cobertura media global
    global_c = float(np.mean(arr[..., 0]) / 255.0 * 100.0)
    global_m = float(np.mean(arr[..., 1]) / 255.0 * 100.0)
    global_y = float(np.mean(arr[..., 2]) / 255.0 * 100.0)
    global_k = float(np.mean(arr[..., 3]) / 255.0 * 100.0)
    
    film_w = INK_FILM_WEIGHT.get(paper_type, 1.20)
    
    # Consumo en gramos = Área(m²) * (Cobertura / 100) * film_weight(g/m²) * tirada
    cons_c_g = sheet_area_m2 * (global_c / 100.0) * film_w * run_length
    cons_m_g = sheet_area_m2 * (global_m / 100.0) * film_w * run_length
    cons_y_g = sheet_area_m2 * (global_y / 100.0) * film_w * run_length
    cons_k_g = sheet_area_m2 * (global_k / 100.0) * film_w * run_length
    
    # División por zonas (de izquierda a derecha: x=0 a x=img_w)
    zones = []
    zone_px_w = img_w / float(num_zones)
    zone_mm_w = round(w_mm / float(num_zones), 2)
    columns = np.mean(arr, axis=0)
    integral = np.vstack((np.zeros((1, 4)), np.cumsum(columns, axis=0)))

    def integrated_at(position):
        index = min(int(position), img_w)
        return integral[index] + (position - index) * columns[min(index, img_w - 1)]

    spot_integrals: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    for sn, s_arr in spot_arrays.items():
        s_cols = np.mean(s_arr, axis=0)
        s_int = np.concatenate(([0.0], np.cumsum(s_cols)))
        spot_integrals[sn] = (s_cols, s_int)

    for i in range(num_zones):
        x0, x1 = i * zone_px_w, min((i + 1) * zone_px_w, img_w)
        # Split boundary pixels proportionally, including pages narrower than 32 px.
        coverage = (integrated_at(x1) - integrated_at(x0)) / (x1 - x0) / 255 * 100
        zc, zm, zy, zk = map(float, coverage)

        op_c = _calc_ink_opening(zc)
        op_m = _calc_ink_opening(zm)
        op_y = _calc_ink_opening(zy)
        op_k = _calc_ink_opening(zk)

        zone_spots: Dict[str, Dict[str, float]] = {}
        for sn, (s_cols, s_int) in spot_integrals.items():
            idx0 = min(int(x0), img_w)
            idx1 = min(int(x1), img_w)
            v0 = s_int[idx0] + (x0 - idx0) * s_cols[min(idx0, img_w - 1)]
            v1 = s_int[idx1] + (x1 - idx1) * s_cols[min(idx1, img_w - 1)]
            z_sp = float((v1 - v0) / (x1 - x0) / 255.0 * 100.0)
            zone_spots[sn] = {
                "coverage": round(z_sp, 1),
                "opening": _calc_ink_opening(z_sp),
            }

        x_start_mm = round(i * zone_mm_w, 1)
        x_end_mm = round((i + 1) * zone_mm_w, 1) if i < num_zones - 1 else w_mm

        zones.append({
            "zone_index": i + 1,
            "x_start_mm": x_start_mm,
            "x_end_mm": x_end_mm,
            "width_mm": zone_mm_w,
            "c_coverage": round(zc, 1),
            "m_coverage": round(zm, 1),
            "y_coverage": round(zy, 1),
            "k_coverage": round(zk, 1),
            "c_opening": op_c,
            "m_opening": op_m,
            "y_opening": op_y,
            "k_opening": op_k,
            "spots": zone_spots,
            "is_dry_friction_risk": False
        })

    # Detectar zonas de fricción seca (rodillos desprotegidos)
    def _zone_total_cov(zone_item: Dict[str, Any]) -> float:
        base = zone_item["c_coverage"] + zone_item["m_coverage"] + zone_item["y_coverage"] + zone_item["k_coverage"]
        sp_sum = sum(v.get("coverage", 0.0) for v in (zone_item.get("spots") or {}).values())
        return base + sp_sum

    for i in range(num_zones):
        z = zones[i]
        total_cov = _zone_total_cov(z)
        if total_cov < 2.0:
            left_cov = _zone_total_cov(zones[i - 1]) if i > 0 else 0
            right_cov = _zone_total_cov(zones[i + 1]) if i < num_zones - 1 else 0
            if left_cov > 20.0 or right_cov > 20.0:
                z["is_dry_friction_risk"] = True

    spot_inks_summary: List[Dict[str, Any]] = []
    total_spot_g = 0.0
    for sn, s_arr in spot_arrays.items():
        g_cov = float(np.mean(s_arr) / 255.0 * 100.0)
        s_g = sheet_area_m2 * (g_cov / 100.0) * film_w * run_length
        total_spot_g += s_g
        spot_inks_summary.append({
            "name": sn,
            "hex_color": spot_hex_map.get(sn, "#6366f1"),
            "coverage_pct": round(g_cov, 1),
            "consumption_g": round(s_g, 1),
            "consumption_kg": round(s_g / 1000.0, 3),
        })

    total_all_g = cons_c_g + cons_m_g + cons_y_g + cons_k_g + total_spot_g

    return {
        "timestamp": datetime.now().isoformat(),
        "num_zones": num_zones,
        "run_length": run_length,
        "paper_type": paper_type,
        "paper_film_weight_g_m2": film_w,
        "sheet_info": {
            "width_mm": w_mm,
            "height_mm": h_mm,
            "width_pt": round(w_pt, 1),
            "height_pt": round(h_pt, 1),
            "area_m2": round(sheet_area_m2, 4),
            "zone_width_mm": zone_mm_w
        },
        "coverage_summary": {
            "c": round(global_c, 1),
            "m": round(global_m, 1),
            "y": round(global_y, 1),
            "k": round(global_k, 1),
            "total_cmyk": round(global_c + global_m + global_y + global_k, 1)
        },
        "ink_consumption": {
            "run_length": run_length,
            "c_g": round(cons_c_g, 1),
            "m_g": round(cons_m_g, 1),
            "y_g": round(cons_y_g, 1),
            "k_g": round(cons_k_g, 1),
            "spots_g": round(total_spot_g, 1),
            "total_g": round(total_all_g, 1),
            "c_kg": round(cons_c_g / 1000.0, 3),
            "m_kg": round(cons_m_g / 1000.0, 3),
            "y_kg": round(cons_y_g / 1000.0, 3),
            "k_kg": round(cons_k_g / 1000.0, 3),
            "spots_kg": round(total_spot_g / 1000.0, 3),
            "total_kg": round(total_all_g / 1000.0, 3)
        },
        "spot_inks": spot_inks_summary,
        "active_process_plates": active_process_plates,
        "zones": zones
    }


# CIP3 PPF 3.0, sections 3.2, 3.4, 3.5 and 3.6:
# https://www.cip4.org/files/cip4/documents/CIP3%20PPF%20Spec%203.0.pdf
PPF_HEADER = b"%!PS-Adobe-3.0\n%%CIP3-File Version 3.0\n%%Creator: IntelliPrint PPF 3.0\n"


def is_current_ppf(path):
    """Invalidate the legacy files that contained invented ink-zone dictionaries."""
    try:
        with open(path, "rb") as stream:
            return stream.read(len(PPF_HEADER)) == PPF_HEADER
    except OSError:
        return False


def _ps_string(value):
    text = str(value)
    raw = text.encode("ascii") if text.isascii() else b"\xfe\xff" + text.encode("utf-16-be")
    # Escape every delimiter and non-printable byte, including CR and LF.
    return "(" + "".join(chr(b) if 32 <= b <= 126 and b not in (40, 41, 92)
                         else "\\%03o" % b for b in raw) + ")"


def _render_ppf_preview(page):
    """Render line art above 300 dpi in bounded tiles, then area-average to ~50.8 dpi."""
    rect = page.rect
    width = math.ceil(rect.width * 50.8 / 72)
    height = math.ceil(rect.height * 50.8 / 72)
    if width * height > MAX_RENDER_PIXELS or max(width, height) > MAX_RENDER_EDGE:
        raise ValueError("El pliego excede el tamaño admitido para exportar PPF.")
    # Six samples per preview pixel: >=304.8 dpi, without one huge native raster.
    sx, sy = width * 6 / rect.width, height * 6 / rect.height
    preview = Image.new("CMYK", (width, height))
    for y in range(0, height, 256):
        for x in range(0, width, 256):
            x1, y1 = min(x + 256, width), min(y + 256, height)
            clip = pymupdf.Rect(x * 6 / sx, y * 6 / sy, x1 * 6 / sx, y1 * 6 / sy)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(sx, sy), clip=clip,
                                  colorspace=pymupdf.csCMYK, alpha=False, annots=False)
            tile = Image.frombytes("CMYK", (pix.width, pix.height), pix.samples)
            tile = tile.crop((x * 6 - pix.x, y * 6 - pix.y,
                              x1 * 6 - pix.x, y1 * 6 - pix.y))
            preview.paste(tile.resize((x1 - x, y1 - y), Image.Resampling.BOX), (x, y))
    return preview


def _require_process_colors(pdf_path):
    """Do not silently flatten extra printing inks into a four-color PPF."""
    process = {"/Cyan", "/Magenta", "/Yellow", "/Black", "/All", "/None"}
    with pikepdf.open(pdf_path) as pdf:
        for _, resources in iter_resources(pdf):
            for cs in resources.get("/ColorSpace", {}).values():
                if not isinstance(cs, pikepdf.Array) or len(cs) < 2:
                    continue
                names = ([cs[1]] if str(cs[0]) == "/Separation" else
                         cs[1] if str(cs[0]) == "/DeviceN" else [])
                if any(str(name) not in process for name in names):
                    raise ValueError("El PPF CMYK requiere convertir primero las tintas planas a proceso.")


def generate_cip3_ppf(
    cip3_data: Dict[str, Any],
    output_ppf_path: str,
    job_id: str,
    job_title: str = "IntelliPrint_CIP3_Job",
    *,
    pdf_path: str | Path | None = None,
    page_number: int = 0,
    include_spots: bool = False,
) -> str:
    """Write one sheet/front with a real composite CMYK (+ optional spot inks) preview per PPF 3.0.

    Console-specific orientation, calibration and import compatibility must be
    verified on the target press. Zone openings remain estimates in the PDF report.
    """
    if pdf_path is None:
        raise ValueError("La exportación PPF necesita el PDF original del pliego.")
    if not include_spots:
        _require_process_colors(pdf_path)

    spot_names: List[str] = []
    if include_spots:
        try:
            with pikepdf.open(pdf_path) as pk_doc:
                if 0 <= page_number < len(pk_doc.pages):
                    spot_names = _collect_spot_names_on_page(pk_doc.pages[page_number])[:8]
        except Exception:
            spot_names = []

    with pymupdf.open(pdf_path) as doc:
        if not 0 <= page_number < len(doc):
            raise ValueError("Página PPF fuera de rango.")
        page = doc[page_number]
        w_pt, h_pt = page.rect.width, page.rect.height
        sheet = cip3_data["sheet_info"]
        if abs(w_pt - sheet["width_pt"]) > 0.1 or abs(h_pt - sheet["height_pt"]) > 0.1:
            raise ValueError("El PDF no coincide con las dimensiones del cálculo de cobertura.")
        if not spot_names:
            preview = _render_ppf_preview(page)
            width, height = preview.size
            raw_bytes = preview.tobytes()
            num_components = 4
            sep_names_ps = "(Cyan) (Magenta) (Yellow) (Black)"

    if spot_names:
        import io
        all_spots = set(spot_names)
        with pikepdf.open(pdf_path) as pk_src:
            if len(pk_src.pages) > 1:
                pk_single = pikepdf.new()
                pk_single.pages.append(pk_src.pages[page_number])
                pk_single.remove_unreferenced_resources()
                buf_single = io.BytesIO()
                pk_single.save(buf_single)
                single_bytes = buf_single.getvalue()
                buf_single.close()
                del pk_single, buf_single
            else:
                single_bytes = Path(pdf_path).read_bytes()

        with pikepdf.open(io.BytesIO(single_bytes)) as pk_base:
            _rewrite_spots_for_isolation(pk_base, silence_names=all_spots, target_spot=None)
            buf_base = io.BytesIO()
            pk_base.save(buf_base)
            base_bytes = buf_base.getvalue()
            buf_base.close()
            del buf_base
        with pymupdf.open(stream=base_bytes, filetype="pdf") as d_base:
            del base_bytes
            base_preview = _render_ppf_preview(d_base[0])
            width, height = base_preview.size
            base_arr = np.frombuffer(base_preview.tobytes(), dtype=np.uint8).reshape((height, width, 4)).copy()
            del base_preview
        release_pdf_memory()

        channels: List[np.ndarray] = [base_arr[..., 0], base_arr[..., 1], base_arr[..., 2], base_arr[..., 3]]
        kept_spots: List[str] = []
        for sn in spot_names:
            try:
                with pikepdf.open(io.BytesIO(single_bytes)) as pk_sp:
                    _rewrite_spots_for_isolation(pk_sp, silence_names=all_spots - {sn}, target_spot=sn)
                    buf_sp = io.BytesIO()
                    pk_sp.save(buf_sp)
                    sp_bytes = buf_sp.getvalue()
                    buf_sp.close()
                    del buf_sp
                with pymupdf.open(stream=sp_bytes, filetype="pdf") as d_sp:
                    del sp_bytes
                    sp_preview = _render_ppf_preview(d_sp[0])
                    sp_arr = np.frombuffer(sp_preview.tobytes(), dtype=np.uint8).reshape((height, width, 4))
                    diff_c = np.maximum(0, sp_arr[..., 0].astype(np.int16) - base_arr[..., 0].astype(np.int16))
                    diff_m = np.maximum(0, sp_arr[..., 1].astype(np.int16) - base_arr[..., 1].astype(np.int16))
                    diff_k = np.maximum(0, sp_arr[..., 3].astype(np.int16) - base_arr[..., 3].astype(np.int16))
                    channels.append(np.maximum(diff_c, np.maximum(diff_m, diff_k)).clip(0, 255).astype(np.uint8))
                    kept_spots.append(sn)
                    del sp_preview, sp_arr
            except Exception:
                continue
            finally:
                release_pdf_memory()
        del single_bytes, base_arr
        stacked = np.stack(channels, axis=-1)
        raw_bytes = stacked.tobytes()
        num_components = len(channels)
        sep_names_ps = " ".join(["(Cyan)", "(Magenta)", "(Yellow)", "(Black)"] + [_ps_string(s) for s in kept_spots])

    # Composite CMYK (+ optional spots) uses 0=no ink, 255=full ink; MuPDF has the same polarity.
    hex_data = raw_bytes.hex().upper()
    payload = ("\n".join(hex_data[i:i + 128] for i in range(0, len(hex_data), 128)) + "\n>").encode("ascii")
    body = f"""CIP3BeginSheet
/CIP3AdmJobName {_ps_string(job_title)} def
/CIP3AdmJobCode {_ps_string(job_id)} def
/CIP3AdmSheetName (Sheet_1) def
/CIP3AdmSoftware (IntelliPrint) def
/CIP3AdmCreationTime ({datetime.now().strftime('D:%Y%m%d%H%M%S')}) def
/CIP3AdmPrintVolume {max(1, int(cip3_data['run_length']))} def
/CIP3AdmPSExtent [{w_pt:.8f} {h_pt:.8f}] def
/CIP3AdmSeparationNames [{sep_names_ps}] def
/CIP3TransferFilmCurveData [0 0 1 1] def
/CIP3TransferPlateCurveData [0 0 1 1] def
CIP3BeginFront
CIP3BeginPreviewImage
/CIP3PreviewImageWidth {width} def
/CIP3PreviewImageHeight {height} def
/CIP3PreviewImageBitsPerComp 8 def
/CIP3PreviewImageComponents {num_components} def
/CIP3PreviewImageMatrix [{width} 0 0 {-height} 0 {height}] def
/CIP3PreviewImageResolution [{width * 72 / w_pt:.8f} {height * 72 / h_pt:.8f}] def
/CIP3PreviewImageEncoding /ASCIIHexDecode def
/CIP3PreviewImageCompression /None def
/CIP3PreviewImageDataSize {len(payload)} def
CIP3PreviewImage
"""
    with atomic_output(output_ppf_path) as temporary:
        with open(temporary, "wb") as stream:
            stream.write(PPF_HEADER)
            stream.write(body.encode("ascii"))
            stream.write(payload)
            stream.write(b"\nCIP3EndPreviewImage\nCIP3EndFront\nCIP3EndSheet\n%%CIP3EndOfFile\n")
    return output_ppf_path


def generate_cip3_pdf_sheet(
    cip3_data: Dict[str, Any],
    output_pdf_path: str,
    job_id: str,
    job_title: str = "Trabajo de Impresión"
) -> str:
    """
    Genera la Ficha Técnica de Ajuste de Tinteros CIP3 en PDF A4 horizontal para el maquinista.
    Diseño visual con cabecera institucional, métricas de consumo en kg, gráfico de barras y tabla de apertura de llaves.
    """
    # A4 horizontal (841.89 x 595.28 pt)
    w_pt = 841.89
    h_pt = 595.28
    
    doc = pymupdf.open()
    page = doc.new_page(width=w_pt, height=h_pt)
    
    teal_dark = (0.05, 0.15, 0.25)
    teal_brand = (0.05, 0.58, 0.53)
    gray_bg = (0.96, 0.97, 0.98)
    gray_border = (0.82, 0.86, 0.90)
    
    # 1. Cabecera corporativa unificada
    from pdf_utils import draw_standard_report_header

    draw_standard_report_header(
        page,
        title="FICHA TÉCNICA CIP3 · TINTEROS",
        subtitle_1=f"Hoja de consumos y apertura de llaves (Zonas 1 a {cip3_data['num_zones']})",
        subtitle_2=f"Trabajo: {job_title}  |  ID: {job_id[:12]}",
    )
    page.draw_line(pymupdf.Point(0, 70), pymupdf.Point(w_pt, 70), color=teal_brand, width=2.0)
    
    # 2. Tarjetas de Resumen de Trabajo y Consumo (Fila superior)
    sheet = cip3_data["sheet_info"]
    ink = cip3_data["ink_consumption"]
    cov = cip3_data["coverage_summary"]
    
    # Caja Metadatos
    page.draw_rect(pymupdf.Rect(36, 82, 260, 155), fill=gray_bg, color=gray_border, width=0.8)
    page.insert_text(pymupdf.Point(46, 98), "DATOS DE PRODUCCIÓN", fontsize=8.5, fontname="helv", color=(0.1, 0.2, 0.3))
    page.insert_text(pymupdf.Point(46, 113), f"• Pliego de Entrada: {sheet['width_mm']} x {sheet['height_mm']} mm", fontsize=7.5, fontname="helv")
    page.insert_text(pymupdf.Point(46, 126), f"• Tirada Programada: {ink['run_length']:,} pliegos", fontsize=7.5, fontname="helv")
    page.insert_text(pymupdf.Point(46, 139), f"• Tipo de Papel: {cip3_data['paper_type'].capitalize()} ({cip3_data['paper_film_weight_g_m2']} g/m²)", fontsize=7.5, fontname="helv")
    page.insert_text(pymupdf.Point(46, 150), f"• Llaves de Tintero: {cip3_data['num_zones']} zonas ({sheet['zone_width_mm']} mm/zona)", fontsize=7.5, fontname="helv")
    
    # Cajas de Consumo CMYK (solo planchas activas con tinta real)
    all_colors_meta = [
        {"code": "C", "name": "CIAN", "col_hdr": "CIAN %", "cov": cov["c"], "g": ink["c_g"], "kg": ink["c_kg"], "op_key": "c_opening", "color": (0.0, 0.6, 0.85), "txt_color": (0.0, 0.4, 0.7), "hdr_color": (0.3, 0.8, 1.0)},
        {"code": "M", "name": "MAGENTA", "col_hdr": "MAGENTA %", "cov": cov["m"], "g": ink["m_g"], "kg": ink["m_kg"], "op_key": "m_opening", "color": (0.85, 0.1, 0.5), "txt_color": (0.7, 0.0, 0.4), "hdr_color": (1.0, 0.4, 0.7)},
        {"code": "Y", "name": "AMARILLO", "col_hdr": "AMARILLO %", "cov": cov["y"], "g": ink["y_g"], "kg": ink["y_kg"], "op_key": "y_opening", "color": (0.85, 0.75, 0.0), "txt_color": (0.6, 0.5, 0.0), "hdr_color": (1.0, 0.9, 0.2)},
        {"code": "K", "name": "NEGRO", "col_hdr": "NEGRO %", "cov": cov["k"], "g": ink["k_g"], "kg": ink["k_kg"], "op_key": "k_opening", "color": (0.15, 0.15, 0.18), "txt_color": (0.1, 0.1, 0.1), "hdr_color": (1.0, 1.0, 1.0)},
    ]
    raw_active = cip3_data.get("active_process_plates")
    if isinstance(raw_active, list):
        active_set = {str(p).upper() for p in raw_active}
    else:
        active_set = {c["code"] for c in all_colors_meta if float(c["cov"] or 0) > 0.01}
        if not active_set:
            active_set = {"C", "M", "Y", "K"}
    colors_meta = [c for c in all_colors_meta if c["code"] in active_set]
    if colors_meta:
        card_w = (w_pt - 36 - 280) / float(len(colors_meta))
        for idx, c_info in enumerate(colors_meta):
            cx = 275 + idx * card_w
            page.draw_rect(pymupdf.Rect(cx, 82, cx + card_w - 8, 155), fill=gray_bg, color=gray_border, width=0.8)
            page.draw_rect(pymupdf.Rect(cx, 82, cx + card_w - 8, 86), fill=c_info["color"], width=0)
            page.insert_text(pymupdf.Point(cx + 8, 100), c_info["name"], fontsize=8.5, fontname="helv", color=c_info["color"])
            page.insert_text(pymupdf.Point(cx + 8, 116), f"Cob: {c_info['cov']:.1f}%", fontsize=8, fontname="helv")
            page.insert_text(pymupdf.Point(cx + 8, 132), f"Tinta: {c_info['g']:.1f} g", fontsize=8, fontname="helv")
            page.insert_text(pymupdf.Point(cx + 8, 147), f"Total: {c_info['kg']:.3f} kg", fontsize=9, fontname="helv", color=(0.1, 0.15, 0.2))

    # 3. Gráfico de Barras de Apertura de Tinteros por Zonas (Zona 1 a 32)
    chart_y = 170.0
    chart_h = 135.0
    chart_w = w_pt - 72
    page.draw_rect(pymupdf.Rect(36, chart_y, 36 + chart_w, chart_y + chart_h), fill=(1, 1, 1), color=gray_border, width=0.8)
    page.insert_text(pymupdf.Point(46, chart_y + 16), "PERFIL GRÁFICO DE APERTURA ESTIMADA DE LLAVES (% OPENING - EJE LONGITUDINAL DEL CILINDRO)", fontsize=8, fontname="helv", color=(0.2, 0.25, 0.35))
    
    # Líneas guía de escala 25%, 50%, 75%, 100%
    base_bar_y = chart_y + chart_h - 22.0
    max_bar_h = 80.0
    for grid_val in [25, 50, 75, 100]:
        gy = base_bar_y - (grid_val / 100.0) * max_bar_h
        page.draw_line(pymupdf.Point(55, gy), pymupdf.Point(36 + chart_w - 15, gy), color=(0.90, 0.92, 0.94), width=0.5)
        page.insert_text(pymupdf.Point(38, gy + 3), f"{grid_val}%", fontsize=5.5, fontname="helv", color=(0.55, 0.6, 0.65))

    num_z = cip3_data["num_zones"]
    bar_slot_w = (chart_w - 30) / float(num_z)
    sub_bar_w = max(1.2, (bar_slot_w - 2.0) / float(max(1, len(colors_meta))))

    for i, z in enumerate(cip3_data["zones"]):
        zx = 55 + i * bar_slot_w
        
        for c_idx, c_info in enumerate(colors_meta):
            op_val = z[c_info["op_key"]]
            bh = (op_val / 100.0) * max_bar_h
            bx = zx + c_idx * sub_bar_w
            by = base_bar_y - bh
            page.draw_rect(pymupdf.Rect(bx, by, bx + sub_bar_w - 0.2, base_bar_y), fill=c_info["color"], width=0)
            
        # Número de zona abajo
        page.insert_text(pymupdf.Point(zx + 1, base_bar_y + 10), str(z["zone_index"]), fontsize=5.5, fontname="helv", color=(0.3, 0.35, 0.4))
        
        # Advertencia de fricción seca
        if z.get("is_dry_friction_risk"):
            page.draw_rect(pymupdf.Rect(zx - 1, base_bar_y + 12, zx + bar_slot_w - 1, base_bar_y + 18), fill=(0.95, 0.2, 0.2), width=0)
            page.insert_text(pymupdf.Point(zx, base_bar_y + 17), "FRIC", fontsize=4.2, fontname="helv", color=(1, 1, 1))

    # 4. Tabla Numérica de Apertura de Tornillos de Tintero (Zona 1 a 32)
    tbl_y = 315.0
    tbl_h = 245.0
    page.draw_rect(pymupdf.Rect(36, tbl_y, 36 + chart_w, tbl_y + tbl_h), fill=(1, 1, 1), color=gray_border, width=0.8)
    page.insert_text(pymupdf.Point(46, tbl_y + 15), "TABLA TÉCNICA DE REGLAJE DE TORNILLOS (VALORES EN % DE APERTURA PARA CONSOLA)", fontsize=8, fontname="helv", color=(0.2, 0.25, 0.35))
    
    # Dividir las 32 zonas en 2 bloques de 16 para máxima legibilidad
    block_w = (chart_w - 30) / 2.0
    
    def render_zone_subtable(sub_zones: List[Dict[str, Any]], start_tx: float):
        row_y = tbl_y + 25.0
        n_cols = max(1, len(colors_meta))
        col_area_start = 95.0
        col_area_end = 295.0
        col_step = (col_area_end - col_area_start) / float(n_cols)

        # Cabecera de subtabla
        page.draw_rect(pymupdf.Rect(start_tx, row_y, start_tx + block_w, row_y + 14), fill=(0.1, 0.15, 0.25), width=0)
        page.insert_text(pymupdf.Point(start_tx + 4, row_y + 10), "ZONA", fontsize=6, fontname="helv", color=(1, 1, 1))
        page.insert_text(pymupdf.Point(start_tx + 36, row_y + 10), "ANCHO (mm)", fontsize=6, fontname="helv", color=(1, 1, 1))
        for c_idx, c_info in enumerate(colors_meta):
            page.insert_text(pymupdf.Point(start_tx + col_area_start + c_idx * col_step, row_y + 10), c_info["col_hdr"], fontsize=6, fontname="helv", color=c_info["hdr_color"])
        page.insert_text(pymupdf.Point(start_tx + 300, row_y + 10), "ESTADO", fontsize=6, fontname="helv", color=(1, 1, 1))
        
        row_y += 14.0
        for sz in sub_zones:
            bg_c = (0.96, 0.97, 0.98) if sz["zone_index"] % 2 == 0 else (1, 1, 1)
            page.draw_rect(pymupdf.Rect(start_tx, row_y, start_tx + block_w, row_y + 11.5), fill=bg_c, width=0)
            page.insert_text(pymupdf.Point(start_tx + 6, row_y + 8.5), f"Z{sz['zone_index']:02d}", fontsize=6.2, fontname="helv", color=(0.1, 0.15, 0.2))
            page.insert_text(pymupdf.Point(start_tx + 36, row_y + 8.5), f"{sz['x_start_mm']}-{sz['x_end_mm']}", fontsize=5.8, fontname="helv", color=(0.4, 0.45, 0.5))
            for c_idx, c_info in enumerate(colors_meta):
                page.insert_text(pymupdf.Point(start_tx + col_area_start + c_idx * col_step, row_y + 8.5), f"{sz[c_info['op_key']]:.1f}%", fontsize=6.2, fontname="helv", color=c_info["txt_color"])
            
            status_txt = "OK"
            status_col = (0.05, 0.5, 0.3)
            if sz.get("is_dry_friction_risk"):
                status_txt = "FRICCIÓN"
                status_col = (0.85, 0.15, 0.1)
            page.insert_text(pymupdf.Point(start_tx + 300, row_y + 8.5), status_txt, fontsize=5.8, fontname="helv", color=status_col)
            row_y += 11.5

    half_n = len(cip3_data["zones"]) // 2
    render_zone_subtable(cip3_data["zones"][:half_n], start_tx=46)
    render_zone_subtable(cip3_data["zones"][half_n:], start_tx=46 + block_w + 15)

    # 5. Pie institucional
    page.draw_line(pymupdf.Point(36, 570), pymupdf.Point(w_pt - 36, 570), color=(0.8, 0.85, 0.9), width=0.5)
    page.insert_text(
        pymupdf.Point(36, 582),
        "IntelliPrint Engine CIP3 v3.0 • Específicamente desarrollado para formación profesional gráfica en Euskadi • ISO 12647-2",
        fontsize=6.8,
        fontname="helv",
        color=(0.5, 0.55, 0.6)
    )
    page.insert_text(
        pymupdf.Point(w_pt - 180, 582),
        f"Generado: {datetime.now().strftime('%d/%m/%Y %H:%M')}",
        fontsize=6.8,
        fontname="helv",
        color=(0.1, 0.4, 0.35)
    )

    spot_inks = cip3_data.get("spot_inks") or []
    if spot_inks:
        sp_page = doc.new_page(width=w_pt, height=h_pt)
        draw_standard_report_header(
            sp_page,
            title="TINTAS PLANAS / PANTONE (CIP3)",
            subtitle_1=f"Cobertura zonal y consumo de tintas directas ({len(spot_inks)} tinta(s))",
            subtitle_2=f"Trabajo: {job_title}  |  ID: {job_id[:12]}",
        )
        sp_page.draw_line(pymupdf.Point(0, 70), pymupdf.Point(w_pt, 70), color=teal_brand, width=2.0)

        def _hex_to_rgb01(hex_str: str) -> Tuple[float, float, float]:
            h = (hex_str or "#6366f1").lstrip("#")
            if len(h) != 6:
                return (0.39, 0.40, 0.95)
            try:
                return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
            except ValueError:
                return (0.39, 0.40, 0.95)

        shown_spots = spot_inks[:6]
        sp_card_w = (w_pt - 72) / max(1, len(shown_spots))
        for idx, sp_info in enumerate(shown_spots):
            cx = 36 + idx * sp_card_w
            rgb = _hex_to_rgb01(sp_info.get("hex_color", "#6366f1"))
            sp_page.draw_rect(pymupdf.Rect(cx, 78, cx + sp_card_w - 8, 146), fill=gray_bg, color=gray_border, width=0.8)
            sp_page.draw_rect(pymupdf.Rect(cx, 78, cx + sp_card_w - 8, 84), fill=rgb, width=0)
            sp_page.insert_text(pymupdf.Point(cx + 8, 100), str(sp_info["name"])[:24], fontsize=8.0, fontname="helv", color=(0.1, 0.15, 0.2))
            sp_page.insert_text(pymupdf.Point(cx + 8, 115), f"Cob: {sp_info['coverage_pct']:.1f}%", fontsize=7.8, fontname="helv")
            sp_page.insert_text(pymupdf.Point(cx + 8, 129), f"Tinta: {sp_info['consumption_g']:.1f} g", fontsize=7.8, fontname="helv")
            sp_page.insert_text(pymupdf.Point(cx + 8, 141), f"Total: {sp_info['consumption_kg']:.3f} kg", fontsize=8.2, fontname="helv", color=(0.1, 0.15, 0.2))

        stbl_y = 162.0
        sp_page.draw_rect(pymupdf.Rect(36, stbl_y, w_pt - 36, 560), fill=(1, 1, 1), color=gray_border, width=0.8)
        sp_page.insert_text(pymupdf.Point(46, stbl_y + 15), "APERTURA DE TINTERO POR ZONA PARA TINTAS PLANAS (% OPENING)", fontsize=8, fontname="helv", color=(0.2, 0.25, 0.35))

        def render_spot_subtable(sub_zones: List[Dict[str, Any]], start_tx: float):
            row_y = stbl_y + 25.0
            sp_page.draw_rect(pymupdf.Rect(start_tx, row_y, start_tx + block_w, row_y + 14), fill=(0.1, 0.15, 0.25), width=0)
            sp_page.insert_text(pymupdf.Point(start_tx + 4, row_y + 10), "ZONA", fontsize=5.8, fontname="helv", color=(1, 1, 1))
            sp_page.insert_text(pymupdf.Point(start_tx + 34, row_y + 10), "POS (mm)", fontsize=5.8, fontname="helv", color=(1, 1, 1))
            col_step = (block_w - 86) / max(1, len(shown_spots))
            for s_idx, sp_info in enumerate(shown_spots):
                sp_page.insert_text(pymupdf.Point(start_tx + 86 + s_idx * col_step, row_y + 10), str(sp_info["name"])[:12], fontsize=5.4, fontname="helv", color=(0.9, 0.95, 1.0))
            row_y += 14.0
            for sz in sub_zones:
                bg_c = (0.96, 0.97, 0.98) if sz["zone_index"] % 2 == 0 else (1, 1, 1)
                sp_page.draw_rect(pymupdf.Rect(start_tx, row_y, start_tx + block_w, row_y + 12.0), fill=bg_c, width=0)
                sp_page.insert_text(pymupdf.Point(start_tx + 6, row_y + 9.0), f"Z{sz['zone_index']:02d}", fontsize=6.0, fontname="helv", color=(0.1, 0.15, 0.2))
                sp_page.insert_text(pymupdf.Point(start_tx + 34, row_y + 9.0), f"{sz['x_start_mm']}-{sz['x_end_mm']}", fontsize=5.6, fontname="helv", color=(0.4, 0.45, 0.5))
                sp_map = sz.get("spots") or {}
                for s_idx, sp_info in enumerate(shown_spots):
                    sp_z = sp_map.get(sp_info["name"], {})
                    sp_page.insert_text(
                        pymupdf.Point(start_tx + 86 + s_idx * col_step, row_y + 9.0),
                        f"{sp_z.get('opening', 2.5):.1f}% ({sp_z.get('coverage', 0.0):.1f}%)",
                        fontsize=5.6, fontname="helv", color=(0.15, 0.2, 0.3)
                    )
                row_y += 12.0

        render_spot_subtable(cip3_data["zones"][:half_n], start_tx=46)
        render_spot_subtable(cip3_data["zones"][half_n:], start_tx=46 + block_w + 15)

    doc.save(output_pdf_path)
    doc.close()
    return output_pdf_path

