"""Read-only issue inspection tied to the exact PDF that produced the findings."""

import math

import pymupdf

from document_identity import sha256_file
from issue_locations import locate_finding
from security_limits import bounded_render_dpi


class StaleIssueAnalysis(ValueError):
    pass


_ISSUE_EXPLANATIONS = {
    "BLEED_GEOMETRY_3MM": {
        "why": "Cuando un fondo, foto o filete llega hasta la línea de corte (TrimBox), la guillotina puede desplazarse décimas de milímetro al refilar y dejar un borde blanco visible si no sobresalen 3 mm completos.",
        "solution": "Extiende el diseño al menos 3 mm fuera del TrimBox (o usa «Sangre espejo / Ajustar sangrado» en IntelliPrint) y exporta con BleedBox de 3 mm.",
    },
    "PRINTER_MARKS_MISSING": {
        "why": "Sin pautas de corte y registro exteriores al formato final, el operario de guillotina y máquina no tiene referencia exacta de dónde cortar ni comprobar el calce.",
        "solution": "Activa las marcas de corte exteriores al exportar el PDF o pulsa «Añadir marcas de corte» en IntelliPrint.",
    },
    "SAFETY_MARGIN_TRIMBOX": {
        "why": "Los textos o logotipos situados demasiado cerca del corte corren riesgo de quedar guillotinados o visualmente pegados al borde.",
        "solution": "Separa los textos y elementos importantes al menos 3 mm hacia el interior respecto al TrimBox (o 8–10 mm en el lomo si va encuadernado).",
    },
    "DOCUMENT_OUTPUT_ICC": {
        "why": "Un perfil RGB o la ausencia de OutputIntent CMYK provoca conversiones imprevisibles de color en el RIP y desviaciones de tono en prensa.",
        "solution": "Convierte el documento a CMYK e incrusta el perfil ICC de salida adecuado (p. ej. ISO Coated v2 / FOGRA39 o FOGRA51).",
    },
    "SOURCE_COLOR_DIAGNOSTIC": {
        "why": "Las imágenes o vectores en RGB no tienen separación directa en planchas CMYK; al convertirlos automáticamente en máquina los negros y colores vivos pueden apagarse o virar.",
        "solution": "Convierte imágenes y vectores RGB a CMYK con perfil ICC desde tu programa de maquetación o con el conversor CMYK de IntelliPrint.",
    },
    "PRINT_IMAGE_EFFECTIVE_PPI": {
        "why": "Una imagen con resolución efectiva inferior a la exigida por el soporte se verá pixelada, borrosa o con bordes dentados al imprimirse.",
        "solution": "Sustituye la imagen por un original de mayor resolución (300 ppp al tamaño final de impresión) o reduce su escala en la maquetación.",
    },
    "MAX_INK_COVERAGE": {
        "why": "Superar la cobertura máxima de tinta (TAC) que admite el papel impide el secado, provoca repintado en la pila y empasta las sombras.",
        "solution": "Aplica el limitador TAC de IntelliPrint o ajusta las imágenes/negros en CMYK por debajo del límite del perfil.",
    },
    "TAC_NOT_MEASURED": {
        "why": "No se ha podido verificar la cobertura total de tinta en alguno de los objetos, por lo que podría existir exceso de tinta oculto.",
        "solution": "Revisa las separaciones en la pestaña «Previsualización de Separaciones» o verifica la cobertura en el RIP.",
    },
    "USED_FONTS_EMBEDDED": {
        "why": "Si una tipografía no está incrustada en el PDF, el RIP la sustituirá por otra fuente genérica y cambiará el diseño y los saltos de línea.",
        "solution": "Vuelve a exportar incrustando todas las fuentes o traza los textos a curvas con IntelliPrint.",
    },
    "SPOT_COLOR_NOT_ALLOWED": {
        "why": "Las tintas planas (Pantone) requieren una plancha y cuerpo impresor adicional o su conversión a cuatricromía; si el perfil no las admite encarecen o bloquean el trabajo.",
        "solution": "Convierte las tintas planas a CMYK desde IntelliPrint o confirma en taller si se imprimirá con plancha directa.",
    },
    "GRAPHICS_NOT_VERIFIED": {
        "why": "No se ha podido analizar completamente el flujo gráfico interno del PDF, por lo que pueden existir colores RGB o atributos de sobreimpresión sin validar.",
        "solution": "Revisa el PDF original o vuelve a exportarlo como PDF/X-4 estándar antes de enviarlo a prensa.",
    },
    "HAIRLINE_DETECTED": {
        "why": "Los filetes excesivamente finos (< 0,25 pt) pueden desaparecer en el insolado de planchas o quedar discontinuos al imprimir.",
        "solution": "Engrosa los trazos finos a un mínimo de 0,25–0,3 pt con la herramienta «Corregir filetes» de IntelliPrint.",
    },
    "BLACK_TEXT_KNOCKOUT_100": {
        "why": "Si el texto negro 100 % K cala (knockout) el fondo de color, cualquier mínimo desajuste de registro en máquina dejará halos blancos alrededor de las letras.",
        "solution": "Activa la sobreimpresión del negro 100 % K con «Sobreimprimir 100 % K» en IntelliPrint.",
    },
    "WHITE_OVERPRINT": {
        "why": "Un objeto blanco con sobreimpresión activada desaparece por completo al imprimirse sobre fondos de color, porque no añade tinta ni cala el fondo.",
        "solution": "Desactiva la sobreimpresión en objetos blancos (knockout) usando la corrección automática de IntelliPrint.",
    },
    "RICH_BLACK_SMALL_TEXT": {
        "why": "El texto pequeño compuesto en negro enriquecido (4 tintas) sufre descalces de registro y se vuelve borroso o con bordes de colores.",
        "solution": "Convierte los textos pequeños a 100 % K puro con el corrector de IntelliPrint.",
    },
    "VARNISH_KNOCKOUT": {
        "why": "Una tinta técnica (barniz UVI, troquel o stamping) en calado perforará la imagen inferior en las planchas CMYK.",
        "solution": "Configura esa tinta técnica en sobreimpresión desde IntelliPrint para que no altere las tintas de impresión.",
    },
    "PANTONE_OVERPRINT": {
        "why": "Una tinta Pantone sobreimpresa se mezclará con las tintas que tenga debajo y cambiará el color esperado.",
        "solution": "Verifica si la mezcla es intencionada; si no, pásala a calado (knockout) en el original.",
    },
}


def explain_finding(finding):
    """Return a concise workshop explanation and remediation for any finding."""
    rule_id = str((finding or {}).get("rule_id") or (finding or {}).get("type") or "").strip().upper()
    if rule_id in _ISSUE_EXPLANATIONS:
        return dict(_ISSUE_EXPLANATIONS[rule_id])
    if "BARCODE" in rule_id or "QR" in rule_id:
        return {
            "why": "Un código de barras o QR en varias tintas, sin zona muda o con baja resolución puede fallar al leerse en escáneres comerciales.",
            "solution": "Convierte los códigos a 100 % K puro sobre reserva blanca con el corrector de Códigos & QR de IntelliPrint.",
        }
    return {
        "why": "Esta incidencia técnica puede afectar al resultado final en plancha, guillotina o reproducción de color en máquina.",
        "solution": "Revisa los detalles indicados arriba y aplica la corrección recomendada en IntelliPrint o en el archivo original.",
    }


def checked_pdf_identity(pdf_path, job_data, expected_sha256=None):
    digest = sha256_file(pdf_path)
    meta = job_data.get("job_meta", {})
    recorded = meta.get("current_sha256") or meta.get("sha256")
    if (expected_sha256 and digest != expected_sha256.lower()) or (recorded and digest != recorded):
        raise StaleIssueAnalysis("El PDF ha cambiado. Actualiza el análisis antes de abrir el visor.")
    return digest


def normalized_regions(page, rectangles):
    """Rotate physical CropBox-relative coordinates, including older MuPDF UserUnit behavior.

    Some MuPDF versions return an unscaled translation in rotation_matrix when
    UserUnit is present. Work directly in the physical dimensions of page.rect.
    """
    visible = page.rect
    rotation = page.rotation % 360
    width, height = ((visible.height, visible.width) if rotation in (90, 270)
                     else (visible.width, visible.height))
    result = []
    for rectangle in rectangles:
        try:
            box = pymupdf.Rect(rectangle)
            if not all(math.isfinite(value) for value in box) or box.is_empty or not box.is_valid:
                continue
            x0, y0, x1, y1 = box
            if rotation == 90:
                box = pymupdf.Rect(height - y1, x0, height - y0, x1)
            elif rotation == 180:
                box = pymupdf.Rect(width - x1, height - y1, width - x0, height - y0)
            elif rotation == 270:
                box = pymupdf.Rect(y0, width - x1, y1, width - x0)
            box = box & pymupdf.Rect(0, 0, visible.width, visible.height)
            if box.is_empty or not box.is_valid:
                continue
            result.append({"x": box.x0 / visible.width, "y": box.y0 / visible.height,
                           "width": box.width / visible.width, "height": box.height / visible.height})
        except (ValueError, TypeError, OverflowError):
            continue
    return result


def inspect_finding(pdf_path, job_data, finding_index, expected_sha256=None):
    findings = job_data.get("findings") or []
    if not 0 <= finding_index < len(findings):
        raise IndexError("Incidencia no encontrada en el análisis actual.")
    finding = findings[finding_index]
    if not isinstance(finding, dict):
        raise ValueError("La incidencia no contiene datos válidos.")
    page_number = finding.get("page") or 1
    if isinstance(page_number, bool) or not isinstance(page_number, int):
        raise ValueError("La incidencia no indica una página válida.")
    digest = checked_pdf_identity(pdf_path, job_data, expected_sha256)
    with pymupdf.open(pdf_path) as doc:
        if not 1 <= page_number <= len(doc):
            raise ValueError("La página de la incidencia está fuera del documento.")
        page = doc[page_number - 1]
        regions = normalized_regions(page, locate_finding(page, finding, job_data.get("job_summary") or {}))
        result = {"sha256": digest, "page": page_number, "pages": len(doc),
                  "width": page.rect.width, "height": page.rect.height,
                  "regions": regions, "location_status": "exact" if regions else "page",
                  "explanation": explain_finding(finding),
                  "finding": dict(finding)}
    return result


def render_issue_page(pdf_path, job_data, page_number, expected_sha256, dpi):
    digest = checked_pdf_identity(pdf_path, job_data, expected_sha256)
    with pymupdf.open(pdf_path) as doc:
        if not 1 <= page_number <= len(doc):
            raise ValueError("Página fuera del documento.")
        page = doc[page_number - 1]
        pixmap = page.get_pixmap(dpi=bounded_render_dpi(page.rect, dpi), alpha=False)
        rendered = pixmap.tobytes("png")
    if sha256_file(pdf_path) != digest:
        raise StaleIssueAnalysis("El PDF cambió durante la previsualización. Actualiza el análisis.")
    return rendered
