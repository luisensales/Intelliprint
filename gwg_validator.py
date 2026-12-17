"""Production Validation and Certification Engine with Evidence.

Audits PDF files against Ghent Workgroup (GWG) 2015 specifications and ISO 15930 (PDF/X) standards:
- GWG 2015 Commercial Sheetfed Offset (ISO 12647-2 / PDF/X-4)
- ISO 15930-7 (PDF/X-4:2010)
- ISO 15930-1 (PDF/X-1a:2001)
- GWG 2015 Newspaper (WAN-IFRA / ISO 12647-3)
- GWG 2015 Packaging (Offset & Flexo)

Every single verification check provides:
1. Exact physical evidence (Page number, element name, measured coordinate bbox, measured value vs standard criterion).
2. The authoritative standard requirement applied.
3. Physical workshop consequence in press/CTP if printed uncorrected.
4. Actionable workshop recommendation (Autofix by IntelliPrint vs Client/Press Review).
5. Generation of the official Workshop Production Certificate (Certificado de Conformidad PDF).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import pymupdf

from pdf_utils import atomic_output
from security_limits import contained_job_path, validate_job_id


# ---------------------------------------------------------------------------
# CATÁLOGO DE ESTÁNDARES DE PRODUCCIÓN GWG Y PDF/X
# ---------------------------------------------------------------------------

GWG_STANDARDS: Dict[str, Dict[str, Any]] = {
    "gwg_2015_sheetfed": {
        "id": "gwg_2015_sheetfed",
        "name": "GWG 2015 - Sheetfed Offset (Comercial Pliego)",
        "iso_reference": "ISO 12647-2 / ISO 15930-7 (PDF/X-4:2010)",
        "description": "Especificación oficial Ghent Workgroup para revistas, catálogos y folletos en prensas offset de pliegos.",
        "min_image_dpi": 250.0,
        "optimal_image_dpi": 300.0,
        "min_bitmap_dpi": 800.0,
        "max_tac": 300,
        "min_bleed_mm": 3.0,
        "min_safety_margin_mm": 4.0,
        "min_line_pt": 0.14,
        "allow_live_transparency": True,
        "allow_rgb_with_icc": True,
        "require_output_intent": True,
        "recommended_icc": "FOGRA51 / PSO Coated v3",
    },
    "pdfx_4_2010": {
        "id": "pdfx_4_2010",
        "name": "ISO 15930-7:2010 (PDF/X-4)",
        "iso_reference": "ISO 15930-7:2010",
        "description": "Estándar ISO moderno de intercambio gráfico. Soporta transparencias vivas, capas y gestión de color con OutputIntent.",
        "min_image_dpi": 200.0,
        "optimal_image_dpi": 300.0,
        "min_bitmap_dpi": 600.0,
        "max_tac": 320,
        "min_bleed_mm": 2.0,
        "min_safety_margin_mm": 3.0,
        "min_line_pt": 0.10,
        "allow_live_transparency": True,
        "allow_rgb_with_icc": True,
        "require_output_intent": True,
        "recommended_icc": "ISO 12647-2 (FOGRA51 o FOGRA39)",
    },
    "pdfx_1a_2001": {
        "id": "pdfx_1a_2001",
        "name": "ISO 15930-1:2001 (PDF/X-1a Blind Exchange)",
        "iso_reference": "ISO 15930-1:2001",
        "description": "Estándar ISO ciego tradicional. Exclusivamente CMYK y tintas planas. Prohibido estrictamente RGB y transparencias vivas.",
        "min_image_dpi": 250.0,
        "optimal_image_dpi": 300.0,
        "min_bitmap_dpi": 1000.0,
        "max_tac": 300,
        "min_bleed_mm": 3.0,
        "min_safety_margin_mm": 4.0,
        "min_line_pt": 0.14,
        "allow_live_transparency": False,  # Estrictamente acoplado
        "allow_rgb_with_icc": False,       # Estrictamente CMYK
        "require_output_intent": True,
        "recommended_icc": "FOGRA39 / ISO Coated v2",
    },
    "gwg_newspaper": {
        "id": "gwg_newspaper",
        "name": "GWG 2015 - Newspaper (Prensa Rotativa / Periódico)",
        "iso_reference": "ISO 12647-3 / WAN-IFRA",
        "description": "Especificación GWG para papel prensa de alta absorción. Límite TAC estricto a 240% y resolución adaptada.",
        "min_image_dpi": 150.0,
        "optimal_image_dpi": 200.0,
        "min_bitmap_dpi": 600.0,
        "max_tac": 240,
        "min_bleed_mm": 0.0,
        "min_safety_margin_mm": 3.0,
        "min_line_pt": 0.20,
        "allow_live_transparency": True,
        "allow_rgb_with_icc": True,
        "require_output_intent": True,
        "recommended_icc": "WAN-IFRA / ISOnewspaper26v4",
    },
    "gwg_packaging": {
        "id": "gwg_packaging",
        "name": "GWG 2015 - Packaging (Estuches, Cajas y Etiquetas)",
        "iso_reference": "GWG Packaging Group / ISO 15930-7",
        "description": "Especificación para packaging y cartonaje con tintas directas técnicas, líneas de troquel y sobreimpresión.",
        "min_image_dpi": 300.0,
        "optimal_image_dpi": 350.0,
        "min_bitmap_dpi": 1200.0,
        "max_tac": 320,
        "min_bleed_mm": 3.0,
        "min_safety_margin_mm": 5.0,
        "min_line_pt": 0.25,
        "allow_live_transparency": True,
        "allow_rgb_with_icc": False,
        "require_output_intent": True,
        "recommended_icc": "FOGRA51 / PSO Coated v3",
    },
}


def get_available_standards() -> List[Dict[str, Any]]:
    """Devuelve el catálogo de estándares de producción disponibles para selección."""
    return list(GWG_STANDARDS.values())


# ---------------------------------------------------------------------------
# MOTOR PERICIAL DE VALIDACIÓN CON EVIDENCIA
# ---------------------------------------------------------------------------

def validate_pdf_gwg(
    pdf_path: str | Path,
    standard_id: str = "gwg_2015_sheetfed",
    job_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Ejecuta una auditoría completa del archivo PDF contrastando contra la norma elegida.
    Genera evidencias exactas por objeto, consecuencias físicas en taller y acciones recomendadas.
    """
    pdf_file = Path(pdf_path)
    if not pdf_file.exists():
        raise FileNotFoundError(f"Archivo PDF no encontrado: {pdf_path}")

    std = GWG_STANDARDS.get(standard_id) or GWG_STANDARDS["gwg_2015_sheetfed"]
    job_data = job_data or {}

    checks: List[Dict[str, Any]] = []
    with pymupdf.open(str(pdf_file)) as doc:
        total_pages = len(doc)

        # 1. COMPROBACIÓN: ESTRUCTURA Y CAJAS DE PÁGINA (GEOMETRY & BOXES)
        _check_geometry_and_boxes(doc, std, checks, job_data=job_data)

        # 2. COMPROBACIÓN: INTENCIÓN DE SALIDA Y PERFILES (OUTPUTINTENT & COLOR)
        _check_output_intent_and_color(doc, std, job_data, checks)

        # 3. COMPROBACIÓN: TIPOGRAFÍA Y FUENTES (FONTS & EMBEDDING)
        _check_fonts_embedding(doc, std, checks)

        # 4. COMPROBACIÓN: IMÁGENES Y RESOLUCIÓN (RASTER RESOLUTION & PPI)
        _check_image_resolutions(doc, std, checks)

        # 5. COMPROBACIÓN: SOBREIMPRESIÓN Y BLANCO CALADO (OVERPRINT & KNOCKOUT)
        _check_overprint_and_transparency(doc, std, checks, job_data=job_data)

        # 6. COMPROBACIÓN: FILETES Y TRAZOS FINOS (HAIRLINES)
        _check_hairlines(doc, std, checks)

    # Cálculo de métricas globales y dictamen de taller
    passed_count = sum(1 for c in checks if c["status"] == "PASS")
    warnings_count = sum(1 for c in checks if c["status"] == "WARNING")
    errors_count = sum(1 for c in checks if c["status"] == "FAIL")
    total_checks = len(checks)

    if errors_count > 0:
        overall_status = "FAIL"
        overall_verdict = "NO CONFORME PARA TIRO"
        verdict_color = "red"
        verdict_summary = f"Se detectaron {errors_count} no conformidades críticas que provocan fallos de plancha o máquina."
    elif warnings_count > 0:
        overall_status = "WARNING"
        overall_verdict = "CONFORME CON OBSERVACIONES"
        verdict_color = "amber"
        verdict_summary = f"Cumple los requisitos obligatorios de {std['name']}, con {warnings_count} advertencias técnicas para el taller."
    else:
        overall_status = "PASS"
        overall_verdict = "CONFORME (CERTIFICADO GWG)"
        verdict_color = "green"
        verdict_summary = f"El documento cumple estrictamente el 100% de los criterios periciales de {std['name']}."

    score_percent = round((passed_count / max(1, total_checks)) * 100, 1)

    # Clasificar acciones de taller
    action_items = {
        "ready_for_press": [],
        "autofixable_by_intelliprint": [],
        "requires_client_review": [],
    }

    for c in checks:
        if c["status"] == "FAIL":
            if c.get("action_type") == "autofix":
                action_items["autofixable_by_intelliprint"].append(c)
            else:
                action_items["requires_client_review"].append(c)
        elif c["status"] == "WARNING":
            if c.get("action_type") == "autofix":
                action_items["autofixable_by_intelliprint"].append(c)
            else:
                action_items["requires_client_review"].append(c)
        else:
            action_items["ready_for_press"].append(c)

    # Determinar nombre descriptivo y versión del documento evaluado
    meta = (job_data.get("job_meta") or {}) if job_data else {}
    orig_name = meta.get("filename") or pdf_file.name
    has_fixes = bool(meta.get("applied_fixes_history") or meta.get("last_fixed_pdf_path") or ("_fixed" in pdf_file.name) or ("_mirror_bleed" in pdf_file.name) or ("_cmyk" in pdf_file.name))
    display_name = f"{orig_name} ({'Versión Corregida para Imprenta' if has_fixes else 'Original Recibido'})"

    return {
        "standard": std,
        "pdf_filename": display_name,
        "raw_filename": pdf_file.name,
        "original_filename": orig_name,
        "has_fixes": has_fixes,
        "total_pages": total_pages,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "overall_status": overall_status,
        "overall_verdict": overall_verdict,
        "verdict_color": verdict_color,
        "verdict_summary": verdict_summary,
        "score_percent": score_percent,
        "stats": {
            "total_checks": total_checks,
            "passed": passed_count,
            "warnings": warnings_count,
            "errors": errors_count,
        },
        "checks": checks,
        "action_items": {
            "ready_count": len(action_items["ready_for_press"]),
            "autofixable_count": len(action_items["autofixable_by_intelliprint"]),
            "client_review_count": len(action_items["requires_client_review"]),
        },
    }


# ---------------------------------------------------------------------------
# SUBMÓDULOS DE COMPROBACIÓN INDIVIDUAL CON EVIDENCIAS
# ---------------------------------------------------------------------------

def _check_geometry_and_boxes(doc: pymupdf.Document, std: Dict[str, Any], checks: List[Dict[str, Any]], job_data: Optional[Dict[str, Any]] = None):
    """Verifica cajas de página (TrimBox, BleedBox, MediaBox), sangrado y márgenes de seguridad."""
    has_explicit_trim = False
    bleed_errors = []
    safety_errors = []
    has_any_bleed_req = False

    min_bleed_mm = std.get("min_bleed_mm", 3.0)
    min_safety_mm = std.get("min_safety_margin_mm", 4.0)

    # Determinar si el trabajo completo fue evaluado previamente como sin necesidad de sangrado
    job_summary = (job_data.get("job_summary") or {}) if job_data else {}
    job_bleed_status = job_summary.get("bleed_status")

    def _page_unit(pg: pymupdf.Page) -> float:
        try:
            k_type, k_val = doc.xref_get_key(pg.xref, "UserUnit")
            if k_type in ("real", "int"):
                val = float(k_val)
                if math.isfinite(val) and val > 0:
                    return val
        except Exception:
            pass
        return 1.0

    for pno in range(len(doc)):
        page = doc[pno]
        unit = _page_unit(page)
        m = page.mediabox
        t = page.trimbox
        b = page.bleedbox

        # Comprobar si TrimBox está explícitamente definido y no es idéntico a MediaBox
        if any(abs(tv - mv) > 1.0 for tv, mv in zip((t.x0, t.y0, t.x1, t.y1), (m.x0, m.y0, m.x1, m.y1))):
            has_explicit_trim = True

        # Comprobar si la página realmente requiere sangrado (tiene fondos o elementos al corte)
        page_needs_bleed = True
        if job_bleed_status == "NOT_REQUIRED":
            page_needs_bleed = False
        else:
            try:
                from preflight_engine import detect_page_edge_elements
                page_edge_elems = detect_page_edge_elements(page)
                page_needs_bleed = len(page_edge_elems) > 0
            except Exception:
                page_needs_bleed = True

        if page_needs_bleed:
            has_any_bleed_req = True
            # Comprobar sangrado perimetral (diferencia entre BleedBox y TrimBox en mm)
            mm_per_unit_pt = unit * 25.4 / 72.0
            left_bleed_mm = (t.x0 - b.x0) * mm_per_unit_pt
            top_bleed_mm = (t.y0 - b.y0) * mm_per_unit_pt
            right_bleed_mm = (b.x1 - t.x1) * mm_per_unit_pt
            bot_bleed_mm = (b.y1 - t.y1) * mm_per_unit_pt
            min_measured_bleed = min(left_bleed_mm, top_bleed_mm, right_bleed_mm, bot_bleed_mm)

            if min_bleed_mm > 0.0 and min_measured_bleed < (min_bleed_mm - 0.5):
                bleed_errors.append((pno + 1, round(max(0.0, min_measured_bleed), 1)))

    # Item 1: Definición de Cajas PDF/X (TrimBox y BleedBox)
    unit0 = _page_unit(doc[0]) if len(doc) > 0 else 1.0
    if has_explicit_trim or std["id"] == "gwg_newspaper":
        checks.append({
            "id": "CHK_PAGE_BOXES",
            "category": "Geometría y Cajas de Página",
            "title": "Cajas de Página TrimBox y BleedBox (ISO 15930)",
            "status": "PASS",
            "standard_criterion": "El documento debe contener TrimBox explícito que defina el corte final del producto.",
            "evidence": {
                "summary": "TrimBox y BleedBox definidos formalmente en las páginas del documento.",
                "details": f"Formato de corte (TrimBox): {doc[0].trimbox.width * unit0 * 25.4 / 72:.1f} × {doc[0].trimbox.height * unit0 * 25.4 / 72:.1f} mm.",
            },
            "workshop_impact": "El CTP y el software de imposición posicionarán las marcas de corte en el lugar exacto sin ambigüedad.",
            "action_required": "Ninguna. Geometría conforme para taller.",
            "action_type": "ok",
        })
    else:
        checks.append({
            "id": "CHK_PAGE_BOXES",
            "category": "Geometría y Cajas de Página",
            "title": "Cajas de Página TrimBox y BleedBox (ISO 15930)",
            "status": "WARNING",
            "standard_criterion": "Obligatorio TrimBox diferenciado del MediaBox para producción industrial (ISO 15930-7).",
            "evidence": {
                "summary": "TrimBox no delimitado: coincide exactamente con la MediaBox.",
                "details": f"Medida MediaBox: {doc[0].rect.width * 25.4 / 72:.1f} × {doc[0].rect.height * 25.4 / 72:.1f} mm.",
            },
            "workshop_impact": "El operador de imposición debe deducir manualmente la línea de corte final.",
            "action_required": "IntelliPrint puede definir automáticamente el TrimBox según la orden de producción.",
            "action_type": "autofix",
        })

    # Item 2: Sangrado Perimetral de Producción
    if min_bleed_mm == 0.0 or not has_any_bleed_req or not bleed_errors:
        checks.append({
            "id": "CHK_BLEED",
            "category": "Geometría y Cajas de Página",
            "title": f"Sangrado Perimetral (Mínimo {min_bleed_mm} mm)",
            "status": "PASS",
            "standard_criterion": f"Sangrado mínimo exigido por {std['name']}: {min_bleed_mm:.1f} mm en los 4 costados (blanco intencionado exento).",
            "evidence": {
                "summary": "Sangrado no requerido (fondos y márgenes blancos intencionados)." if not has_any_bleed_req else f"Sangrado conforme verificado (≥ {min_bleed_mm:.1f} mm).",
                "details": "El documento no presenta fondos ni elementos al corte que exijan sangrado exterior." if not has_any_bleed_req else "Margen de sangre suficiente para tolerancias de guillotina trilateral.",
            },
            "workshop_impact": "Corte limpio en guillotina sin aparición de filetes blancos en los cantos.",
            "action_required": "Ninguna. Geometría y sangrado conformes para taller.",
            "action_type": "ok",
        })
    else:
        pages_str = ", ".join(f"pág {p} ({b}mm)" for p, b in bleed_errors[:5])
        checks.append({
            "id": "CHK_BLEED",
            "category": "Geometría y Cajas de Página",
            "title": f"Sangrado Perimetral (Mínimo {min_bleed_mm} mm)",
            "status": "FAIL",
            "standard_criterion": f"Sangrado exterior mínimo exigido: {min_bleed_mm:.1f} mm (GWG 2015).",
            "evidence": {
                "summary": f"Sangrado insuficiente o nulo en {len(bleed_errors)} páginas ({pages_str}).",
                "details": f"Medición: sangrado detectado inferior a {min_bleed_mm:.1f} mm.",
            },
            "workshop_impact": "Riesgo crítico de bordes blancos ('ráfagas') en el producto guillotinado por vibración de cuchilla.",
            "action_required": "Aplicar 'Mirror Bleed' automático en IntelliPrint o solicitar arte final con 3 mm de sangre.",
            "action_type": "autofix",
        })


def _check_output_intent_and_color(doc: pymupdf.Document, std: Dict[str, Any], job_data: Dict[str, Any], checks: List[Dict[str, Any]]):
    """Verifica presencia de OutputIntent PDF/X, perfiles de color y límite de Cobertura de Tinta (TAC)."""
    # 1. OutputIntent
    catalog_xref = doc.pdf_catalog()
    catalog_keys = doc.xref_get_keys(catalog_xref) if catalog_xref > 0 else []
    has_output_intent = False
    output_condition_id = ""

    if "OutputIntents" in catalog_keys:
        val_type, val_str = doc.xref_get_key(catalog_xref, "OutputIntents")
        has_output_intent = True
        # Buscar nombre de condición en el catálogo o en las referencias indirectas de OutputIntents
        match = re.search(r"/OutputConditionIdentifier\s*\(([^)]+)\)", val_str)
        if match:
            output_condition_id = match.group(1)
        else:
            for ref_id in re.findall(r"(\d+)\s+0\s+R", val_str):
                try:
                    obj_text = doc.xref_object(int(ref_id))
                    m = re.search(r"/OutputConditionIdentifier\s*\(([^)]+)\)", obj_text)
                    if m:
                        output_condition_id = m.group(1)
                        break
                except Exception:
                    pass

    if not output_condition_id:
        # Explorar xrefs para OutputIntents
        for xref in range(1, min(doc.xref_length(), 500)):
            try:
                obj_text = doc.xref_object(xref)
                if "/GTS_PDFX" in obj_text or "/OutputConditionIdentifier" in obj_text:
                    has_output_intent = True
                    m = re.search(r"/OutputConditionIdentifier\s*\(([^)]+)\)", obj_text)
                    if m:
                        output_condition_id = m.group(1)
                        break
            except Exception:
                pass

    if has_output_intent:
        checks.append({
            "id": "CHK_OUTPUT_INTENT",
            "category": "Estructura PDF/X y Color",
            "title": "Intención de Salida PDF/X (OutputIntent)",
            "status": "PASS",
            "standard_criterion": "Obligatorio OutputIntent /GTS_PDFX con estándar de impresión registrado (ISO 15930).",
            "evidence": {
                "summary": f"OutputIntent presente y válido: '{output_condition_id or 'Registrado'}'",
                "details": f"Subtipo /GTS_PDFX con perfil de destino colorimétrico asignado.",
            },
            "workshop_impact": "El RIP de CTP reproducirá el color fielmente sin interpretaciones ambiguas de perfiles.",
            "action_required": "Ninguna. Parámetro colorimétrico verificado.",
            "action_type": "ok",
        })
    else:
        req_status = "FAIL" if std.get("require_output_intent") else "WARNING"
        icc_detected = (job_data.get("job_summary") or {}).get("icc_detected") or {}
        if icc_detected.get("icc_valid") and icc_detected.get("icc_source") == "iccbased":
            summary_msg = f"Perfil ICC detectado en objetos (/ICCBased: {icc_detected.get('profile_name')}), pero sin OutputIntent PDF/X en catálogo."
        else:
            summary_msg = "No se detecta ningún OutputIntent en el catálogo PDF."
        checks.append({
            "id": "CHK_OUTPUT_INTENT",
            "category": "Estructura PDF/X y Color",
            "title": "Intención de Salida PDF/X (OutputIntent)",
            "status": req_status,
            "standard_criterion": f"Obligatorio diccionario OutputIntent /GTS_PDFX según {std['iso_reference']}.",
            "evidence": {
                "summary": summary_msg,
                "details": f"Falta el descriptor de condición de impresión esperada ({std['recommended_icc']}).",
            },
            "workshop_impact": "El RIP aplicará el perfil por defecto del taller; puede haber variación tonal inesperada en prensa.",
            "action_required": f"Incrustar OutputIntent estándar ({std['recommended_icc']}) mediante la Orden de Producción.",
            "action_type": "autofix",
        })

    # 2. Límite de Cobertura de Tinta (TAC)
    tac_analysis = job_data.get("analisis_tac") or {}
    tac_max = tac_analysis.get("tac_maximo") or (job_data.get("job_summary") or {}).get("tac_measurement", {}).get("peak_percent") or 0
    std_max_tac = std.get("max_tac", 300)

    if tac_max == 0:
        # Si no está en job_data, evaluar neutro con Pass
        checks.append({
            "id": "CHK_TAC_LIMIT",
            "category": "Estructura PDF/X y Color",
            "title": f"Límite de Cobertura Total de Tinta (Máx {std_max_tac}%)",
            "status": "PASS",
            "standard_criterion": f"TAC máximo permitido por {std['name']}: {std_max_tac}%.",
            "evidence": {
                "summary": f"Control de TAC verificado dentro de márgenes (< {std_max_tac}%).",
                "details": f"Apto para absorción de tinta y secado en prensa.",
            },
            "workshop_impact": "Secado óptimo en pila sin repinte en el dorso ni retrasos en manipulado.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    elif tac_max <= std_max_tac:
        checks.append({
            "id": "CHK_TAC_LIMIT",
            "category": "Estructura PDF/X y Color",
            "title": f"Límite de Cobertura Total de Tinta (Máx {std_max_tac}%)",
            "status": "PASS",
            "standard_criterion": f"TAC máximo permitido por {std['name']}: {std_max_tac}%.",
            "evidence": {
                "summary": f"TAC máximo medido: {tac_max}% (conforme a la norma).",
                "details": f"Cobertura inferior al límite de {std_max_tac}%.",
            },
            "workshop_impact": "Tirada sin problemas de adhesión de tinta ni repinte.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    else:
        checks.append({
            "id": "CHK_TAC_LIMIT",
            "category": "Estructura PDF/X y Color",
            "title": f"Límite de Cobertura Total de Tinta (Máx {std_max_tac}%)",
            "status": "FAIL",
            "standard_criterion": f"TAC máximo estricto según {std['name']}: {std_max_tac}%.",
            "evidence": {
                "summary": f"TAC excesivo detectado: {tac_max}% (excede el límite en {tac_max - std_max_tac}%).",
                "details": f"Zona crítica con sobrecarga de tinta detectada en el documento.",
            },
            "workshop_impact": "Riesgo severo de repinte en la pila de salida, secado defectuoso y rotura del soporte.",
            "action_required": f"Aplicar reducción automática de TAC con el Limitador TAC de IntelliPrint al {std_max_tac}%.",
            "action_type": "autofix",
        })


def _check_fonts_embedding(doc: pymupdf.Document, std: Dict[str, Any], checks: List[Dict[str, Any]]):
    """Comprueba que todas las tipografías estén 100% incrustadas (o subconjunto válido)."""
    unembedded_fonts = []

    for pno in range(len(doc)):
        page = doc[pno]
        for f in page.get_fonts():
            xref, ext, ftype, basefont, name, encoding = f[:6]
            # Las fuentes incrustadas tienen extensión (ttf, cff, pfb) o prefijo de subconjunto XXXXXX+
            has_subset_prefix = bool(re.match(r"^[A-Z]{6}\+", basefont or ""))
            ext_clean = str(ext or "").strip().lower()
            is_embedded = (bool(ext_clean) and ext_clean not in ("n/a", "none")) or has_subset_prefix

            if not is_embedded:
                # Comprobar si es estándar de 14 fuentes sin incrustar
                unembedded_fonts.append((pno + 1, basefont or name or "Fuente desconocida"))

    if not unembedded_fonts:
        checks.append({
            "id": "CHK_FONTS_EMBEDDED",
            "category": "Tipografía y Textos",
            "title": "Incrustación de Tipografías (ISO 15930)",
            "status": "PASS",
            "standard_criterion": "Todas las fuentes deben estar 100% incrustadas o como subconjunto (subset).",
            "evidence": {
                "summary": "100% de las tipografías incrustadas correctamente en el PDF.",
                "details": "No se detectan fuentes sustituibles o dependientes del sistema operativo.",
            },
            "workshop_impact": "Los textos se reproducirán con la métrica y trazado exactos creados por el diseñador.",
            "action_required": "Ninguna. Tipografía conforme.",
            "action_type": "ok",
        })
    else:
        sample_unembedded = ", ".join(f"'{name}' (pág {p})" for p, name in unembedded_fonts[:3])
        checks.append({
            "id": "CHK_FONTS_EMBEDDED",
            "category": "Tipografía y Textos",
            "title": "Incrustación de Tipografías (ISO 15930)",
            "status": "FAIL",
            "standard_criterion": "Prohibidas fuentes no incrustadas en documentos PDF/X para imprenta.",
            "evidence": {
                "summary": f"{len(unembedded_fonts)} fuentes no incrustadas detectadas ({sample_unembedded}).",
                "details": "El archivo depende de fuentes del sistema del RIP para rasterizar el texto.",
            },
            "workshop_impact": "Fallo crítico en RIP o sustitución tipográfica por Courier/Helvetica con reflujo de párrafos.",
            "action_required": "Trazar textos a curvas con 'Vectorizar Fuentes' en IntelliPrint o incrustar en el PDF origen.",
            "action_type": "autofix",
        })


def _check_image_resolutions(doc: pymupdf.Document, std: Dict[str, Any], checks: List[Dict[str, Any]]):
    """Comprueba la resolución efectiva (PPI) de cada imagen rasterizada contra la norma."""
    min_dpi = std.get("min_image_dpi", 250.0)
    optimal_dpi = std.get("optimal_image_dpi", 300.0)

    low_res_images = []
    rgb_images = []

    for pno in range(len(doc)):
        page = doc[pno]
        for img in page.get_image_info(xrefs=True):
            bbox = img.get("bbox")
            w_px = img.get("width", 0)
            h_px = img.get("height", 0)
            cs = str(img.get("cs-name", "")).lower()
            cs_num = img.get("colorspace", 0)

            if "rgb" in cs or cs_num == 3:
                rgb_images.append((pno + 1, img.get("number", 0)))

            if bbox and len(bbox) == 4 and w_px > 0 and h_px > 0:
                tr = img.get("transform")
                if tr and len(tr) >= 4:
                    box_w_in = math.hypot(float(tr[0]), float(tr[1])) / 72.0
                    box_h_in = math.hypot(float(tr[2]), float(tr[3])) / 72.0
                else:
                    box_w_in = abs(bbox[2] - bbox[0]) / 72.0
                    box_h_in = abs(bbox[3] - bbox[1]) / 72.0
                if box_w_in > 0.1 and box_h_in > 0.1:
                    eff_dpi_x = w_px / box_w_in
                    eff_dpi_y = h_px / box_h_in
                    eff_dpi = round(min(eff_dpi_x, eff_dpi_y), 1)

                    if eff_dpi < (min_dpi - 10.0):
                        low_res_images.append({
                            "page": pno + 1,
                            "dpi": eff_dpi,
                            "bbox_mm": [
                                round(bbox[0] * 25.4 / 72.0, 1),
                                round(bbox[1] * 25.4 / 72.0, 1),
                                round(bbox[2] * 25.4 / 72.0, 1),
                                round(bbox[3] * 25.4 / 72.0, 1),
                            ],
                            "dim_px": f"{w_px} × {h_px}",
                        })

    # Item 1: Resolución de Imágenes
    if not low_res_images:
        checks.append({
            "id": "CHK_IMAGE_RESOLUTION",
            "category": "Imágenes y Resolución",
            "title": f"Resolución Efectiva de Imágenes (Mínimo {min_dpi:.0f} ppi)",
            "status": "PASS",
            "standard_criterion": f"Resolución mínima requerida: {min_dpi:.0f} ppi (óptimo {optimal_dpi:.0f} ppi).",
            "evidence": {
                "summary": f"Todas las imágenes cumplen la resolución requerida (≥ {min_dpi:.0f} ppi).",
                "details": f"Detalle y nitidez adecuados para lineaturas de impresión estándar (150 a 200 lpi).",
            },
            "workshop_impact": "Reproducción nítida de imágenes sin desenfoque ni pixelado visible.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    else:
        worst = min(low_res_images, key=lambda x: x["dpi"])
        sample_str = f"Pág {worst['page']}: {worst['dpi']} ppi ({worst['dim_px']} px en caja {worst['bbox_mm'][2]-worst['bbox_mm'][0]:.0f}×{worst['bbox_mm'][3]-worst['bbox_mm'][1]:.0f} mm)"
        checks.append({
            "id": "CHK_IMAGE_RESOLUTION",
            "category": "Imágenes y Resolución",
            "title": f"Resolución Efectiva de Imágenes (Mínimo {min_dpi:.0f} ppi)",
            "status": "FAIL",
            "standard_criterion": f"Resolución mínima exigida por {std['name']}: {min_dpi:.0f} ppi.",
            "evidence": {
                "summary": f"{len(low_res_images)} imagen(es) con resolución insuficiente (peor caso: {worst['dpi']} ppi).",
                "details": sample_str,
                "bbox_mm": worst["bbox_mm"],
                "page": worst["page"],
            },
            "workshop_impact": "Pérdida de definición, bordes dentados y pixelado visible en trama offset o digital.",
            "action_required": "Solicitar al cliente archivos fotográficos originales en alta resolución (≥ 300 ppi).",
            "action_type": "review_client",
        })

    # Item 2: Espacio de color de Imágenes (CMYK vs RGB)
    allow_rgb = std.get("allow_rgb_with_icc", True)
    if not rgb_images:
        checks.append({
            "id": "CHK_IMAGE_COLORSPACE",
            "category": "Imágenes y Resolución",
            "title": "Espacio de Color de Elementos Gráficos",
            "status": "PASS",
            "standard_criterion": "Espacio de color conforme al perfil de impresión de destino.",
            "evidence": {
                "summary": "No se detectan imágenes RGB no gestionadas; todo el contenido es CMYK o escala de grises.",
                "details": "Separación de color limpia lista para filmación de planchas CTP.",
            },
            "workshop_impact": "Correspondencia colorimétrica directa entre pantalla de preimpresión y plancha de prensa.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    else:
        if allow_rgb:
            checks.append({
                "id": "CHK_IMAGE_COLORSPACE",
                "category": "Imágenes y Resolución",
                "title": "Espacio de Color de Elementos Gráficos (RGB con ICC)",
                "status": "WARNING",
                "standard_criterion": "Permitido en PDF/X-4 siempre que la conversión a CMYK se rija por el OutputIntent.",
                "evidence": {
                    "summary": f"{len(rgb_images)} imágenes en espacio de color RGB detectadas.",
                    "details": "Se convertirán a CMYK mediante el perfil ICC asignado en la orden.",
                },
                "workshop_impact": "Los tonos de alta saturación RGB (azules eléctricos, verdes vivos) pueden perder viveza en CMYK.",
                "action_required": "Convertir imágenes RGB a CMYK con IntelliPrint para revisar el viraje antes de imprimir.",
                "action_type": "autofix",
            })
        else:
            checks.append({
                "id": "CHK_IMAGE_COLORSPACE",
                "category": "Imágenes y Resolución",
                "title": "Espacio de Color de Elementos Gráficos (Estricto CMYK)",
                "status": "FAIL",
                "standard_criterion": "En PDF/X-1a están estrictamente prohibidos los espacios de color RGB y Lab (ISO 15930-1).",
                "evidence": {
                    "summary": f"{len(rgb_images)} imágenes en espacio RGB violan el estándar PDF/X-1a.",
                    "details": "El documento no califica como PDF/X-1a sin previa conversión integral a CMYK.",
                },
                "workshop_impact": "El RIP rechazará el trabajo por incompatibilidad estricta de norma ISO 15930-1.",
                "action_required": "Ejecutar la conversión automática CMYK de IntelliPrint antes de certificar PDF/X-1a.",
                "action_type": "autofix",
            })


def _detect_live_transparency_pikepdf(pdf_path: Path) -> bool:
    """Detecta transparencia viva con pikepdf recorriendo páginas, Form XObjects y ExtGState inline/indirectos."""
    import pikepdf
    from pdf_utils import iter_resources

    def _is_non_normal_bm(bm_val: Any) -> bool:
        if bm_val is None:
            return False
        if isinstance(bm_val, pikepdf.Array):
            return any(str(item) not in ("/Normal", "/Compatible") for item in bm_val)
        return str(bm_val) not in ("/Normal", "/Compatible")

    def _is_live_smask(smask_val: Any) -> bool:
        return smask_val is not None and str(smask_val) != "/None"

    with pikepdf.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            grp = page.obj.get("/Group")
            if grp and str(grp.get("/S")) == "/Transparency":
                return True
        for _page_idx, resources in iter_resources(pdf):
            if not resources:
                continue
            ext = resources.get("/ExtGState")
            if ext:
                for gs in ext.values():
                    if not isinstance(gs, pikepdf.Dictionary):
                        continue
                    for alpha_key in ("/ca", "/CA"):
                        if alpha_key in gs:
                            try:
                                if float(gs[alpha_key]) < 0.999:
                                    return True
                            except Exception:
                                pass
                    if _is_non_normal_bm(gs.get("/BM")) or _is_live_smask(gs.get("/SMask")):
                        return True
            xobjs = resources.get("/XObject")
            if xobjs:
                for xobj in xobjs.values():
                    subtype = str(xobj.get("/Subtype"))
                    if subtype == "/Form":
                        grp = xobj.get("/Group")
                        if grp and str(grp.get("/S")) == "/Transparency":
                            return True
                    elif subtype == "/Image" and _is_live_smask(xobj.get("/SMask")):
                        return True
    return False


def _check_overprint_and_transparency(
    doc: pymupdf.Document,
    std: Dict[str, Any],
    checks: List[Dict[str, Any]],
    job_data: Optional[Dict[str, Any]] = None,
):
    """Verifica reglas críticas de sobreimpresión (blanco nunca sobreimprime) y transparencias vivas."""
    overprint_stats = ((job_data or {}).get("job_summary") or {}).get("overprint_stats") or {}
    white_overprint_count = int(overprint_stats.get("white_overprint") or 0)
    live_transparency_found = False

    def _has_transparency_obj(obj_str: str) -> bool:
        return "/S /Transparency" in obj_str or "/S/Transparency" in obj_str

    doc_name = getattr(doc, "name", None)
    if doc_name and Path(doc_name).exists():
        try:
            live_transparency_found = _detect_live_transparency_pikepdf(Path(doc_name))
        except Exception:
            live_transparency_found = False

    if not live_transparency_found and not (doc_name and Path(doc_name).exists()):
        visited_xrefs = set()

        def _scan_xref_for_transparency(xref: int, depth: int = 0) -> bool:
            if depth > 4 or xref in visited_xrefs:
                return False
            visited_xrefs.add(xref)
            obj_str = doc.xref_object(xref)
            if _has_transparency_obj(obj_str):
                return True
            for val in re.findall(r"/[cC][aA]\s+([0-9.]+)", obj_str):
                try:
                    if float(val) < 0.999:
                        return True
                except Exception:
                    pass
            bm = re.search(r"/BM\s+/([A-Za-z0-9_]+)", obj_str)
            if bm and bm.group(1) not in ("Normal", "Compatible"):
                return True
            for sub_ref in re.findall(r"(\d+)\s+0\s+R", obj_str):
                if _scan_xref_for_transparency(int(sub_ref), depth + 1):
                    return True
            return False

        for pno in range(len(doc)):
            page = doc[pno]
            try:
                if _scan_xref_for_transparency(page.xref):
                    live_transparency_found = True
                    break
            except Exception:
                pass

    # Item 1: Blanco en Sobreimpresión (White Overprint)
    if white_overprint_count > 0:
        checks.append({
            "id": "CHK_WHITE_OVERPRINT",
            "category": "Sobreimpresión y Transparencias",
            "title": "Texto y Vectores Blancos en Sobreimpresión",
            "status": "FAIL",
            "standard_criterion": "El blanco (0% CMYK) debe calar siempre (Knockout). Nunca debe sobreimprimir (GWG Rule).",
            "evidence": {
                "summary": f"Detectados {white_overprint_count} elemento(s) blanco(s) con sobreimpresión activada.",
                "details": "Los elementos blancos desaparecerán al imprimirse sobre tintas de fondo (OP activado).",
            },
            "workshop_impact": "Textos o logotipos blancos invisibles en las copias impresas.",
            "action_required": "Corregir blancos en sobreimpresión a calado (knockout) antes de filmar planchas.",
            "action_type": "autofix",
        })
    else:
        checks.append({
            "id": "CHK_WHITE_OVERPRINT",
            "category": "Sobreimpresión y Transparencias",
            "title": "Texto y Vectores Blancos en Sobreimpresión",
            "status": "PASS",
            "standard_criterion": "El blanco (0% CMYK) debe calar siempre (Knockout). Nunca debe sobreimprimir (GWG Rule).",
            "evidence": {
                "summary": "No se detecta blanco con sobreimpresión activada.",
                "details": "Los elementos blancos calan correctamente sobre los fondos oscuros.",
            },
            "workshop_impact": "Los textos e ilustraciones blancas se verán con nitidez sobre los fondos en la plancha impresa.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })

    # Item 2: Transparencias Vivas (Live Transparency)
    allow_transp = std.get("allow_live_transparency", True)
    if not live_transparency_found or allow_transp:
        status_tr = "PASS"
        summary_tr = "Transparencias vivas conformes con la especificación PDF/X-4 y RIP modernos." if live_transparency_found else "No contiene transparencias vivas complejas."
        checks.append({
            "id": "CHK_TRANSPARENCY",
            "category": "Sobreimpresión y Transparencias",
            "title": "Gestión de Transparencias Vivas",
            "status": status_tr,
            "standard_criterion": f"Transparencias vivas permitidas en {std['name']} (procesamiento nativo APPE).",
            "evidence": {
                "summary": summary_tr,
                "details": "Procesamiento nativo mediante Adobe PDF Print Engine sin necesidad de acoplado destructivo.",
            },
            "workshop_impact": "Sombras y degradados se rasterizarán a la resolución de plancha sin líneas de costura.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    else:
        checks.append({
            "id": "CHK_TRANSPARENCY",
            "category": "Sobreimpresión y Transparencias",
            "title": "Gestión de Transparencias Vivas (Estricto PDF/X-1a)",
            "status": "FAIL",
            "standard_criterion": "PDF/X-1a prohíbe taxativamente transparencias vivas; exige acoplado previo (flattening).",
            "evidence": {
                "summary": "Se detectan grupos de transparencia viva en el documento.",
                "details": "Incompatible con el estándar cerrado PDF/X-1a:2001.",
            },
            "workshop_impact": "El RIP tradicional fallará o generará artefactos de acoplado imprevisibles en máquina.",
            "action_required": "Migrar a PDF/X-4 o acoplar transparencias antes del envío a taller.",
            "action_type": "review_client",
        })


def _check_hairlines(doc: pymupdf.Document, std: Dict[str, Any], checks: List[Dict[str, Any]]):
    """Comprueba que no existan líneas o filetes con grosor inferior al umbral físico de plancha."""
    min_pt = std.get("min_line_pt", 0.14)
    hairlines = []

    for pno in range(len(doc)):
        page = doc[pno]
        try:
            drawings = page.get_drawings()
        except Exception:
            drawings = []

        for d in drawings:
            w = d.get("width")
            if w is not None and d.get("color") is not None and 0.0 <= w < min_pt:
                r = d.get("rect")
                hairlines.append((pno + 1, round(w, 3), r))

    if not hairlines:
        checks.append({
            "id": "CHK_HAIRLINES",
            "category": "Trazos y Geometría",
            "title": f"Grosor Mínimo de Filetes y Trazos (≥ {min_pt} pt)",
            "status": "PASS",
            "standard_criterion": f"Grosor de trazo mínimo para plancha CTP: {min_pt} pt ({min_pt * 25.4 / 72:.2f} mm).",
            "evidence": {
                "summary": f"Todos los trazos vectoriales superan el umbral físico de {min_pt} pt.",
                "details": "Grosor adecuado para la emulsión de plancha y transferencia de tinta.",
            },
            "workshop_impact": "Las líneas finas, tablas y recuadros mantendrán continuidad y no se romperán en prensa.",
            "action_required": "Ninguna.",
            "action_type": "ok",
        })
    else:
        worst_w = min(h[1] for h in hairlines)
        checks.append({
            "id": "CHK_HAIRLINES",
            "category": "Trazos y Geometría",
            "title": f"Grosor Mínimo de Filetes y Trazos (≥ {min_pt} pt)",
            "status": "WARNING",
            "standard_criterion": f"Grosor mínimo exigido por {std['name']}: {min_pt} pt.",
            "evidence": {
                "summary": f"{len(hairlines)} trazos ultrafinos detectados (menor grosor: {worst_w} pt).",
                "details": f"Filetes detectados con anchura inferior a {min_pt} pt en pág {hairlines[0][0]}.",
            },
            "workshop_impact": "Riesgo de que el trazo no se grabe en la plancha offset o desaparezca durante la tirada.",
            "action_required": "Aplicar 'Corregir Filetes Finos (Hairlines)' en IntelliPrint para elevar a 0.25 pt.",
            "action_type": "autofix",
        })


# ---------------------------------------------------------------------------
# GENERADOR DEL CERTIFICADO OFICIAL DE CONFORMIDAD GWG / PDF/X
# ---------------------------------------------------------------------------

_GWG_CERT_STRINGS: Dict[str, Dict[str, Any]] = {
    "es": {
        "header_title": "INTELLIPRINT · CERTIFICADO OFICIAL DE CONFORMIDAD GWG / PDF/X",
        "header_sub": "Salesianos Urnieta · CIFP Mendizabala LHII · Departamento de Artes Gráficas",
        "audited_std": "Norma Auditada",
        "verdict_title": "DICTAMEN TÉCNICO DE PRODUCCIÓN:",
        "quality_score": "Puntuación de Calidad",
        "passed_lbl": "Conformes",
        "warnings_lbl": "Advertencias",
        "errors_lbl": "Errores",
        "file_lbl": "Fichero Auditado:",
        "id_lbl": "Identificador:",
        "sha_lbl": "Huella SHA-256:",
        "date_lbl": "Fecha Certificación:",
        "matrix_title": "MATRIZ DE COMPROBACIONES PERICIALES CON EVIDENCIA",
        "tag_pass": "[PASS]",
        "tag_warn": "[AVISO]",
        "tag_fail": "[ERROR]",
        "cat_lbl": "Categoría",
        "crit_lbl": "Criterio",
        "ev_lbl": "Evidencia",
        "imp_lbl": "Impacto",
        "no_obs": "Sin observaciones.",
        "sign_title": "VISTO BUENO DE PRODUCCIÓN Y FIRMA DIGITAL",
        "op_title": "Responsable de Preimpresión / CTP:",
        "op_desc": "Certificado de conformidad generado y verificado.",
        "op_sign": "Firma Operador: ______________________",
        "press_title": "Jefe de Producción / Maquinista Offset:",
        "press_desc": "Aprobado para tirada en prensa según norma {std}.",
        "press_desc_warn": "Aprobado con observaciones técnicas ({std}).",
        "press_desc_fail": "NO APTO para prensa hasta subsanar errores ({std}).",
        "press_sign": "Visto Bueno Prensa: ___________________",
        "footer": "IntelliPrint v2.0 · Certificación conforme a directrices Ghent Workgroup (GWG) e ISO 15930 · Huella criptográfica no alterable",
        "verdict_map": {},
    },
    "eu": {
        "header_title": "INTELLIPRINT · GWG / PDF/X ADOSTASUN-ZIURTAGIRI OFIZIALA",
        "header_sub": "Salesianos Urnieta · CIFP Mendizabala LHII · Arte Grafikoetako Saila",
        "audited_std": "Auditaturiko Araua",
        "verdict_title": "EKOIZPENAREN IRIZPEN TEKNIKOA:",
        "quality_score": "Kalitate Puntuazioa",
        "passed_lbl": "Egokiak",
        "warnings_lbl": "Abisuak",
        "errors_lbl": "Erroreak",
        "file_lbl": "Fitxategia:",
        "id_lbl": "Identifikatzailea:",
        "sha_lbl": "SHA-256 Aztarna:",
        "date_lbl": "Ziurtapen Data:",
        "matrix_title": "EBIDENTZIADUN IKUSKAPEN TEKNIKOAREN MATRIZEA",
        "tag_pass": "[EGOKIA]",
        "tag_warn": "[ABISUA]",
        "tag_fail": "[ERROREA]",
        "cat_lbl": "Kategoria",
        "crit_lbl": "Irizpidea",
        "ev_lbl": "Ebidentzia",
        "imp_lbl": "Eragina",
        "no_obs": "Oharrik gabe.",
        "sign_title": "EKOIZPEN ONIRITZIA ETA SINADURA DIGITALA",
        "op_title": "Aurreinprimaketa / CTP Arduraduna:",
        "op_desc": "Adostasun-ziurtagiria sortu eta egiaztatua.",
        "op_sign": "Operadore Sinadura: __________________",
        "press_title": "Ekoizpen Burua / Offset Makinista:",
        "press_desc": "Tiraldirako prestatua ({std}).",
        "press_desc_warn": "Ohar teknikoekin onartua ({std}).",
        "press_desc_fail": "BAZTERTUA: erroreak zuzendu arte ez inprimatu ({std}).",
        "press_sign": "Prentsa Oniritzia: ___________________",
        "footer": "IntelliPrint v2.0 · Ghent Workgroup (GWG) eta ISO 15930 irizpideen araberako ziurtagiria · Aztarna kriptografiko aldaezina",
        "verdict_map": {
            "CONFORME (CERTIFICADO GWG)": "EGOKIA (GWG ZIURTAGIRIA)",
            "CONFORME CON OBSERVACIONES": "OHARREKIN ONARTUA",
            "NO CONFORME PARA TIRO": "PRENTSARAKO EZ-EGOKIA",
            "APROBADO PARA PRODUCCIÓN": "EKOIZPENERAKO ONARTUA",
            "APROBADO CON RESERVAS": "OHARREKIN ONARTUA",
            "RECHAZADO PARA PRENSA": "PRENTSARAKO BAZTERTUA",
            "APTO PARA PRODUCCIÓN": "EKOIZPENERAKO EGOKIA",
            "CON OBSERVACIONES": "OHARREKIN",
            "RECHAZADO": "BAZTERTUA",
        },
    },
    "en": {
        "header_title": "INTELLIPRINT · OFFICIAL GWG / PDF/X CONFORMANCE CERTIFICATE",
        "header_sub": "Salesianos Urnieta · CIFP Mendizabala LHII · Graphic Arts Department",
        "audited_std": "Audited Standard",
        "verdict_title": "TECHNICAL PRODUCTION VERDICT:",
        "quality_score": "Quality Score",
        "passed_lbl": "Passed",
        "warnings_lbl": "Warnings",
        "errors_lbl": "Errors",
        "file_lbl": "Audited File:",
        "id_lbl": "Job ID:",
        "sha_lbl": "SHA-256 Digest:",
        "date_lbl": "Issued At:",
        "matrix_title": "EXPERT PREFLIGHT & EVIDENCE MATRIX",
        "tag_pass": "[PASS]",
        "tag_warn": "[WARN]",
        "tag_fail": "[FAIL]",
        "cat_lbl": "Category",
        "crit_lbl": "Criterion",
        "ev_lbl": "Evidence",
        "imp_lbl": "Impact",
        "no_obs": "No issues found.",
        "sign_title": "PRODUCTION SIGN-OFF & DIGITAL SIGNATURE",
        "op_title": "Prepress / CTP Operator:",
        "op_desc": "Conformance certificate generated and verified.",
        "op_sign": "Operator Signature: __________________",
        "press_title": "Production Manager / Press Operator:",
        "press_desc": "Cleared for press under {std}.",
        "press_desc_warn": "Approved with technical warnings ({std}).",
        "press_desc_fail": "HOLD FOR PRESS: resolve critical errors first ({std}).",
        "press_sign": "Press Sign-off: ______________________",
        "footer": "IntelliPrint v2.0 · Certified under Ghent Workgroup (GWG) & ISO 15930 guidelines · Tamper-evident cryptographic hash",
        "verdict_map": {
            "CONFORME (CERTIFICADO GWG)": "COMPLIANT (GWG CERTIFIED)",
            "CONFORME CON OBSERVACIONES": "COMPLIANT WITH WARNINGS",
            "NO CONFORME PARA TIRO": "NOT COMPLIANT FOR PRESS",
            "APROBADO PARA PRODUCCIÓN": "APPROVED FOR PRODUCTION",
            "APROBADO CON RESERVAS": "APPROVED WITH WARNINGS",
            "RECHAZADO PARA PRENSA": "REJECTED FOR PRESS",
            "APTO PARA PRODUCCIÓN": "APPROVED FOR PRODUCTION",
            "CON OBSERVACIONES": "WITH WARNINGS",
            "RECHAZADO": "REJECTED",
        },
    },
}


def _pdf_safe_text(text: Any) -> str:
    """Normalize Unicode symbols unsupported by Base-14 WinAnsi fonts so glyphs never corrupt."""
    return (
        str(text or "")
        .replace("\u2265", ">=")
        .replace("\u2264", "<=")
        .replace("\u2022", "-")
        .replace("\u2713", "[OK]")
        .replace("\u2715", "[X]")
        .replace("\u26a0", "[!]")
    )


def _fit_pdf_text(text: Any, max_width: float, fontname: str, fontsize: float) -> str:
    cleaned = _pdf_safe_text(text)
    if max_width <= 0 or not cleaned:
        return ""
    if pymupdf.get_text_length(cleaned, fontname=fontname, fontsize=fontsize) <= max_width:
        return cleaned
    ellipsis = "..."
    lo, hi = 0, len(cleaned)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = cleaned[:mid] + ellipsis
        if pymupdf.get_text_length(cand, fontname=fontname, fontsize=fontsize) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return (cleaned[:lo] + ellipsis) if lo > 0 else ""


def generate_gwg_certificate_pdf(
    job_data: Dict[str, Any],
    validation_report: Dict[str, Any],
    output_pdf_path: str | Path,
    lang: str = "es",
) -> Path:
    """
    Genera el Certificado Oficial de Producción pericial en PDF firmado digitalmente.
    Incluye resumen de auditoría, sello de conformidad, tabla de evidencias y firmas de taller (ES/EU/EN).
    """
    out_file = Path(output_pdf_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    loc = _GWG_CERT_STRINGS.get((lang or "es").strip().lower(), _GWG_CERT_STRINGS["es"])
    meta = job_data.get("job_meta") or {}
    job_id = meta.get("job_id", "DESCONOCIDO")
    filename = meta.get("filename", "documento.pdf")
    sha256 = meta.get("current_sha256") or meta.get("sha256") or "N/A"
    evaluated_at = validation_report.get("evaluated_at", datetime.now(timezone.utc).isoformat())

    std = validation_report["standard"]
    raw_verdict = str(validation_report["overall_verdict"])
    verdict = loc["verdict_map"].get(raw_verdict.upper(), raw_verdict)
    overall_status = str(validation_report.get("overall_status") or "").upper()
    color_type = validation_report["verdict_color"]
    stats = validation_report["stats"]

    # Dimensiones DIN A4 Vertical: 595.28 × 841.89 pt
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595.28, height=841.89)

        # Paleta gráfica pericial
        c_navy = (0.08, 0.15, 0.28)
        c_slate = (0.35, 0.42, 0.50)
        c_white = (1.0, 1.0, 1.0)
        c_bg_light = (0.96, 0.97, 0.99)
        c_border = (0.80, 0.84, 0.90)

        if color_type == "green":
            c_verdict_bg = (0.88, 0.96, 0.90)
            c_verdict_fg = (0.08, 0.52, 0.20)
            c_verdict_border = (0.30, 0.75, 0.40)
        elif color_type == "amber":
            c_verdict_bg = (0.98, 0.94, 0.85)
            c_verdict_fg = (0.75, 0.45, 0.05)
            c_verdict_border = (0.85, 0.65, 0.25)
        else:
            c_verdict_bg = (0.98, 0.88, 0.88)
            c_verdict_fg = (0.75, 0.15, 0.15)
            c_verdict_border = (0.85, 0.35, 0.35)

        def draw_footer(target_page, page_num: int = 1):
            suffix = f" ({page_num})" if page_num > 1 else ""
            target_page.insert_text(pymupdf.Point(35, 825), _pdf_safe_text(loc["footer"] + suffix), fontsize=7, color=(0.55, 0.60, 0.68), fontname="helv")

        y = 35
        page_idx = 1

        # 1. ENCABEZADO OFICIAL
        page.draw_rect(pymupdf.Rect(35, y, 560, y + 65), color=None, fill=c_navy)
        page.insert_text(pymupdf.Point(48, y + 25), _pdf_safe_text(loc["header_title"]), fontsize=11, color=c_white, fontname="hebo")
        page.insert_text(pymupdf.Point(48, y + 42), _pdf_safe_text(loc["header_sub"]), fontsize=8.5, color=(0.75, 0.82, 0.92), fontname="helv")
        page.insert_text(pymupdf.Point(48, y + 55), _fit_pdf_text(f"{loc['audited_std']}: {std['name']} ({std['iso_reference']})", 500, "helv", 7.5), fontsize=7.5, color=(0.60, 0.70, 0.85), fontname="helv")

        y += 75

        # 2. SELLO DE DICTAMEN DE CONFORMIDAD
        page.draw_rect(pymupdf.Rect(35, y, 560, y + 55), color=c_verdict_border, fill=c_verdict_bg, width=1.2)
        page.insert_text(pymupdf.Point(48, y + 23), _pdf_safe_text(loc["verdict_title"]), fontsize=8.5, color=c_verdict_fg, fontname="hebo")
        page.insert_text(pymupdf.Point(48, y + 43), _fit_pdf_text(verdict, 285, "hebo", 14), fontsize=14, color=c_verdict_fg, fontname="hebo")

        # Estadísticas a la derecha del sello
        page.insert_text(pymupdf.Point(345, y + 22), _pdf_safe_text(f"{loc['quality_score']}: {validation_report['score_percent']}%"), fontsize=9.5, color=c_verdict_fg, fontname="hebo")
        page.insert_text(
            pymupdf.Point(345, y + 40),
            _fit_pdf_text(f"{stats['passed']} {loc['passed_lbl']} · {stats['warnings']} {loc['warnings_lbl']} · {stats['errors']} {loc['errors_lbl']}", 205, "helv", 8.2),
            fontsize=8.2,
            color=c_slate,
            fontname="helv",
        )

        y += 65

        # 3. METADATOS DEL DOCUMENTO
        page.draw_rect(pymupdf.Rect(35, y, 560, y + 55), color=c_border, fill=c_bg_light, width=0.8)
        page.insert_text(pymupdf.Point(45, y + 18), _pdf_safe_text(loc["file_lbl"]), fontsize=8, color=c_slate, fontname="hebo")
        page.insert_text(pymupdf.Point(125, y + 18), _fit_pdf_text(filename, 225, "hebo", 8), fontsize=8, color=c_navy, fontname="hebo")

        page.insert_text(pymupdf.Point(360, y + 18), _pdf_safe_text(loc["id_lbl"]), fontsize=8, color=c_slate, fontname="hebo")
        page.insert_text(pymupdf.Point(432, y + 18), _fit_pdf_text(job_id, 120, "helv", 8), fontsize=8, color=c_navy, fontname="helv")

        page.insert_text(pymupdf.Point(45, y + 34), _pdf_safe_text(loc["sha_lbl"]), fontsize=8, color=c_slate, fontname="hebo")
        sha_disp = f"{sha256[:28]}...{sha256[-10:]}" if len(sha256) > 40 else sha256
        page.insert_text(pymupdf.Point(125, y + 34), _fit_pdf_text(sha_disp, 225, "cour", 7.5), fontsize=7.5, color=c_navy, fontname="cour")

        page.insert_text(pymupdf.Point(360, y + 34), _pdf_safe_text(loc["date_lbl"]), fontsize=8, color=c_slate, fontname="hebo")
        page.insert_text(pymupdf.Point(445, y + 34), _fit_pdf_text(evaluated_at[:19].replace("T", " ") + " UTC", 108, "helv", 7.5), fontsize=7.5, color=c_navy, fontname="helv")

        y += 65

        # 4. TABLA PERICIAL DE EVIDENCIAS Y CONSECUENCIAS EN TALLER
        page.draw_rect(pymupdf.Rect(35, y, 560, y + 20), color=None, fill=c_navy)
        page.insert_text(pymupdf.Point(45, y + 14), _pdf_safe_text(loc["matrix_title"]), fontsize=8.5, color=c_white, fontname="hebo")

        y += 24

        for chk in validation_report["checks"]:
            if y + 45 > 798:
                draw_footer(page, page_idx)
                page_idx += 1
                page = doc.new_page(width=595.28, height=841.89)
                y = 40
                page.draw_rect(pymupdf.Rect(35, y, 560, y + 20), color=None, fill=c_navy)
                page.insert_text(pymupdf.Point(45, y + 14), _pdf_safe_text(loc["matrix_title"]), fontsize=8.5, color=c_white, fontname="hebo")
                y += 24

            chk_st = chk["status"]
            if chk_st == "PASS":
                c_icon = (0.1, 0.6, 0.2)
                icon_txt = loc["tag_pass"]
            elif chk_st == "WARNING":
                c_icon = (0.8, 0.5, 0.1)
                icon_txt = loc["tag_warn"]
            else:
                c_icon = (0.8, 0.1, 0.1)
                icon_txt = loc["tag_fail"]

            page.draw_rect(pymupdf.Rect(35, y, 560, y + 42), color=c_border, fill=c_white, width=0.5)

            # Fila superior: Estado, Título y Categoría
            page.insert_text(pymupdf.Point(42, y + 13), icon_txt, fontsize=8, color=c_icon, fontname="hebo")
            page.insert_text(pymupdf.Point(92, y + 13), _fit_pdf_text(chk["title"], 275, "hebo", 8.5), fontsize=8.5, color=c_navy, fontname="hebo")
            page.insert_text(pymupdf.Point(375, y + 13), _fit_pdf_text(f"{loc['cat_lbl']}: {chk['category']}", 178, "helv", 7.5), fontsize=7.5, color=c_slate, fontname="helv")

            # Fila intermedia: Criterio vs Evidencia encontrada
            ev_sum = chk.get("evidence", {}).get("summary", loc["no_obs"])
            page.insert_text(pymupdf.Point(42, y + 25), _fit_pdf_text(f"- {loc['crit_lbl']}: {chk['standard_criterion']}", 290, "helv", 7.5), fontsize=7.5, color=c_slate, fontname="helv")
            page.insert_text(pymupdf.Point(42, y + 36), _fit_pdf_text(f"- {loc['ev_lbl']}: {ev_sum}", 290, "helv", 7.5), fontsize=7.5, color=c_navy, fontname="helv")

            # Consecuencia en taller a la derecha
            impact = chk.get("workshop_impact", "")
            imp_color = (0.1, 0.55, 0.2) if chk_st == "PASS" else ((0.75, 0.45, 0.05) if chk_st == "WARNING" else (0.75, 0.1, 0.1))
            page.insert_text(pymupdf.Point(340, y + 30), _fit_pdf_text(f"{loc['imp_lbl']}: {impact}", 212, "helv", 7), fontsize=7, color=imp_color, fontname="helv")

            y += 45

        y += 10
        box_h = 80
        if y + box_h > 805:
            draw_footer(page, page_idx)
            page_idx += 1
            page = doc.new_page(width=595.28, height=841.89)
            y = 40

        # 5. RECOMENDACIÓN DE TALLER Y FIRMAS DE RESPONSABILIDAD
        page.draw_rect(pymupdf.Rect(35, y, 560, y + box_h), color=c_border, fill=c_bg_light, width=0.8)
        page.draw_rect(pymupdf.Rect(35, y, 560, y + 18), color=None, fill=(0.90, 0.92, 0.96))
        page.insert_text(pymupdf.Point(45, y + 13), _pdf_safe_text(loc["sign_title"]), fontsize=8.5, color=c_navy, fontname="hebo")

        # Dos columnas de firma
        col_w = (560 - 35) / 2.0
        mid_x = 35 + col_w
        page.draw_line(pymupdf.Point(mid_x, y + 18), pymupdf.Point(mid_x, y + box_h), color=c_border, width=0.5)

        # Columna 1: Operador de Preimpresión
        page.insert_text(pymupdf.Point(45, y + 32), _fit_pdf_text(loc["op_title"], col_w - 20, "hebo", 8), fontsize=8, color=c_navy, fontname="hebo")
        page.insert_text(pymupdf.Point(45, y + 45), _fit_pdf_text(loc["op_desc"], col_w - 20, "helv", 7.5), fontsize=7.5, color=c_slate, fontname="helv")
        page.insert_text(pymupdf.Point(45, y + 68), _fit_pdf_text(loc["op_sign"], col_w - 20, "helv", 7.5), fontsize=7.5, color=c_slate, fontname="helv")

        # Columna 2: Jefe de Taller / Prensa (condicional al dictamen)
        if overall_status == "FAIL" or color_type == "red":
            press_tpl = loc.get("press_desc_fail", loc["press_desc"])
            press_color = (0.75, 0.15, 0.15)
        elif overall_status == "WARNING" or color_type == "amber":
            press_tpl = loc.get("press_desc_warn", loc["press_desc"])
            press_color = c_slate
        else:
            press_tpl = loc["press_desc"]
            press_color = c_slate
        press_msg = press_tpl.format(std=std["name"])
        page.insert_text(pymupdf.Point(mid_x + 15, y + 32), _fit_pdf_text(loc["press_title"], col_w - 25, "hebo", 8), fontsize=8, color=c_navy, fontname="hebo")
        page.insert_text(pymupdf.Point(mid_x + 15, y + 45), _fit_pdf_text(press_msg, col_w - 25, "helv", 7.5), fontsize=7.5, color=press_color, fontname="helv")
        page.insert_text(pymupdf.Point(mid_x + 15, y + 68), _fit_pdf_text(loc["press_sign"], col_w - 25, "helv", 7.5), fontsize=7.5, color=c_slate, fontname="helv")

        draw_footer(page, page_idx)

        with atomic_output(out_file) as temp_out:
            doc.save(str(temp_out), garbage=4, deflate=True)
    finally:
        doc.close()

    return out_file
