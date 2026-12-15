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


def fix_hairlines(
    pdf_path: Union[str, Path],
    output_path: Union[str, Path],
    hairline_threshold: float = HAIRLINE_THRESHOLD,
    target_width: float = SAFE_LINE_WIDTH,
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

    try:
        with atomic_output(output_path) as temporary:
            with pikepdf.open(str(pdf_path)) as pdf:
                for page_num, page in enumerate(pdf.pages):
                    page_fixed = [0]

                    def fix_op(operands, op, state, _resources):
                        _, stroke = painting_components(op, operands, state)
                        if not stroke:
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
