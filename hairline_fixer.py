"""
hairline_fixer.py
=================
Motor de engrosamiento de líneas finas (Hairline Fixer) para IntelliPrint.
Ajusta filetes y trazos con grosor inferior a un umbral mínimo (p.ej. 0.25 pt / 0.088 mm)
elevándolos al grosor seguro para imprenta offset y digital (0.30 pt).
"""

from __future__ import annotations

import logging
import math
from decimal import Decimal
from pathlib import Path
from typing import Union

import pikepdf

from pdf_graphics import painting_components, rewrite_page_graphics
from pdf_utils import atomic_output

logger = logging.getLogger(__name__)

HAIRLINE_THRESHOLD = 0.25  # Grosor en pt por debajo del cual se considera hairline
SAFE_LINE_WIDTH = 0.30     # Grosor seguro mínimo en pt


def _page_visual_mapper(page: pikepdf.Page):
    """Build mappers from PDF user-space points (scaled by UserUnit) to visual page points."""
    unit = float(page.obj.get("/UserUnit", 1.0) or 1.0)
    box = page.get("/CropBox") or page.get("/MediaBox") or [0, 0, 595, 842]
    cx0, cy0, cx1, cy1 = (float(v) * unit for v in box)
    rot = int(page.get("/Rotate", 0) or 0) % 360

    def map_pt(x: float, y: float) -> tuple[float, float]:
        if rot == 0:
            return (x - cx0, cy1 - y)
        if rot == 90:
            return (y - cy0, x - cx0)
        if rot == 180:
            return (cx1 - x, y - cy0)
        return (cy1 - y, cx1 - x)

    def map_bbox(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        vx1, vy1 = map_pt(bbox[0], bbox[1])
        vx2, vy2 = map_pt(bbox[2], bbox[3])
        return (min(vx1, vx2), min(vy1, vy2), max(vx1, vx2), max(vy1, vy2))

    return map_pt, map_bbox


def _stroke_inside_barcode_region(
    op: str,
    state: dict,
    map_pt,
    map_bbox,
    protected_boxes: list[tuple[float, float, float, float]],
) -> bool:
    """Return True when the current stroke or stroked text belongs to a protected barcode/QR region."""
    if not protected_boxes:
        return False
    from pdf_graphics import TEXT_SHOW, concat_matrix

    if op in TEXT_SHOW:
        tmat = concat_matrix(state["ctm"], state["text_linear"])
        vx, vy = map_pt(tmat[4], tmat[5])
        vx0 = vx1 = vx
        vy0 = vy1 = vy
    else:
        raw_bbox = state.get("last_path_bbox")
        if raw_bbox is None:
            return False
        vx0, vy0, vx1, vy1 = map_bbox(raw_bbox)

    sw = vx1 - vx0
    sh = vy1 - vy0
    for bx0, by0, bx1, by1 in protected_boxes:
        if vx1 < bx0 - 1.0 or vx0 > bx1 + 1.0 or vy1 < by0 - 1.0 or vy0 > by1 + 1.0:
            continue
        bw = bx1 - bx0
        bh = by1 - by0
        if (vx0 >= bx0 - 1.0 and vy0 >= by0 - 1.0 and vx1 <= bx1 + 1.0 and vy1 <= by1 + 1.0) or (
            sw <= bw * 1.25 and sh <= bh * 1.25
        ):
            return True
    return False


def fix_hairlines(
    pdf_path: Union[str, Path],
    output_path: Union[str, Path],
    hairline_threshold: float = HAIRLINE_THRESHOLD,
    target_width: float = SAFE_LINE_WIDTH,
    skip_barcodes: bool = True,
) -> dict:
    """
    Recorre todas las páginas del PDF (incluidos Form XObjects y matrices CTM / UserUnit)
    y engrosa trazos vectoriales cuyo grosor efectivo impreso sea inferior a
    hairline_threshold elevándolos a target_width.

    Retorna:
        dict con claves: success, pages_modified, lines_fixed, errors
    """
    pdf_path = Path(pdf_path)
    output_path = Path(output_path)
    if (
        not math.isfinite(float(hairline_threshold))
        or not math.isfinite(float(target_width))
        or hairline_threshold <= 0
        or target_width <= 0
    ):
        return {
            "success": False,
            "pages_modified": 0,
            "lines_fixed": 0,
            "errors": ["Umbrales de grosor no válidos."],
        }

    errors: list[str] = []
    pages_modified = 0
    lines_fixed = 0

    barcode_regions: dict[int, list[tuple[float, float, float, float]]] = {}
    if skip_barcodes:
        try:
            from barcode_engine import detect_protected_barcode_regions
            barcode_regions = detect_protected_barcode_regions(pdf_path)
        except Exception as exc:
            logger.debug("[hairline_fixer] Aviso detectando regiones de código de barras: %s", exc)

    try:
        with atomic_output(output_path) as temporary:
            with pikepdf.open(str(pdf_path)) as pdf:
                for page_num, page in enumerate(pdf.pages):
                    page_fixed = [0]
                    protected_boxes = barcode_regions.get(page_num, [])
                    map_pt, map_bbox = _page_visual_mapper(page)

                    def fix_op(operands, op, state, _resources):
                        _, stroke = painting_components(op, operands, state)
                        if not stroke:
                            return [], []
                        if protected_boxes and _stroke_inside_barcode_region(op, state, map_pt, map_bbox, protected_boxes):
                            return [], []
                        scale = float(state.get("ctm_scale", 1.0) or 0.0)
                        raw_w = float(state.get("line_width", 1.0) or 0.0)
                        if scale <= 0.0 or raw_w < 0.0:
                            return [], []
                        effective_w = raw_w * scale
                        if effective_w < float(hairline_threshold) - 1e-6:
                            needed_raw = max(1e-6, math.ceil((float(target_width) / scale) * 1e6) / 1e6)
                            orig_raw = round(raw_w, 6)
                            page_fixed[0] += 1
                            return (
                                [([Decimal(str(needed_raw))], pikepdf.Operator("w"))],
                                [([Decimal(str(orig_raw))], pikepdf.Operator("w"))],
                            )
                        return [], []

                    try:
                        rewrite_page_graphics(pdf, page, fix_op)
                        if page_fixed[0] > 0:
                            pages_modified += 1
                            lines_fixed += page_fixed[0]
                            logger.info(
                                "[hairline_fixer] Página %d: %d trazos engrosados a %.2f pt efectivos",
                                page_num + 1, page_fixed[0], target_width
                            )
                    except Exception as e:
                        msg = f"Error en página {page_num + 1}: {e}"
                        logger.warning(msg)
                        errors.append(msg)

                pdf.save(temporary)
                logger.info("[hairline_fixer] PDF guardado en: %s", output_path)
    except Exception as e:
        msg = f"No se pudo procesar o guardar el PDF: {e}"
        errors.append(msg)
        return {
            "success": False,
            "pages_modified": pages_modified,
            "lines_fixed": lines_fixed,
            "errors": errors,
        }

    return {
        "success": len(errors) == 0,
        "pages_modified": pages_modified,
        "lines_fixed": lines_fixed,
        "errors": errors,
    }
