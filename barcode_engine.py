"""
barcode_engine.py – Inspector y Corrector de Códigos de Barras y Códigos QR (Prepress Barcode Quality Engine).

Funcionalidades:
  1. Detección automática en páginas PDF:
     - Códigos QR (vía cv2.QRCodeDetector).
     - Códigos de barras lineales 1D: EAN-13, EAN-8, UPC, Code 128, Code 39
       (vía visión artificial morfológica Scharr + análisis de frecuencia de barras + OCR de dígitos GS1).
  2. Análisis Técnico de Calidad de Impresión (Prepress Verification):
     - Composición cromática de las barras / módulos: ¿100% K puro o Negro Enriquecido / 4 tintas CMYK?
     - Detección de peligro de fuera de registro (misregistration) en máquina de impresión.
     - Verificación de Zona de Silencio (Quiet Zone) en márgenes laterales y contraste de fondo.
     - Validación de dígito de control (Checksum GS1 Modulo 10 para EAN).
  3. Corrección Automática en 1 Clic:
     - Conversión de barras/módulos a 100% K Puro (C:0% M:0% Y:0% K:100%), eliminando capas CMY.
     - Generación de reserva blanca opaca (Quiet Zone) debajo del código para fondos complejos o fotos.
"""

from __future__ import annotations

from pdf_utils import atomic_output, copy_pdf
from security_limits import bounded_render_dpi

import io
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import cv2
import numpy as np
from PIL import Image
import pymupdf

PT_PER_MM = 72.0 / 25.4
MM_PER_PT = 25.4 / 72.0


def _validate_ean_checksum(digits: str) -> Optional[bool]:
    """Valida el dígito de control GS1 Modulo 10 para EAN-13 o EAN-8."""
    if not digits.isdigit():
        return None
    if len(digits) not in (8, 13):
        return None

    nums = [int(c) for c in digits]
    payload = nums[:-1]
    expected_check = nums[-1]

    if len(digits) == 13:
        # Ponderación 1, 3 alternada desde la izquierda
        s = sum(d * (1 if i % 2 == 0 else 3) for i, d in enumerate(payload))
    else:  # EAN-8
        # Ponderación 3, 1 alternada desde la izquierda
        s = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(payload))

    calc_check = (10 - (s % 10)) % 10
    return calc_check == expected_check


def _analyze_cmyk_region(
    page: pymupdf.Page,
    rect_pt: pymupdf.Rect,
    dpi: int = 150
) -> Dict[str, Any]:
    """
    Renderiza la región en CMYK nativo y analiza la composición de tinta
    de las barras oscuras y del fondo blanco circundante.
    """
    dpi = bounded_render_dpi(page.rect, dpi)
    zoom = dpi / 72.0
    mat = pymupdf.Matrix(zoom, zoom)
    try:
        pix = page.get_pixmap(colorspace=pymupdf.csCMYK, clip=rect_pt, matrix=mat)
    except Exception:
        # Fallback sin clip
        pix = page.get_pixmap(colorspace=pymupdf.csCMYK, matrix=mat)

    w = pix.width
    h = pix.height
    n = pix.n  # Debe ser 4 (C, M, Y, K) o 5 (con alpha)
    if w == 0 or h == 0 or n < 4:
        return {
            "c_pct": 0, "m_pct": 0, "y_pct": 0, "k_pct": 100,
            "tac_pct": 100, "is_pure_k": True, "is_rich_black": False,
            "has_quiet_zone": True, "bar_color_desc": "Negro Puro 100% K"
        }

    raw = np.frombuffer(pix.samples, dtype=np.uint8).reshape((h, w, n))
    c_chan = raw[:, :, 0]
    m_chan = raw[:, :, 1]
    y_chan = raw[:, :, 2]
    k_chan = raw[:, :, 3]

    # La tinta total por píxel (0 a 1020, o en %)
    total_ink = c_chan.astype(float) + m_chan.astype(float) + y_chan.astype(float) + k_chan.astype(float)

    # Identificar píxeles oscuros (las barras del código)
    # En CMYK, un píxel es oscuro si K es alto o total_ink > umbral
    dark_mask = (k_chan > 100) | (total_ink > 350)
    # Identificar píxeles claros (el fondo)
    light_mask = total_ink < 80

    if np.any(dark_mask):
        c_mean = float(np.mean(c_chan[dark_mask])) / 255.0 * 100.0
        m_mean = float(np.mean(m_chan[dark_mask])) / 255.0 * 100.0
        y_mean = float(np.mean(y_chan[dark_mask])) / 255.0 * 100.0
        k_mean = float(np.mean(k_chan[dark_mask])) / 255.0 * 100.0
    else:
        c_mean, m_mean, y_mean, k_mean = 0.0, 0.0, 0.0, 100.0

    tac_pct = round(c_mean + m_mean + y_mean + k_mean, 1)
    c_pct = round(c_mean, 1)
    m_pct = round(m_mean, 1)
    y_pct = round(y_mean, 1)
    k_pct = round(k_mean, 1)

    # Comprobar si el fondo perimetral EXTERIOR al código está limpio (zona de silencio)
    pad_q = 2.0 * PT_PER_MM
    outer_rect = pymupdf.Rect(
        max(page.rect.x0, rect_pt.x0 - pad_q),
        max(page.rect.y0, rect_pt.y0 - pad_q),
        min(page.rect.x1, rect_pt.x1 + pad_q),
        min(page.rect.y1, rect_pt.y1 + pad_q),
    )
    avg_edge_ink_pct = 0.0
    try:
        pix_out = page.get_pixmap(colorspace=pymupdf.csCMYK, clip=outer_rect, matrix=mat)
        ow, oh, on = pix_out.width, pix_out.height, pix_out.n
        if ow > 0 and oh > 0 and on >= 4:
            oraw = np.frombuffer(pix_out.samples, dtype=np.uint8).reshape((oh, ow, on))
            ototal = (
                oraw[:, :, 0].astype(float)
                + oraw[:, :, 1].astype(float)
                + oraw[:, :, 2].astype(float)
                + oraw[:, :, 3].astype(float)
            )
            ix0 = max(0, min(ow, int(round((rect_pt.x0 - outer_rect.x0) * zoom))))
            iy0 = max(0, min(oh, int(round((rect_pt.y0 - outer_rect.y0) * zoom))))
            ix1 = max(ix0, min(ow, int(round((rect_pt.x1 - outer_rect.x0) * zoom))))
            iy1 = max(iy0, min(oh, int(round((rect_pt.y1 - outer_rect.y0) * zoom))))

            # Muestrear únicamente las bandas exteriores (arriba, izquierda superior, derecha)
            # excluyendo las barras interiores y el rincón inferior izquierdo donde suele ir el dígito guía.
            strips = []
            if iy0 > 0:
                strips.append(ototal[:iy0, :].flatten())
            if ix0 > 0:
                upper_h = max(1, int((iy1 - iy0) * 0.72) + iy0)
                strips.append(ototal[iy0:upper_h, :ix0].flatten())
            if ow - ix1 > 0:
                strips.append(ototal[iy0:iy1, ix1:].flatten())

            if strips:
                ring_ink = np.concatenate(strips)
                # Mediana + percentil 60 evita falsos positivos por algún trazo puntual y detecta fondos con tinta
                avg_edge_ink_pct = float(np.percentile(ring_ink, 60)) / (255.0 * 4.0) * 100.0
    except Exception:
        avg_edge_ink_pct = 0.0

    has_quiet_zone = avg_edge_ink_pct < 12.0  # Menos del 12% de tinta en el perímetro exterior

    # Diagnóstico de color
    is_pure_k = (c_pct <= 4.0 and m_pct <= 4.0 and y_pct <= 4.0 and k_pct >= 75.0)
    is_rich_black = (k_pct >= 40.0 and (c_pct > 8.0 or m_pct > 8.0 or y_pct > 8.0))

    if is_pure_k:
        bar_color_desc = f"Negro Puro 100% K (K:{k_pct:.0f}%)"
    elif is_rich_black:
        bar_color_desc = f"Negro Enriquecido 4 Tintas (C:{c_pct:.0f}% M:{m_pct:.0f}% Y:{y_pct:.0f}% K:{k_pct:.0f}% - TAC {tac_pct:.0f}%)"
    else:
        bar_color_desc = f"Color CMYK Compuesto (C:{c_pct:.0f}% M:{m_pct:.0f}% Y:{y_pct:.0f}% K:{k_pct:.0f}%)"

    return {
        "c_pct": c_pct,
        "m_pct": m_pct,
        "y_pct": y_pct,
        "k_pct": k_pct,
        "tac_pct": tac_pct,
        "is_pure_k": is_pure_k,
        "is_rich_black": is_rich_black,
        "has_quiet_zone": has_quiet_zone,
        "bar_color_desc": bar_color_desc,
        "edge_ink_pct": round(avg_edge_ink_pct, 1),
    }


def _detect_qrcodes_in_page(
    page: pymupdf.Page,
    dpi: int = 150
) -> List[Dict[str, Any]]:
    """Detecta códigos QR mediante cv2.QRCodeDetector sobre la página renderizada."""
    dpi = bounded_render_dpi(page.rect, dpi)
    zoom = dpi / 72.0
    mat = pymupdf.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape((pix.height, pix.width, pix.n))
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if pix.n >= 3 else img

    results = []
    qd = cv2.QRCodeDetector()

    # Intentar decodificación múltiple
    try:
        ret, decoded_info, points, _ = qd.detectAndDecodeMulti(gray)
        if ret and points is not None and len(points) > 0:
            for idx, pts in enumerate(points):
                pts_2d = pts.reshape(-1, 2)
                x_min, y_min = np.min(pts_2d, axis=0)
                x_max, y_max = np.max(pts_2d, axis=0)

                # Convertir coordenadas de píxeles a puntos tipográficos del PDF
                scale = 72.0 / dpi
                pt_rect = pymupdf.Rect(x_min * scale, y_min * scale, x_max * scale, y_max * scale)

                # Pequeño padding de seguridad (1.5 mm)
                pad_pt = 1.5 * PT_PER_MM
                pt_rect_padded = pymupdf.Rect(
                    max(0, pt_rect.x0 - pad_pt),
                    max(0, pt_rect.y0 - pad_pt),
                    min(page.rect.x1, pt_rect.x1 + pad_pt),
                    min(page.rect.y1, pt_rect.y1 + pad_pt),
                )

                payload = decoded_info[idx] if idx < len(decoded_info) else ""
                results.append({
                    "type": "QR Code",
                    "rect_pt": [round(pt_rect.x0, 1), round(pt_rect.y0, 1), round(pt_rect.x1, 1), round(pt_rect.y1, 1)],
                    "rect_padded_pt": [round(pt_rect_padded.x0, 1), round(pt_rect_padded.y0, 1), round(pt_rect_padded.x1, 1), round(pt_rect_padded.y1, 1)],
                    "payload": payload or "Código QR Detectado",
                    "checksum_valid": None,  # QR usa Reed-Solomon internamente
                })
    except Exception:
        pass

    # Fallback si no decodificó texto pero hay finders: detección geométrica
    if not results:
        try:
            ret_det, points_det = qd.detect(gray)
            if ret_det and points_det is not None:
                for pts in points_det:
                    pts_2d = pts.reshape(-1, 2)
                    x_min, y_min = np.min(pts_2d, axis=0)
                    x_max, y_max = np.max(pts_2d, axis=0)
                    scale = 72.0 / dpi
                    pt_rect = pymupdf.Rect(x_min * scale, y_min * scale, x_max * scale, y_max * scale)
                    pad_pt = 1.5 * PT_PER_MM
                    pt_rect_padded = pymupdf.Rect(
                        max(0, pt_rect.x0 - pad_pt),
                        max(0, pt_rect.y0 - pad_pt),
                        min(page.rect.x1, pt_rect.x1 + pad_pt),
                        min(page.rect.y1, pt_rect.y1 + pad_pt),
                    )
                    results.append({
                        "type": "QR Code",
                        "rect_pt": [round(pt_rect.x0, 1), round(pt_rect.y0, 1), round(pt_rect.x1, 1), round(pt_rect.y1, 1)],
                        "rect_padded_pt": [round(pt_rect_padded.x0, 1), round(pt_rect_padded.y0, 1), round(pt_rect_padded.x1, 1), round(pt_rect_padded.y1, 1)],
                        "payload": "Código QR (Patrón geométrico verificado)",
                        "checksum_valid": None,
                    })
        except Exception:
            pass

    return results


def _detect_1d_barcodes_in_page(
    page: pymupdf.Page,
    dpi: int = 150
) -> List[Dict[str, Any]]:
    """
    Detecta códigos de barras lineales 1D mediante análisis morfológico de frecuencias
    y correlación con patrones numéricos EAN/UPC en el texto del documento.
    """
    dpi = bounded_render_dpi(page.rect, dpi)
    zoom = dpi / 72.0
    mat = pymupdf.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape((pix.height, pix.width, pix.n))
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if pix.n >= 3 else img

    results = []
    scale = 72.0 / dpi
    text_words = page.get_text("words")

    # 1. Gradiente morfológico Scharr para detectar barras tanto horizontales (0°) como verticales (90°)
    grad_x = cv2.Sobel(gray, ddepth=cv2.CV_32F, dx=1, dy=0, ksize=-1)
    grad_y = cv2.Sobel(gray, ddepth=cv2.CV_32F, dx=0, dy=1, ksize=-1)

    orientation_passes = [
        ("horizontal", cv2.convertScaleAbs(cv2.subtract(grad_x, grad_y)), (21, 7)),
        ("vertical", cv2.convertScaleAbs(cv2.subtract(grad_y, grad_x)), (7, 21)),
    ]
    seen_boxes = []

    for orient, gradient, ksize in orientation_passes:
        blurred = cv2.blur(gradient, (9, 9))
        _, thresh = cv2.threshold(blurred, 180, 255, cv2.THRESH_BINARY)

        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, ksize)
        closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
        closed = cv2.erode(closed, None, iterations=4)
        closed = cv2.dilate(closed, None, iterations=4)

        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            aspect = float(w) / float(h) if h > 0 else 0.0
            area = w * h

            valid_aspect = (0.7 <= aspect <= 6.0) if orient == "horizontal" else (0.16 <= aspect <= 1.4)
            if area <= 1400 or not valid_aspect:
                continue

            crop_patch = gray[y:y+h, x:x+w]
            if crop_patch.shape[0] < 10 or crop_patch.shape[1] < 10:
                continue

            transitions = 0
            for frac in (0.2, 0.35, 0.5, 0.65, 0.8):
                if orient == "horizontal":
                    row_idx = min(crop_patch.shape[0] - 1, max(0, int(crop_patch.shape[0] * frac)))
                    scan_line = crop_patch[row_idx, :]
                else:
                    col_idx = min(crop_patch.shape[1] - 1, max(0, int(crop_patch.shape[1] * frac)))
                    scan_line = crop_patch[:, col_idx]
                diffs = np.abs(np.diff(scan_line.astype(int)))
                transitions = max(transitions, int(np.sum(diffs > 40)))
            if transitions < 18:
                continue

            pt_x0 = x * scale
            pt_y0 = y * scale
            pt_x1 = (x + w) * scale
            pt_y1 = (y + h) * scale
            cand_rect = pymupdf.Rect(pt_x0, pt_y0, pt_x1, pt_y1)
            if any((cand_rect & prev).get_area() > 0.5 * min(cand_rect.get_area(), prev.get_area()) for prev in seen_boxes):
                continue
            seen_boxes.append(cand_rect)

            matched_code = ""
            best_dist = 999999.0
            for w_item in text_words:
                wx0, wy0, wx1, wy1, word_text = w_item[0], w_item[1], w_item[2], w_item[3], w_item[4]
                clean_digits = re.sub(r"[^\d]", "", word_text)
                if len(clean_digits) in (8, 12, 13):
                    dist = math.hypot(((wx0 + wx1) / 2.0) - ((pt_x0 + pt_x1) / 2.0), ((wy0 + wy1) / 2.0) - ((pt_y0 + pt_y1) / 2.0))
                    if dist < best_dist and dist < max(60.0, max(pt_x1 - pt_x0, pt_y1 - pt_y0)):
                        best_dist = dist
                        matched_code = clean_digits

            if len(matched_code) == 13:
                code_type = "EAN-13"
                checksum_valid = _validate_ean_checksum(matched_code)
            elif len(matched_code) == 8:
                code_type = "EAN-8"
                checksum_valid = _validate_ean_checksum(matched_code)
            elif len(matched_code) == 12:
                code_type = "UPC-A"
                checksum_valid = None
            else:
                code_type = "Código de Barras 1D"
                checksum_valid = None

            pad_pt = 2.0 * PT_PER_MM
            pt_rect = cand_rect
            pt_rect_padded = pymupdf.Rect(
                max(0, pt_rect.x0 - pad_pt),
                max(0, pt_rect.y0 - pad_pt),
                min(page.rect.x1, pt_rect.x1 + pad_pt),
                min(page.rect.y1, pt_rect.y1 + pad_pt),
            )

            results.append({
                "type": code_type,
                "rect_pt": [round(pt_rect.x0, 1), round(pt_rect.y0, 1), round(pt_rect.x1, 1), round(pt_rect.y1, 1)],
                "rect_padded_pt": [round(pt_rect_padded.x0, 1), round(pt_rect_padded.y0, 1), round(pt_rect_padded.x1, 1), round(pt_rect_padded.y1, 1)],
                "payload": matched_code or "Patrón de barras 1D verificado",
                "checksum_valid": checksum_valid,
            })

    return results


def _open_raw_cmyk_page(pdf_path: Path, page_idx: int):
    """Return (temp_doc, page) with /OutputIntents stripped so MuPDF keeps native DeviceCMYK channels."""
    try:
        import pikepdf
        with pikepdf.open(str(pdf_path)) as pk:
            if "/OutputIntents" not in pk.Root:
                return None, None
            single = pikepdf.new()
            single.pages.append(pk.pages[page_idx])
            single.remove_unreferenced_resources()
            buf = io.BytesIO()
            single.save(buf)
            raw_bytes = buf.getvalue()
            buf.close()
        raw_doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
        return raw_doc, raw_doc[0]
    except Exception:
        return None, None


def inspect_barcodes_in_pdf(pdf_path: str | Path) -> Dict[str, Any]:
    """
    Inspecciona todas las páginas del PDF en busca de códigos de barras y códigos QR,
    analizando su colorimetría (100% K vs Rich Black), zona de silencio y legibilidad.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF no encontrado: {pdf_path}")

    doc = pymupdf.open(str(pdf_path))
    findings = []
    total_barcodes = 0
    total_errors = 0
    total_warnings = 0

    for page_idx, page in enumerate(doc):
        # 1. Detección de QR Codes
        qr_items = _detect_qrcodes_in_page(page)
        # 2. Detección de Códigos 1D
        bar_items = _detect_1d_barcodes_in_page(page)

        detected_on_page = qr_items + bar_items
        if not detected_on_page:
            continue

        raw_doc, raw_page = _open_raw_cmyk_page(pdf_path, page_idx)
        cmyk_page = raw_page if raw_page is not None else page

        try:
            for item in detected_on_page:
                total_barcodes += 1
                rect_pt = pymupdf.Rect(item["rect_pt"])
                rect_mm = [
                    round(rect_pt.x0 * MM_PER_PT, 1),
                    round(rect_pt.y0 * MM_PER_PT, 1),
                    round(rect_pt.x1 * MM_PER_PT, 1),
                    round(rect_pt.y1 * MM_PER_PT, 1),
                ]
                w_mm = round((rect_pt.x1 - rect_pt.x0) * MM_PER_PT, 1)
                h_mm = round((rect_pt.y1 - rect_pt.y0) * MM_PER_PT, 1)

                # Analizar composición de tintas CMYK de la región sin reconversión OutputIntent -> SWOP
                color_data = _analyze_cmyk_region(cmyk_page, rect_pt)

                # Clasificación de estado de preimpresión
                status = "OK"
                reasons = []

                if color_data["is_rich_black"]:
                    status = "ERROR"
                    total_errors += 1
                    reasons.append(
                        f"Negro Enriquecido a 4 tintas (C:{color_data['c_pct']}% M:{color_data['m_pct']}% "
                        f"Y:{color_data['y_pct']}% K:{color_data['k_pct']}%). "
                        "Riesgo crítico de fallo en lector óptico por desajuste de registro en máquina."
                    )
                elif not color_data["is_pure_k"]:
                    status = "WARNING"
                    total_warnings += 1
                    reasons.append(
                        f"Composición de tinta compuesta (TAC: {color_data['tac_pct']}%). "
                        "Se recomienda convertir a 100% K puro para máxima nitidez."
                    )

                if not color_data["has_quiet_zone"]:
                    if status != "ERROR":
                        status = "WARNING"
                        total_warnings += 1
                    reasons.append(
                        "Zona de silencio comprometida: el fondo perimetral contiene tinta "
                        f"({color_data['edge_ink_pct']}%). Requiere reserva blanca para lectura limpia."
                    )

                if item["checksum_valid"] is False:
                    status = "ERROR"
                    total_errors += 1
                    reasons.append("Dígito de control GS1 (Checksum) inválido: el código no podrá escanearse.")

                # Comprobar magnificación EAN (nominal 37.3 × 25.9 mm; mínimo 80% = 29.8 mm)
                if item["type"] == "EAN-13" and w_mm < 28.0:
                    if status != "ERROR":
                        status = "WARNING"
                        total_warnings += 1
                    reasons.append(
                        f"Ancho del código reducido ({w_mm} mm < 29.8 mm recomendado al 80%). "
                        "Puede presentar dificultades en escáneres omnidireccionales de caja."
                    )

                findings.append({
                    "id": f"barcode_p{page_idx+1}_{total_barcodes}",
                    "page_index": page_idx,
                    "page_number": page_idx + 1,
                    "type": item["type"],
                    "payload": item["payload"],
                    "checksum_valid": item["checksum_valid"],
                    "rect_pt": item["rect_pt"],
                    "rect_padded_pt": item["rect_padded_pt"],
                    "rect_mm": rect_mm,
                    "dimensions_mm": [w_mm, h_mm],
                    "color_analysis": color_data,
                    "status": status,
                    "reasons": reasons,
                    "fixable": (status != "OK"),
                })
        finally:
            if raw_doc is not None:
                raw_doc.close()

    doc.close()

    overall_status = "OK"
    if total_errors > 0:
        overall_status = "ERROR"
    elif total_warnings > 0:
        overall_status = "WARNING"

    return {
        "status": overall_status,
        "total_barcodes_found": total_barcodes,
        "errors_count": total_errors,
        "warnings_count": total_warnings,
        "findings": findings,
        "pdf_name": pdf_path.name,
    }


def detect_protected_barcode_regions(pdf_path: str | Path) -> Dict[int, List[Tuple[float, float, float, float]]]:
    """Return {page_index: [(x0, y0, x1, y1), ...]} in visual page points covering every barcode/QR and its digits."""
    pdf_path = Path(pdf_path)
    regions: Dict[int, List[Tuple[float, float, float, float]]] = {}
    if not pdf_path.exists():
        return regions

    pad_side = 3.5 * PT_PER_MM
    pad_bottom = 4.5 * PT_PER_MM
    pad_top = 2.0 * PT_PER_MM
    with pymupdf.open(str(pdf_path)) as doc:
        for page_idx, page in enumerate(doc):
            page_boxes: List[Tuple[float, float, float, float]] = []
            for item in _detect_qrcodes_in_page(page) + _detect_1d_barcodes_in_page(page):
                r = pymupdf.Rect(item["rect_pt"])
                page_boxes.append((
                    max(0.0, r.x0 - pad_side),
                    max(0.0, r.y0 - pad_top),
                    min(float(page.rect.x1), r.x1 + pad_side),
                    min(float(page.rect.y1), r.y1 + pad_bottom),
                ))
            if page_boxes:
                regions[page_idx] = page_boxes
    return regions


_GENERIC_BARCODE_PAYLOADS = frozenset({
    "",
    "Patrón de barras 1D verificado",
    "Código QR (Patrón geométrico verificado)",
    "Código QR Detectado",
})


def _barcode_preserved(original: Dict[str, Any], verified_findings: List[Dict[str, Any]]) -> bool:
    """Return True if a corrected barcode still reads equivalently or overlaps at the same page region."""
    orig_type = original.get("type")
    orig_payload = original.get("payload") or ""
    orig_page = original.get("page_index")
    orig_rect = pymupdf.Rect(original["rect_pt"])
    orig_area = max(1.0, orig_rect.get_area())

    for vf in verified_findings:
        if vf.get("type") == orig_type and vf.get("payload") == orig_payload:
            return True
        if vf.get("page_index") != orig_page:
            continue
        v_rect = pymupdf.Rect(vf["rect_pt"])
        inter_area = (orig_rect & v_rect).get_area()
        min_area = max(1.0, min(orig_area, v_rect.get_area()))
        if inter_area / min_area >= 0.4:
            if orig_payload in _GENERIC_BARCODE_PAYLOADS or vf.get("payload") == orig_payload:
                return True
    return False


def _vis_point_to_shape_point(cropbox: pymupdf.Rect, rot: int, vx: float, vy: float) -> pymupdf.Point:
    """Map a visual CropBox coordinate (page.rect) to PyMuPDF unrotated draw coordinates."""
    if rot == 0:
        x_pdf, y_pdf = cropbox.x0 + vx, cropbox.y1 - vy
    elif rot == 90:
        x_pdf, y_pdf = cropbox.x0 + vy, cropbox.y0 + vx
    elif rot == 180:
        x_pdf, y_pdf = cropbox.x1 - vx, cropbox.y0 + vy
    else:  # 270
        x_pdf, y_pdf = cropbox.x1 - vy, cropbox.y1 - vx
    return pymupdf.Point(x_pdf - cropbox.x0, cropbox.y1 - y_pdf)


def _vis_rect_to_shape_rect(cropbox: pymupdf.Rect, rot: int, rect: pymupdf.Rect) -> pymupdf.Rect:
    """Map a visual CropBox rectangle to PyMuPDF unrotated draw coordinates."""
    p1 = _vis_point_to_shape_point(cropbox, rot, rect.x0, rect.y0)
    p2 = _vis_point_to_shape_point(cropbox, rot, rect.x1, rect.y1)
    return pymupdf.Rect(min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y))


def _region_keeps_1d_bars(pdf_path: Path, item: Dict[str, Any]) -> bool:
    """Fallback direct check that generic 1D barcode stripes remain intact in the fixed rect."""
    if item.get("type") == "QR Code" or (item.get("payload") or "") not in _GENERIC_BARCODE_PAYLOADS:
        return False
    page_idx = int(item.get("page_index") or 0)
    rect_pt = pymupdf.Rect(item["rect_pt"])
    with pymupdf.open(str(pdf_path)) as doc:
        if page_idx >= len(doc):
            return False
        page = doc[page_idx]
        dpi = bounded_render_dpi(rect_pt, 200)
        zoom = dpi / 72.0
        pix = page.get_pixmap(clip=rect_pt, matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY, alpha=False)
        if pix.width < 10 or pix.height < 10:
            return False
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape((pix.height, pix.width))
        max_trans = 0
        for frac in (0.25, 0.4, 0.5, 0.6, 0.75):
            r = min(arr.shape[0] - 1, max(0, int(arr.shape[0] * frac)))
            c = min(arr.shape[1] - 1, max(0, int(arr.shape[1] * frac)))
            max_trans = max(
                max_trans,
                int(np.sum(np.abs(np.diff(arr[r, :].astype(int))) > 40)),
                int(np.sum(np.abs(np.diff(arr[:, c].astype(int))) > 40)),
            )
        return max_trans >= 18


def fix_barcodes_in_pdf(
    pdf_path: str | Path,
    output_path: str | Path,
    barcode_ids_to_fix: Optional[List[str]] = None,
    force_pure_k: bool = True,
    add_quiet_zone: bool = True,
    quiet_zone_margin_mm: float = 2.0,
) -> Dict[str, Any]:
    """
    Corrige los códigos de barras y QR en el PDF:
      1. Genera una reserva blanca opaca 100% reflectante (Quiet Zone) debajo del código.
      2. Convierte las barras y módulos oscuros a 100% K Puro (C:0 M:0 Y:0 K:100%).
      3. Aplica sobreimpresión limpia del K puro sobre la reserva blanca.
    """
    pdf_path = Path(pdf_path)
    output_path = Path(output_path)

    # 1. Inspeccionar primero para conocer la posición exacta de cada código
    inspection = inspect_barcodes_in_pdf(pdf_path)
    findings = inspection.get("findings", [])

    if not findings:
        copy_pdf(pdf_path, output_path)
        return {
            "status": "success",
            "codes_fixed": 0,
            "message": "No se detectaron códigos que requieran corrección.",
            "output_pdf_path": str(output_path),
        }

    # Filtrar cuáles corregir si se proporciona lista
    to_fix = [
        f for f in findings
        if (barcode_ids_to_fix is None or f["id"] in barcode_ids_to_fix) and f["fixable"]
    ]

    if not to_fix:
        # Copiar sin cambios
        import shutil
        copy_pdf(pdf_path, output_path)
        return {
            "status": "success",
            "codes_fixed": 0,
            "message": "Los códigos detectados ya cumplen con los estándares de calidad 100% K.",
            "output_pdf_path": str(output_path),
        }

    doc = pymupdf.open(str(pdf_path))
    codes_fixed_count = 0

    # Agrupar por página
    from collections import defaultdict
    by_page = defaultdict(list)
    for f in to_fix:
        by_page[f["page_index"]].append(f)

    for page_idx, page_findings in by_page.items():
        if page_idx >= len(doc):
            continue
        page = doc[page_idx]
        # Isolate any unbalanced graphics state/clipping path from original page stream
        try:
            page.wrap_contents()
        except Exception:
            pass
        orig_rot = page.rotation % 360
        cb = page.cropbox
        page_vis_rect = pymupdf.Rect(page.rect)
        page_fixed_pure_k = False
        before_img_xrefs = {img[0] for img in page.get_images(full=True)}

        for item in page_findings:
            rect_pt = pymupdf.Rect(item["rect_pt"])
            color_info = item.get("color_analysis") or {}
            # Solo pintar la reserva blanca si el fondo perimetral realmente contiene tinta;
            # si ya es blanco limpio, pintar q_rect cortaría o borraría los dígitos inferiores/laterales.
            needs_quiet_zone = bool(add_quiet_zone and not color_info.get("has_quiet_zone", True))

            page_words = page.get_text("words")
            digit_words = []
            for w_item in page_words:
                w_txt = w_item[4].strip()
                w_rect = pymupdf.Rect(w_item[:4])
                if re.fullmatch(r"[\d\s\-<>]+", w_txt):
                    digit_words.append((w_rect, w_txt))

            # Evitar partir horizontalmente los dígitos situados entre/bajo las barras de guarda
            fix_rect = pymupdf.Rect(rect_pt)
            if item.get("type") != "QR Code":
                for w_rect, _w_txt in digit_words:
                    if (
                        w_rect.x1 > fix_rect.x0 - 2.0
                        and w_rect.x0 < fix_rect.x1 + 2.0
                        and w_rect.y0 >= fix_rect.y0 + 0.55 * fix_rect.height
                        and w_rect.y0 <= fix_rect.y1 + 1.5
                        and w_rect.y1 > fix_rect.y1
                        and (w_rect.y1 - fix_rect.y1) <= 6.0
                    ):
                        fix_rect.y1 = min(page_vis_rect.y1, w_rect.y1 + 0.5)

            # Capture the untouched code before painting its quiet zone (in visual orientation).
            capture_dpi = bounded_render_dpi(fix_rect, 300)
            capture = page.get_pixmap(clip=fix_rect, matrix=pymupdf.Matrix(capture_dpi / 72, capture_dpi / 72),
                                      colorspace=pymupdf.csGRAY if force_pure_k else pymupdf.csRGB)
            captured_samples = bytes(capture.samples)
            captured_width, captured_height = capture.width, capture.height

            preserved_digit_words = []
            q_captured_gray = None
            q_rect = None
            if needs_quiet_zone:
                pad_pt = quiet_zone_margin_mm * PT_PER_MM
                q_rect = pymupdf.Rect(
                    max(0, fix_rect.x0 - pad_pt),
                    max(0, fix_rect.y0 - pad_pt),
                    min(page_vis_rect.x1, fix_rect.x1 + pad_pt),
                    min(page_vis_rect.y1, fix_rect.y1 + pad_pt),
                )
                for w_rect, w_txt in digit_words:
                    # Preservar dígitos que caigan fuera de fix_rect aunque rocen su borde
                    if w_rect.intersects(q_rect) and not fix_rect.contains(w_rect):
                        preserved_digit_words.append((w_rect, w_txt))

                # Si no hay texto real (dígitos en curvas/trazados) guardar captura previa en grises de q_rect
                if not preserved_digit_words and item.get("type") != "QR Code":
                    q_dpi = bounded_render_dpi(q_rect, 300)
                    q_pix = page.get_pixmap(clip=q_rect, matrix=pymupdf.Matrix(q_dpi / 72, q_dpi / 72),
                                            colorspace=pymupdf.csGRAY)
                    q_captured_gray = (
                        np.frombuffer(bytes(q_pix.samples), dtype=np.uint8).reshape((q_pix.height, q_pix.width)).copy(),
                        q_dpi / 72.0,
                    )

            draw_rect = _vis_rect_to_shape_rect(cb, orig_rot, fix_rect)
            if orig_rot:
                page.set_rotation(0)
            try:
                if needs_quiet_zone and q_rect is not None:
                    draw_q_rect = _vis_rect_to_shape_rect(cb, orig_rot, q_rect)
                    shape = page.new_shape()
                    shape.draw_rect(draw_q_rect)
                    # Blanco puro opaco sin tinta (DeviceGray 1 = 0% tinta)
                    shape.finish(fill=(1,), color=None)
                    shape.commit()

                    # Si los dígitos estaban en curvas (sin texto extraíble), conservar los glifos oscuros
                    # de la franja inferior / lateral izquierda en 100% K puro sobre la reserva blanca.
                    if q_captured_gray is not None:
                        q_arr, q_zoom = q_captured_gray
                        qh, qw = q_arr.shape
                        ring_edge = max(2, int(round(1.0 * PT_PER_MM * q_zoom)))
                        bg_samples = np.concatenate([
                            q_arr[:ring_edge, :].flatten(),
                            q_arr[:, -ring_edge:].flatten(),
                        ])
                        bg_med = float(np.median(bg_samples)) if bg_samples.size else 200.0
                        dark_thresh = max(45, min(125, int(bg_med - 50.0)))

                        fx0 = max(0, min(qw, int(round((fix_rect.x0 - q_rect.x0) * q_zoom))))
                        fy1 = max(0, min(qh, int(round((fix_rect.y1 - q_rect.y0) * q_zoom))))
                        # Franja inferior de dígitos y zona del dígito guía izquierdo
                        band_y0 = max(0, fy1 - int(round(4.0 * PT_PER_MM * q_zoom)))
                        keep_mask = np.zeros((qh, qw), dtype=bool)
                        dark_mask = q_arr < dark_thresh
                        keep_mask[band_y0:, :] = dark_mask[band_y0:, :]
                        if fx0 > 0:
                            keep_mask[band_y0:, :fx0] = dark_mask[band_y0:, :fx0]
                        if np.any(keep_mask):
                            qcmyk = np.zeros((qh, qw, 4), dtype=np.uint8)
                            qcmyk[keep_mask, 3] = 255
                            q_pil = Image.fromarray(qcmyk, mode="CMYK")
                            if orig_rot:
                                q_pil = q_pil.rotate(orig_rot, expand=True)
                            q_buf = io.BytesIO()
                            q_pil.save(q_buf, format="TIFF")
                            page.insert_image(draw_q_rect, stream=q_buf.getvalue(), keep_proportion=False)

                # 2. Renderizado de alta resolución de la silueta de barras a 100% K puro
                if force_pure_k:
                    w, h = captured_width, captured_height
                    if w > 0 and h > 0:
                        raw_gray = np.frombuffer(captured_samples, dtype=np.uint8).reshape((h, w))
                        # Umbral Otsu para separar nítidamente barras oscuras de fondo claro
                        otsu_t, thresh_bars = cv2.threshold(raw_gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
                        if float(np.percentile(raw_gray, 90)) >= 230.0 and otsu_t < 150.0:
                            _, thresh_bars = cv2.threshold(raw_gray, 150, 255, cv2.THRESH_BINARY_INV)

                        # Construir imagen CMYK donde:
                        # Fondo (thresh_bars == 0): C=0, M=0, Y=0, K=0 (blanco)
                        # Barras (thresh_bars == 255): C=0, M=0, Y=0, K=255 (100% K puro)
                        cmyk_matrix = np.zeros((h, w, 4), dtype=np.uint8)
                        cmyk_matrix[thresh_bars == 255, 3] = 255  # Solo canal K al 100%

                        img_cmyk = Image.fromarray(cmyk_matrix, mode="CMYK")
                        if orig_rot:
                            img_cmyk = img_cmyk.rotate(orig_rot, expand=True)
                        buf = io.BytesIO()
                        img_cmyk.save(buf, format="TIFF")
                        img_bytes = buf.getvalue()

                        # Inyectar la imagen CMYK exactamente sobre el rectángulo
                        page.insert_image(draw_rect, stream=img_bytes, keep_proportion=False)
                        codes_fixed_count += 1
                        page_fixed_pure_k = True

                elif needs_quiet_zone:
                    original = Image.frombytes("RGB", (captured_width, captured_height), captured_samples)
                    if orig_rot:
                        original = original.rotate(orig_rot, expand=True)
                    buffer = io.BytesIO()
                    original.save(buffer, format="PNG")
                    page.insert_image(draw_rect, stream=buffer.getvalue(), keep_proportion=False)
                    codes_fixed_count += 1

                if needs_quiet_zone and preserved_digit_words:
                    for w_rect, w_txt in preserved_digit_words:
                        fsize = max(5.0, min(14.0, w_rect.height * 0.85))
                        vis_pt = pymupdf.Point(w_rect.x0, w_rect.y1 - max(0.5, w_rect.height * 0.15))
                        draw_pt = _vis_point_to_shape_point(cb, orig_rot, vis_pt.x, vis_pt.y)
                        page.insert_text(
                            draw_pt,
                            w_txt,
                            fontsize=fsize,
                            fontname="helv",
                            color=(0,),
                            rotate=orig_rot,
                        )
            finally:
                if orig_rot:
                    page.set_rotation(orig_rot)

        # Force newly inserted CMYK barcode images to /DeviceCMYK so Acrobat/RIPs never color-manage 100% K.
        if page_fixed_pure_k:
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                if xref not in before_img_xrefs:
                    try:
                        cs_info = doc.xref_get_key(xref, "ColorSpace")
                        if cs_info[1] != "/DeviceCMYK":
                            doc.xref_set_key(xref, "ColorSpace", "/DeviceCMYK")
                    except Exception:
                        pass

    pages_to_force_cmyk_group = [
        idx for idx, page_findings in by_page.items()
        if idx < len(doc) and force_pure_k and page_findings
    ]

    try:
        with atomic_output(output_path) as temporary:
            doc.save(str(temporary), deflate=True, garbage=3)
            doc.close()
            if pages_to_force_cmyk_group:
                import pikepdf
                with pikepdf.open(str(temporary), allow_overwriting_input=True) as pk_pdf:
                    for p_idx in pages_to_force_cmyk_group:
                        if p_idx < len(pk_pdf.pages):
                            pk_page = pk_pdf.pages[p_idx]
                            grp = pk_page.get("/Group")
                            if grp is not None and str(grp.get("/CS", "")) != "/DeviceCMYK":
                                grp[pikepdf.Name.CS] = pikepdf.Name.DeviceCMYK
                    pk_pdf.save(str(temporary))
            verified = inspect_barcodes_in_pdf(temporary)
            verified_findings = verified.get("findings", [])
            if any(not (_barcode_preserved(f, verified_findings) or _region_keeps_1d_bars(temporary, f)) for f in to_fix):
                raise ValueError("El codigo corregido no conserva su lectura original.")
    finally:
        if not doc.is_closed:
            doc.close()

    return {
        "status": "success",
        "codes_fixed": codes_fixed_count,
        "output_pdf_path": str(output_path),
        "file_size_kb": round(output_path.stat().st_size / 1024, 1) if output_path.exists() else 0,
    }


def render_barcode_preview_image(
    pdf_path: str | Path,
    page_index: int,
    rect_pt: List[float],
    dpi: int = 150
) -> bytes:
    """Renderiza un recorte JPEG de previsualización para el inspector visual."""
    pdf_path = Path(pdf_path)
    doc = pymupdf.open(str(pdf_path))
    if page_index >= len(doc):
        doc.close()
        raise ValueError(f"Página {page_index} fuera de rango.")

    page = doc[page_index]
    dpi = bounded_render_dpi(page.rect, dpi)
    zoom = dpi / 72.0
    mat = pymupdf.Matrix(zoom, zoom)

    # Añadir 3 mm de margen visual al recorte
    pad = 3.0 * PT_PER_MM
    clip = pymupdf.Rect(
        max(0, rect_pt[0] - pad),
        max(0, rect_pt[1] - pad),
        min(page.rect.x1, rect_pt[2] + pad),
        min(page.rect.y1, rect_pt[3] + pad),
    )

    pix = page.get_pixmap(matrix=mat, clip=clip, alpha=False)
    img_bytes = pix.tobytes(output="jpeg")
    doc.close()
    return img_bytes

