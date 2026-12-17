"""
separations_viewer.py – Motor de separación de color CMYK para previsualización estilo Adobe Acrobat.

Permite:
  1. Renderizar páginas PDF en DeviceCMYK a resolución configurada.
  2. Filtrar canales activos (C, M, Y, K) simulando sobreimpresión y calado.
  3. Visualizar en color compuesto (simulación de imprenta con ICC) o en película monocroma de plancha RIP.
"""

from __future__ import annotations

import io
import math
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import numpy as np
import pikepdf
import pymupdf
from pdf_utils import iter_resources, used_spot_names
from security_limits import bounded_render_dpi, release_pdf_memory
from PIL import Image, ImageCms, ImageDraw, ImageFont

ICC_DIR = Path(__file__).parent / "icc_profiles"
DEFAULT_CMYK_ICC = ICC_DIR / "ISOcoated_v2_300_bas.icc"
DEFAULT_RGB_ICC = ICC_DIR / "sRGB2014.icc"


def apply_substrate_simulation(
    img_rgb: Image.Image,
    paper_type: str = "uncoated",
    simulate_black: bool = True,
    dot_gain_pct: Optional[int] = None,
) -> Image.Image:
    """
    Aplica simulación física de sustrato (Soft Proofing):
    1. Tono y blanco natural del papel (estucado, offset no estucado, papel prensa ahuesado, kraft).
    2. Ganancia de punto (TVI - oscurecimiento de medios tonos por absorción capilar de fibras).
    3. Simulación de tinta negra (Dmax reducida en papeles porosos, evitando negros irreales de monitor).
    """
    if paper_type == "newsprint":
        # Papel prensa: pasta mecánica con lignina, tono ahuesado/grisáceo, alta ganancia de punto
        paper_white = np.array([0.915, 0.885, 0.825], dtype=np.float32)
        black_floor = np.array([0.22, 0.21, 0.20], dtype=np.float32) if simulate_black else np.array([0.05, 0.05, 0.05], dtype=np.float32)
        gamma = 0.84  # TVI Curva E (~26% ganancia en 50%)
    elif paper_type == "kraft":
        # Cartoncillo kraft reciclado: fibra marrón natural, absorción directa
        paper_white = np.array([0.845, 0.755, 0.635], dtype=np.float32)
        black_floor = np.array([0.20, 0.18, 0.15], dtype=np.float32) if simulate_black else np.array([0.05, 0.05, 0.05], dtype=np.float32)
        gamma = 0.87
    elif paper_type == "uncoated":
        # Offset blanco natural / no estucado (FOGRA52): sin blanqueantes ópticos agresivos, tono crema suave
        paper_white = np.array([0.965, 0.950, 0.920], dtype=np.float32)
        black_floor = np.array([0.16, 0.16, 0.15], dtype=np.float32) if simulate_black else np.array([0.05, 0.05, 0.05], dtype=np.float32)
        gamma = 0.89  # TVI Curva C (~19-22% ganancia en 50%)
    else:  # coated (estucado brillante / semimate FOGRA39/51)
        # Papel estucado con capa de carbonato/caolín y abrillantador óptico
        paper_white = np.array([0.992, 0.992, 0.998], dtype=np.float32)
        black_floor = np.array([0.06, 0.06, 0.06], dtype=np.float32) if simulate_black else np.array([0.03, 0.03, 0.03], dtype=np.float32)
        gamma = 1.00  # TVI Curva A (~14% compensado en perfil)

    # Precomputar LUT de 256 entradas por canal (evita alojar cientos de MB en float32)
    if dot_gain_pct is not None:
        # Ajuste manual de ganancia de punto (TVI %): 14% es neutro, >14% oscurece medios tonos
        gamma = max(0.65, min(1.10, 1.0 - (float(dot_gain_pct) - 14.0) * 0.013))
    x = np.arange(256, dtype=np.float32) / 255.0
    if gamma != 1.0:
        x = np.power(x, gamma)
    lut = np.clip(
        (black_floor[None, :] + x[:, None] * (paper_white - black_floor)[None, :]) * 255.0,
        0, 255,
    ).astype(np.uint8)

    arr_u8 = np.asarray(img_rgb, dtype=np.uint8)
    result = np.empty_like(arr_u8)
    for ch in range(3):
        result[:, :, ch] = lut[arr_u8[:, :, ch], ch]
    return Image.fromarray(result)


_BOX_STYLES = (
    ("mediabox", "MediaBox", (41, 121, 255), 10, 6, 0),
    ("bleedbox", "BleedBox", (255, 61, 0), 8, 6, 4),
    ("trimbox", "TrimBox", (0, 200, 83), 12, 5, 2),
)


def _page_user_unit(page: pymupdf.Page) -> float:
    """Return a page's PDF /UserUnit multiplier (default 1.0)."""
    try:
        if page.parent is not None:
            k_type, k_val = page.parent.xref_get_key(page.xref, "UserUnit")
            if k_type in ("real", "int"):
                val = float(k_val)
                if math.isfinite(val) and val > 0:
                    return val
    except Exception:
        pass
    return 1.0


def _extract_box_overlays(page: pymupdf.Page, zoom: float, width: int, height: int) -> list[dict]:
    """Map PDF MediaBox/BleedBox/TrimBox into rendered pixel coordinates."""
    unit = _page_user_unit(page)
    rotm = page.rotation_matrix
    crop_rot = page.cropbox * rotm
    origin_x, origin_y = crop_rot.x0, crop_rot.y0
    pt_to_mm = 25.4 / 72.0
    px_scale = zoom * unit

    boxes = []
    for key, label, color, dash_len, gap_len, phase in _BOX_STYLES:
        rect = getattr(page, key, None)
        if rect is None or rect.is_empty:
            continue
        r_rot = rect * rotm
        x0 = (r_rot.x0 - origin_x) * px_scale
        y0 = (r_rot.y0 - origin_y) * px_scale
        x1 = (r_rot.x1 - origin_x) * px_scale
        y1 = (r_rot.y1 - origin_y) * px_scale
        boxes.append({
            "key": key,
            "label": label,
            "color": color,
            "dash": dash_len,
            "gap": gap_len,
            "phase": phase,
            "coords": (x0, y0, x1, y1),
            "width_mm": round(abs(r_rot.width) * unit * pt_to_mm, 1),
            "height_mm": round(abs(r_rot.height) * unit * pt_to_mm, 1),
            "img_w": width,
            "img_h": height,
        })
    return boxes


def _draw_dashed_segment(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    color: tuple[int, int, int],
    dash_len: int,
    gap_len: int,
    phase: int,
    width: int = 2,
) -> None:
    """Draw a dashed straight line segment cleanly along a box edge."""
    import math
    x0, y0 = p0
    x1, y1 = p1
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return
    ux, uy = dx / dist, dy / dist
    period = max(2, dash_len + gap_len)
    pos = float(phase % period)
    while pos < dist:
        seg_end = min(dist, pos + dash_len)
        draw.line(
            [(x0 + ux * pos, y0 + uy * pos), (x0 + ux * seg_end, y0 + uy * seg_end)],
            fill=color,
            width=width,
        )
        pos += period


def _draw_box_guides(rgb_img: Image.Image, boxes: list[dict]) -> Image.Image:
    """Overlay color-coded dashed PDF page boxes (Trim/Bleed/Media) and compact legend."""
    if not boxes:
        return rgb_img
    out = rgb_img.copy()
    draw = ImageDraw.Draw(out)
    w, h = out.size

    for box in boxes:
        x0, y0, x1, y1 = box["coords"]
        # Keep perimeter lines inset by 1 px when aligned with outer page bounds so they remain visible.
        cx0 = max(1.0, min(w - 2.0, x0))
        cy0 = max(1.0, min(h - 2.0, y0))
        cx1 = max(1.0, min(w - 2.0, x1 - 1.0 if x1 >= w else x1))
        cy1 = max(1.0, min(h - 2.0, y1 - 1.0 if y1 >= h else y1))
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        color = box["color"]
        dash, gap, phase = box["dash"], box["gap"], box["phase"]
        edges = [
            ((cx0, cy0), (cx1, cy0)),
            ((cx1, cy0), (cx1, cy1)),
            ((cx1, cy1), (cx0, cy1)),
            ((cx0, cy1), (cx0, cy0)),
        ]
        for p_start, p_end in edges:
            _draw_dashed_segment(draw, p_start, p_end, color, dash, gap, phase, width=2)

    try:
        font = ImageFont.load_default(size=12)
    except TypeError:
        font = ImageFont.load_default()

    pad_x, pad_y, row_h = 8, 6, 16
    box_w = min(w - 16, 225)
    box_h = pad_y * 2 + len(boxes) * row_h
    if w > 120 and h > box_h + 16:
        legend_overlay = Image.new("RGBA", out.size, (0, 0, 0, 0))
        ldraw = ImageDraw.Draw(legend_overlay)
        ldraw.rounded_rectangle([8, 8, 8 + box_w, 8 + box_h], radius=6, fill=(15, 23, 42, 210))
        for idx, box in enumerate(boxes):
            ry = 8 + pad_y + idx * row_h
            ldraw.rectangle([8 + pad_x, ry + 3, 8 + pad_x + 10, ry + 11], fill=box["color"] + (255,))
            text = f"{box['label']}: {box['width_mm']}x{box['height_mm']} mm"
            ldraw.text((8 + pad_x + 16, ry), text, fill=(248, 250, 252, 255), font=font)
        out = Image.alpha_composite(out.convert("RGBA"), legend_overlay).convert("RGB")
    return out


_TAC_COLOR_PRESETS = {
    "green": (0.0, 230.0, 118.0),
    "blue": (41.0, 121.0, 255.0),
    "magenta": (213.0, 0.0, 249.0),
    "cyan": (0.0, 229.0, 255.0),
    "yellow": (255.0, 234.0, 0.0),
    "red": (255.0, 23.0, 68.0),
}


def _resolve_tac_colors(tac_color: str = "auto") -> tuple[np.ndarray, np.ndarray]:
    """Return (moderate_rgb, severe_rgb) float32 arrays for TAC excess highlighting."""
    raw = (tac_color or "auto").strip().lower()
    if raw in ("", "auto", "default"):
        return (
            np.array([255.0, 160.0, 0.0], dtype=np.float32),
            np.array([255.0, 23.0, 68.0], dtype=np.float32),
        )
    rgb_tuple = _TAC_COLOR_PRESETS.get(raw)
    if rgb_tuple is None and re.fullmatch(r"#[0-9a-f]{6}", raw):
        rgb_tuple = (
            float(int(raw[1:3], 16)),
            float(int(raw[3:5], 16)),
            float(int(raw[5:7], 16)),
        )
    if rgb_tuple is None:
        return (
            np.array([255.0, 160.0, 0.0], dtype=np.float32),
            np.array([255.0, 23.0, 68.0], dtype=np.float32),
        )
    severe = np.array(rgb_tuple, dtype=np.float32)
    moderate = severe * 0.65 + np.array([255.0, 255.0, 255.0], dtype=np.float32) * 0.35
    return moderate, severe


def _apply_tac_heatmap(
    rgb_img: Image.Image,
    tac_pct: np.ndarray,
    tac_limit: int,
    tac_color: str = "auto",
) -> Image.Image:
    """Highlight CMYK pixels exceeding tac_limit using the configured highlight color."""
    rgb_arr = np.asarray(rgb_img, dtype=np.float32)
    limit = float(tac_limit)
    over_mask = tac_pct > limit
    severe_mask = tac_pct > (limit + 30.0)
    mod_mask = over_mask & ~severe_mask

    mod_rgb, sev_rgb = _resolve_tac_colors(tac_color)

    # Softly wash compliant areas so excess ink spots stand out clearly while layout remains legible.
    out = np.clip(rgb_arr * 0.42 + 142.0, 0.0, 255.0)
    if np.any(mod_mask):
        out[mod_mask] = rgb_arr[mod_mask] * 0.15 + mod_rgb * 0.85
    if np.any(severe_mask):
        out[severe_mask] = rgb_arr[severe_mask] * 0.15 + sev_rgb * 0.85

    return Image.fromarray(out.clip(0, 255).astype(np.uint8), "RGB")


def _encode_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


_PROCESS_ONLY_NAMES = frozenset({"All", "None", "Cyan", "Magenta", "Yellow", "Black"})


def _collect_spot_names(pike_doc: pikepdf.Pdf) -> set[str]:
    names: set[str] = set()
    for _p_idx, res in iter_resources(pike_doc):
        cs_dict = res.get("/ColorSpace")
        if not hasattr(cs_dict, "items"):
            continue
        for cs_v in cs_dict.values():
            if not isinstance(cs_v, pikepdf.Array) or len(cs_v) < 2:
                continue
            cs_type = str(cs_v[0])
            if cs_type == "/Separation":
                s_name = str(cs_v[1]).lstrip("/")
                if s_name not in _PROCESS_ONLY_NAMES:
                    names.add(s_name)
            elif cs_type == "/DeviceN" and isinstance(cs_v[1], pikepdf.Array):
                for n in cs_v[1]:
                    s_name = str(n).lstrip("/")
                    if s_name not in _PROCESS_ONLY_NAMES:
                        names.add(s_name)
    return names


def _zero_separation_array(pike_doc: pikepdf.Pdf, cs_v: pikepdf.Array, replace_name_with_none: bool = False) -> None:
    if replace_name_with_none:
        cs_v[1] = pikepdf.Name("/None")
    cs_v[2] = pikepdf.Name.DeviceCMYK
    cs_v[3] = pikepdf.Dictionary(
        FunctionType=2,
        Domain=pikepdf.Array([0.0, 1.0]),
        C0=pikepdf.Array([0.0, 0.0, 0.0, 0.0]),
        C1=pikepdf.Array([0.0, 0.0, 0.0, 0.0]),
        N=1,
    )


def _rewrite_cs_obj_for_isolation(
    pike_doc: pikepdf.Pdf,
    cs_v: pikepdf.Object,
    spots_to_silence: set[str],
    normalize_icc: bool = False,
) -> tuple[bool, Optional[pikepdf.Object]]:
    """Return (modified, optional_replacement_obj) for Separation/DeviceN/ICCBased colorspaces."""
    if isinstance(cs_v, pikepdf.Array) and len(cs_v) >= 2:
        cs_type = str(cs_v[0])
        if cs_type == "/ICCBased" and normalize_icc:
            try:
                n_comp = int(cs_v[1].get("/N", 0))
                if n_comp == 4:
                    return True, pikepdf.Name.DeviceCMYK
                if n_comp == 1:
                    return True, pikepdf.Name.DeviceGray
            except Exception:
                return False, None
            return False, None
        if len(cs_v) < 4:
            return False, None
        if cs_type == "/Separation":
            s_name = str(cs_v[1]).lstrip("/")
            if s_name in spots_to_silence:
                _zero_separation_array(pike_doc, cs_v, replace_name_with_none=(s_name == "All"))
                return True, None
        elif cs_type == "/DeviceN" and isinstance(cs_v[1], pikepdf.Array):
            mutated = False
            colorants: list[str] = []
            for idx, n in enumerate(cs_v[1]):
                s_name = str(n).lstrip("/")
                if s_name == "All" and "All" in spots_to_silence:
                    cs_v[1][idx] = pikepdf.Name("/None")
                    s_name = "None"
                    mutated = True
                colorants.append(s_name)
            non_process = [c for c in colorants if c not in _PROCESS_ONLY_NAMES]
            if (non_process and all(c in spots_to_silence for c in non_process)) or (
                not non_process and mutated and all(c == "None" for c in colorants)
            ):
                domain = pikepdf.Array([val for _ in colorants for val in (0.0, 1.0)])
                ps_code = ("{ " + ("pop " * len(colorants)) + "0 0 0 0 }").encode("ascii")
                fn = pikepdf.Stream(
                    pike_doc,
                    ps_code,
                    FunctionType=4,
                    Domain=domain,
                    Range=pikepdf.Array([0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0]),
                )
                cs_v[2] = pikepdf.Name.DeviceCMYK
                cs_v[3] = pike_doc.make_indirect(fn)
                return True, None
            if mutated:
                return True, None
    return False, None


def _silence_spots_in_pdf(
    pike_doc: pikepdf.Pdf,
    spots_to_silence: set[str],
    normalize_icc: bool = False,
) -> bool:
    """Replace alternate tint transforms for silenced spot/registration plates with 0% CMYK."""
    if not spots_to_silence and not normalize_icc:
        return False
    modified = False
    for _p_idx, res in iter_resources(pike_doc):
        cs_dict = res.get("/ColorSpace")
        if hasattr(cs_dict, "items"):
            for key in list(cs_dict.keys()):
                changed, rep = _rewrite_cs_obj_for_isolation(
                    pike_doc, cs_dict[key], spots_to_silence, normalize_icc=normalize_icc
                )
                if changed:
                    if rep is not None:
                        cs_dict[key] = rep
                    modified = True
        sh_dict = res.get("/Shading")
        if hasattr(sh_dict, "items"):
            for sh in sh_dict.values():
                if not hasattr(sh, "get") or "/ColorSpace" not in sh:
                    continue
                changed, rep = _rewrite_cs_obj_for_isolation(
                    pike_doc, sh["/ColorSpace"], spots_to_silence, normalize_icc=normalize_icc
                )
                if changed:
                    if rep is not None:
                        sh["/ColorSpace"] = rep
                    modified = True
    if normalize_icc:
        if "/OutputIntents" in pike_doc.Root:
            del pike_doc.Root["/OutputIntents"]
            modified = True
        for pg in pike_doc.pages:
            grp = pg.obj.get("/Group")
            if isinstance(grp, pikepdf.Dictionary) and "/CS" in grp:
                changed, rep = _rewrite_cs_obj_for_isolation(
                    pike_doc, grp["/CS"], spots_to_silence, normalize_icc=True
                )
                if changed and rep is not None:
                    grp["/CS"] = rep
                    modified = True
    return modified


def _render_cmyk_pixmap_array(
    source_path_or_bytes: str | Path | bytes,
    page_index: int,
    dpi: int,
    show_boxes: bool = False,
    clip_to_bleed: bool = False,
) -> tuple[np.ndarray, list[dict]]:
    doc = (
        pymupdf.open(stream=source_path_or_bytes, filetype="pdf")
        if isinstance(source_path_or_bytes, (bytes, bytearray))
        else pymupdf.open(str(source_path_or_bytes))
    )
    try:
        if page_index < 0 or page_index >= len(doc):
            total = len(doc)
            raise IndexError(f"Página {page_index + 1} fuera de rango (total {total}).")

        # Anular la re-separación interna de MuPDF para rasterizar canales CMYK puros nativos.
        try:
            cat = doc.pdf_catalog()
            doc.xref_set_key(cat, "OutputIntents", "null")
        except Exception:
            pass

        page = doc[page_index]
        clip_rect = None
        target_rect = page.rect
        if clip_to_bleed:
            bleed = page.bleedbox
            if bleed and not bleed.is_empty:
                inter = bleed & page.rect
                if not inter.is_empty and inter.width > 1 and inter.height > 1:
                    clip_rect = inter
                    target_rect = inter
        zoom = bounded_render_dpi(target_rect, dpi) / 72.0
        mat = pymupdf.Matrix(zoom, zoom)
        if clip_rect is not None:
            pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csCMYK, clip=clip_rect, alpha=False)
        else:
            try:
                pix = page._makePixmap(doc, mat, pymupdf.csCMYK, 0, 1, None)
            except Exception:
                pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csCMYK, alpha=False)

        w, h = pix.width, pix.height
        num_channels = pix.n
        box_overlays = _extract_box_overlays(page, zoom, w, h) if show_boxes else []
    finally:
        doc.close()

    raw = np.frombuffer(pix.samples, dtype=np.uint8).reshape((h, w, num_channels))
    arr = raw[:, :, :4].copy()
    del raw, pix
    release_pdf_memory()
    return arr, box_overlays


def _save_pdf_to_bytes(pike_doc: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pike_doc.save(buf)
    return buf.getvalue()


def render_page_separation(
    pdf_path: str | Path,
    page_index: int = 0,
    show_c: bool = True,
    show_m: bool = True,
    show_y: bool = True,
    show_k: bool = True,
    disabled_spots: Optional[list[str]] = None,
    view_mode: str = "color",  # "color" o "grayscale"
    dpi: int = 120,
    icc_cmyk_path: Optional[str | Path] = None,
    simulate_paper: bool = False,
    paper_type: str = "coated",
    simulate_black_ink: bool = True,
    dot_gain_pct: Optional[int] = None,
    show_tac_heatmap: bool = False,
    tac_limit: int = 300,
    tac_color: str = "auto",
    show_boxes: bool = False,
) -> bytes:
    """Renderiza una página en separación CMYK y devuelve los bytes JPEG."""
    img_bytes, _meta = render_page_separation_with_meta(
        pdf_path=pdf_path,
        page_index=page_index,
        show_c=show_c,
        show_m=show_m,
        show_y=show_y,
        show_k=show_k,
        disabled_spots=disabled_spots,
        view_mode=view_mode,
        dpi=dpi,
        icc_cmyk_path=icc_cmyk_path,
        simulate_paper=simulate_paper,
        paper_type=paper_type,
        simulate_black_ink=simulate_black_ink,
        dot_gain_pct=dot_gain_pct,
        show_tac_heatmap=show_tac_heatmap,
        tac_limit=tac_limit,
        tac_color=tac_color,
        show_boxes=show_boxes,
    )
    return img_bytes


def render_page_separation_with_meta(
    pdf_path: str | Path,
    page_index: int = 0,
    show_c: bool = True,
    show_m: bool = True,
    show_y: bool = True,
    show_k: bool = True,
    disabled_spots: Optional[list[str]] = None,
    view_mode: str = "color",  # "color" o "grayscale"
    dpi: int = 120,
    icc_cmyk_path: Optional[str | Path] = None,
    simulate_paper: bool = False,
    paper_type: str = "coated",
    simulate_black_ink: bool = True,
    dot_gain_pct: Optional[int] = None,
    show_tac_heatmap: bool = False,
    tac_limit: int = 300,
    tac_color: str = "auto",
    show_boxes: bool = False,
) -> tuple[bytes, dict]:
    """
    Renderiza una página PDF simulando la selección de planchas de separación CMYK y tintas planas,
    con soporte opcional de Soft Proofing (simulación de soporte de papel y tinta).

    Devuelve los bytes JPEG de la imagen resultante.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF no encontrado: {pdf_path}")

    cmyk_profile = Path(icc_cmyk_path) if icc_cmyk_path else DEFAULT_CMYK_ICC
    if not cmyk_profile.exists():
        cmyk_profile = DEFAULT_CMYK_ICC
    else:
        try:
            prof = ImageCms.ImageCmsProfile(str(cmyk_profile))
            if str(prof.profile.xcolor_space).strip().upper() != "CMYK":
                cmyk_profile = DEFAULT_CMYK_ICC
        except Exception:
            cmyk_profile = DEFAULT_CMYK_ICC

    disabled_spot_set = set(disabled_spots or [])
    all_spot_names: set[str] = set()
    mem_with_enabled_spots: Optional[bytes] = None
    mem_no_spots: Optional[bytes] = None
    all_cmyk_enabled = bool(show_c and show_m and show_y and show_k)

    try:
        with pikepdf.open(str(pdf_path)) as p_doc:
            all_spot_names = _collect_spot_names(p_doc)
            enabled_spots = all_spot_names - disabled_spot_set
            need_spot_isolation = bool(enabled_spots and not all_cmyk_enabled)
            if disabled_spot_set and _silence_spots_in_pdf(p_doc, disabled_spot_set):
                mem_with_enabled_spots = _save_pdf_to_bytes(p_doc)
            if need_spot_isolation and _silence_spots_in_pdf(p_doc, enabled_spots):
                mem_no_spots = _save_pdf_to_bytes(p_doc)
    except Exception:
        all_spot_names = set()
        mem_with_enabled_spots = None
        mem_no_spots = None

    enabled_spots = all_spot_names - disabled_spot_set
    arr, box_overlays = _render_cmyk_pixmap_array(
        mem_with_enabled_spots if mem_with_enabled_spots is not None else pdf_path,
        page_index=page_index,
        dpi=dpi,
        show_boxes=show_boxes,
    )

    if mem_no_spots is not None:
        arr_no_spots, _ = _render_cmyk_pixmap_array(
            mem_no_spots,
            page_index=page_index,
            dpi=dpi,
            show_boxes=False,
        )
        arr_proc = arr_no_spots.copy()
        if not show_c:
            arr_proc[:, :, 0] = 0
        if not show_m:
            arr_proc[:, :, 1] = 0
        if not show_y:
            arr_proc[:, :, 2] = 0
        if not show_k:
            arr_proc[:, :, 3] = 0

        spot_mask = np.any(arr != arr_no_spots, axis=2)
        if np.any(spot_mask):
            # Preserve enabled spot inks (both knockouts and transparent/overprinted layers)
            # while still honoring unchecked CMYK process plates underneath.
            spot_with = arr[spot_mask]
            spot_without = arr_no_spots[spot_mask]
            proc_filtered = arr_proc[spot_mask]
            additive_mask = np.all(spot_with >= spot_without, axis=1)
            combined = spot_with.copy()
            if np.any(additive_mask):
                spot_delta = spot_with[additive_mask].astype(np.int16) - spot_without[additive_mask].astype(np.int16)
                combined[additive_mask] = np.clip(
                    proc_filtered[additive_mask].astype(np.int16) + spot_delta,
                    0,
                    255,
                ).astype(np.uint8)
            arr_proc[spot_mask] = combined
        arr = arr_proc
        del arr_no_spots
    else:
        # Filtrar planchas desactivadas antes de evaluar cobertura y renderizar
        if not show_c:
            arr[:, :, 0] = 0
        if not show_m:
            arr[:, :, 1] = 0
        if not show_y:
            arr[:, :, 2] = 0
        if not show_k:
            arr[:, :, 3] = 0

    tac_pct = arr.sum(axis=2, dtype=np.uint16).astype(np.float32) * (100.0 / 255.0)
    tac_limit_clamped = max(180, min(400, int(tac_limit)))
    over_mask = tac_pct > float(tac_limit_clamped)
    meta = {
        "tac_limit": tac_limit_clamped,
        "tac_max_pct": round(float(tac_pct.max()), 1) if tac_pct.size else 0.0,
        "tac_over_area_pct": round(float(np.mean(over_mask) * 100.0), 2) if tac_pct.size else 0.0,
        "boxes": [
            {"label": b["label"], "width_mm": b["width_mm"], "height_mm": b["height_mm"]}
            for b in box_overlays
        ],
    }

    # Si se pide visualización de plancha individual en escala de grises (película RIP)
    active_channels = [c for c, active in enumerate([show_c, show_m, show_y, show_k]) if active]
    if view_mode == "grayscale" and len(active_channels) == 1:
        ch_idx = active_channels[0]
        # Invertir: 0 tinta = 255 (blanco de papel), 255 tinta = 0 (negro de película)
        ch_data = 255 - arr[:, :, ch_idx]
        del arr
        img_gray = Image.fromarray(ch_data, "L")
        del ch_data
        if show_tac_heatmap or show_boxes:
            rgb_img = img_gray.convert("RGB")
            del img_gray
            if show_tac_heatmap:
                rgb_img = _apply_tac_heatmap(rgb_img, tac_pct, tac_limit_clamped, tac_color=tac_color)
            if show_boxes:
                rgb_img = _draw_box_guides(rgb_img, box_overlays)
            out_bytes = _encode_jpeg(rgb_img)
            del rgb_img, tac_pct
        else:
            out_bytes = _encode_jpeg(img_gray)
            del img_gray, tac_pct
        release_pdf_memory()
        return out_bytes, meta

    cmyk_img = Image.fromarray(arr, "CMYK")
    del arr

    # Conversión colorimétrica CMYK -> RGB con perfiles ICC
    intent = ImageCms.Intent.ABSOLUTE_COLORIMETRIC if simulate_paper else ImageCms.Intent.RELATIVE_COLORIMETRIC
    try:
        rgb_img = ImageCms.profileToProfile(
            cmyk_img,
            str(cmyk_profile),
            str(DEFAULT_RGB_ICC),
            renderingIntent=intent,
            outputMode="RGB",
        )
    except Exception:
        # Fallback a conversión básica PIL si falla el transform ICC
        rgb_img = cmyk_img.convert("RGB")
    finally:
        del cmyk_img

    # Soft Proofing: Simulación física de papel y tinta si está activada
    if simulate_paper and not show_tac_heatmap:
        rgb_img = apply_substrate_simulation(
            rgb_img,
            paper_type=paper_type,
            simulate_black=simulate_black_ink,
            dot_gain_pct=dot_gain_pct,
        )

    if show_tac_heatmap:
        rgb_img = _apply_tac_heatmap(rgb_img, tac_pct, tac_limit_clamped, tac_color=tac_color)
    del tac_pct

    if show_boxes:
        rgb_img = _draw_box_guides(rgb_img, box_overlays)

    out_bytes = _encode_jpeg(rgb_img)
    del rgb_img
    release_pdf_memory()
    return out_bytes, meta


def _plate_has_significant_ink(ch_ink: np.ndarray) -> bool:
    if not ch_ink.size:
        return False
    # Exigir presencia real de tinta (>= ~4% en al menos 8 px o cobertura media >= 0.06%)
    # para evitar falsos positivos por redondeo o antialiasing de 1-2 píxeles.
    return int(np.count_nonzero(ch_ink >= 10)) >= 8 or float(ch_ink.mean()) >= 0.15


def _detect_plates_ghostscript(
    input_pdf_path: Path,
    page_count: int,
    dpi: int,
) -> Optional[list[str]]:
    try:
        from font_vectorizer import find_ghostscript
        gs_bin = find_ghostscript()
    except Exception:
        return None

    res_dpi = max(24, min(int(dpi), 72))
    channel_map = (("Cyan", "C"), ("Magenta", "M"), ("Yellow", "Y"), ("Black", "K"))
    active = {"C": False, "M": False, "Y": False, "K": False}

    with tempfile.TemporaryDirectory(prefix="intelliprint_plates_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_pattern = tmp_path / "plate_%d.tif"
        cmd = [
            gs_bin,
            "-q",
            "-dNOPAUSE",
            "-dBATCH",
            "-dSAFER",
            f"-r{res_dpi}",
            "-dUseBleedBox",
            "-dOverrideICC=true",
            "-dMaxBitmap=50000000",
            "-sDEVICE=tiffsep",
            "-o",
            str(out_pattern),
            str(input_pdf_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        except Exception:
            return None
        if proc.returncode != 0:
            return None

        any_plate_file = False
        for gs_name, code in channel_map:
            for tif_file in tmp_path.glob(f"plate_*({gs_name}).tif"):
                any_plate_file = True
                if active[code]:
                    break
                with Image.open(tif_file) as im:
                    # En tiffsep 8-bit: 255 = blanco papel (0% tinta), 0 = 100% tinta.
                    ink = 255 - np.asarray(im, dtype=np.uint8)
                if _plate_has_significant_ink(ink):
                    active[code] = True
                del ink
        if not any_plate_file:
            return None

    return [code for _gs_name, code in channel_map if active[code]]


def detect_active_ink_plates(pdf_path: str | Path, dpi: int = 72) -> dict[str, Any]:
    """Detecta las planchas de proceso CMYK realmente activas y las tintas planas (ignorando marcas de registro /All)."""
    pdf_path = Path(pdf_path)
    spot_names: list[str] = []
    mem_no_all: Optional[bytes] = None
    mem_mupdf: Optional[bytes] = None
    page_count = 0
    max_dim_pt = 0.0

    try:
        with pikepdf.open(str(pdf_path)) as p_doc:
            page_count = len(p_doc.pages)
            used_spots = used_spot_names(p_doc)
            declared_spots = _collect_spot_names(p_doc)
            spot_set = used_spots if used_spots else declared_spots
            spot_names = sorted(spot_set)
            if _silence_spots_in_pdf(p_doc, {"All"}, normalize_icc=False):
                mem_no_all = _save_pdf_to_bytes(p_doc)
    except Exception:
        pass

    with pymupdf.open(str(pdf_path)) as doc:
        page_count = page_count or len(doc)
        for pg in doc:
            max_dim_pt = max(max_dim_pt, float(pg.rect.width), float(pg.rect.height))

    adaptive_dpi = 36 if (max_dim_pt > 1400 or page_count > 12) else dpi

    process_plates: Optional[list[str]] = None
    with tempfile.TemporaryDirectory(prefix="intelliprint_plates_in_") as tmp_in_dir:
        gs_input = pdf_path
        if mem_no_all is not None:
            gs_input = Path(tmp_in_dir) / "no_all.pdf"
            gs_input.write_bytes(mem_no_all)
        process_plates = _detect_plates_ghostscript(gs_input, page_count=page_count, dpi=adaptive_dpi)

    if process_plates is None:
        # Fallback con PyMuPDF cuando Ghostscript no esté disponible
        try:
            with pikepdf.open(str(pdf_path)) as p_doc_fb:
                declared_all = _collect_spot_names(p_doc_fb) | {"All"}
                if _silence_spots_in_pdf(p_doc_fb, declared_all, normalize_icc=True):
                    mem_mupdf = _save_pdf_to_bytes(p_doc_fb)
        except Exception:
            mem_mupdf = None

        active = [False, False, False, False]
        src = mem_mupdf if mem_mupdf is not None else pdf_path
        for page_idx in range(page_count):
            arr, _ = _render_cmyk_pixmap_array(src, page_idx, dpi=adaptive_dpi, show_boxes=False, clip_to_bleed=True)
            for ch_idx in range(4):
                if not active[ch_idx] and arr.size and _plate_has_significant_ink(arr[:, :, ch_idx]):
                    active[ch_idx] = True
            del arr
        process_plates = [
            ch_name for ch_name, is_active in zip(("C", "M", "Y", "K"), active) if is_active
        ]

    return {
        "process_plates": process_plates,
        "spot_plates": spot_names,
    }

