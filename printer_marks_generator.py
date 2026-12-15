"""
printer_marks_generator.py - Generador de Marcas de Imprenta Profesionales
Inyecta marcas de corte (crop marks), marcas de sangrado, cruces de registro,
tiras de control densitométrico CMYK e información de archivo en el área de slug exterior.
"""

from datetime import datetime
from io import BytesIO
import math
from pathlib import Path
from typing import Dict, Any, List, Optional
import pymupdf
from pdf_utils import atomic_output, add_form_resource, pdf_numbers, rect_clip
import pikepdf


def _is_black_cmyk(operands) -> bool:
    if len(operands) != 4:
        return False
    try:
        vals = [float(v) for v in operands]
    except (TypeError, ValueError):
        return False
    return vals[0] <= 0.01 and vals[1] <= 0.01 and vals[2] <= 0.01 and vals[3] >= 0.99


def _convert_form_black_to_registration_all(pdf_doc: pikepdf.Pdf, form_xobj: pikepdf.Stream) -> None:
    """Rewrite 100% K registration elements inside the marks Form XObject to Separation /All."""
    reg_fn = pdf_doc.make_stream(b"{ dup dup dup }")
    reg_fn.FunctionType = 4
    reg_fn.Domain = pikepdf.Array([0, 1])
    reg_fn.Range = pikepdf.Array([0, 1, 0, 1, 0, 1, 0, 1])
    reg_cs = pikepdf.Array([pikepdf.Name.Separation, pikepdf.Name.All, pikepdf.Name.DeviceCMYK, reg_fn])

    res = pikepdf.Dictionary(form_xobj.get("/Resources") or {})
    colors = pikepdf.Dictionary(res.get("/ColorSpace") or {})
    cs_name = pikepdf.Name("/IPRegAll")
    while cs_name in colors:
        cs_name = pikepdf.Name(f"{cs_name}_1")
    colors[cs_name] = reg_cs
    res.ColorSpace = colors
    form_xobj.Resources = res

    new_cmds = []
    for operands, operator in pikepdf.parse_content_stream(form_xobj):
        op_str = str(operator)
        if op_str == "k" and _is_black_cmyk(operands):
            new_cmds.append(([cs_name], pikepdf.Operator("cs")))
            new_cmds.append(([1], pikepdf.Operator("scn")))
        elif op_str == "K" and _is_black_cmyk(operands):
            new_cmds.append(([cs_name], pikepdf.Operator("CS")))
            new_cmds.append(([1], pikepdf.Operator("SCN")))
        else:
            new_cmds.append((operands, operator))
    form_xobj.write(pikepdf.unparse_content_stream(new_cmds))


def add_printer_marks_to_pdf(
    pdf_path: str,
    output_path: str,
    slug_margin_mm: float = 10.0,
    bleed_mm: float = 3.0,
    job_filename: Optional[str] = None,
    job_id: Optional[str] = None,
    base_url: str = "",
) -> Dict[str, Any]:
    """
    Añade marcas de imprenta estándar ISO a todas las páginas de un PDF:
    - Marcas de corte (Crop Marks) en los 4 vértices del TrimBox (en tinta de registro /All).
    - Cruces de registro (Registration Targets) centradas en los 4 bordes (en tinta de registro /All).
    - Tira de control cromático CMYK (parches C, M, Y, K y sobreimpresiones).
    - Información de trabajo (nombre de archivo, página y fecha) en /All y QR en 100 % K puro.
    - Normalización geométrica: MediaBox aloja las marcas, BleedBox define el sangrado,
      y TrimBox define las dimensiones netas de corte final.
    """
    if (not all(math.isfinite(v) for v in (bleed_mm, slug_margin_mm))
            or not 0 <= bleed_mm <= 100 or not 8 <= slug_margin_mm <= 100):
        raise ValueError('Sangrado o margen de marcas no válido (margen mínimo 8 mm).')

    src_doc = pikepdf.open(pdf_path)
    reg_doc = pymupdf.open()
    strip_doc = pymupdf.open()

    total_pages = len(src_doc.pages)
    doc_name = job_filename or Path(pdf_path).name
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    black = (0.0, 0.0, 0.0, 1.0)

    try:
        for idx, page in enumerate(src_doc.pages):
            trim = list(map(float, page.trimbox))
            unit = float(page.obj.get('/UserUnit', 1))
            if not math.isfinite(unit) or unit <= 0:
                raise ValueError('Unidad de página PDF no válida.')
            factor = 72 / 25.4 / unit
            bleed_pt, slug_pt = bleed_mm * factor, slug_margin_mm * factor
            margin = bleed_pt + slug_pt
            offset = bleed_pt + 1 * factor  # Marks begin OUTSIDE the artwork bleed.
            mark_len = 5 * factor
            w_pt, h_pt = trim[2] - trim[0], trim[3] - trim[1]
            if w_pt <= 0 or h_pt <= 0:
                raise ValueError('Caja de corte no válida.')
            tot_w, tot_h = w_pt + 2 * margin, h_pt + 2 * margin

            # Capa 1: Marcas de corte, registro y slug (convertidas a tinta de registro /Separation /All)
            rp = reg_doc.new_page(width=tot_w, height=tot_h)
            # Capa 2: Tira FOGRA CMYK + QR de trazabilidad 100 % K puro
            sp = strip_doc.new_page(width=tot_w, height=tot_h)

            tx0 = margin
            ty0 = margin
            tx1 = margin + w_pt
            ty1 = margin + h_pt

            # 1. Marcas de Corte (Crop Marks) en los 4 vértices
            rp.draw_line(pymupdf.Point(tx0, ty0 - offset - mark_len), pymupdf.Point(tx0, ty0 - offset), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx0 - offset - mark_len, ty0), pymupdf.Point(tx0 - offset, ty0), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx1, ty0 - offset - mark_len), pymupdf.Point(tx1, ty0 - offset), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx1 + offset, ty0), pymupdf.Point(tx1 + offset + mark_len, ty0), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx0, ty1 + offset), pymupdf.Point(tx0, ty1 + offset + mark_len), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx0 - offset - mark_len, ty1), pymupdf.Point(tx0 - offset, ty1), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx1, ty1 + offset), pymupdf.Point(tx1, ty1 + offset + mark_len), color=black, width=0.35)
            rp.draw_line(pymupdf.Point(tx1 + offset, ty1), pymupdf.Point(tx1 + offset + mark_len, ty1), color=black, width=0.35)

            # 2. Cruces de Registro (Registration Targets) en los 4 costados
            def draw_reg_target(p, cx, cy):
                r_outer = min(5.0 / unit, max(slug_pt * 0.35, 1.0 / unit))
                r_inner = r_outer * 0.5
                arm = r_outer * 1.4
                p.draw_circle(pymupdf.Point(cx, cy), r_outer, color=black, width=0.35 / unit)
                p.draw_circle(pymupdf.Point(cx, cy), r_inner, color=black, width=0.35 / unit)
                p.draw_line(pymupdf.Point(cx - arm, cy), pymupdf.Point(cx + arm, cy), color=black, width=0.35 / unit)
                p.draw_line(pymupdf.Point(cx, cy - arm), pymupdf.Point(cx, cy + arm), color=black, width=0.35 / unit)

            draw_reg_target(rp, margin + w_pt / 2, slug_pt / 2)
            draw_reg_target(rp, margin + w_pt / 2, tot_h - slug_pt / 2)
            draw_reg_target(rp, slug_pt / 2, margin + h_pt / 2)
            draw_reg_target(rp, tot_w - slug_pt / 2, margin + h_pt / 2)

            # 3. Tira de Control Normalizada FOGRA / ISO 12647-2 (en capa CMYK)
            try:
                from control_strip_engine import draw_fogra_control_strip
                with pymupdf.open() as strip_src:
                    strip_page = strip_src.new_page(width=400, height=20)
                    strip_width = draw_fogra_control_strip(strip_page, 0, 1, swatch_w=5.5, swatch_h=5.5, show_labels=True)
                    scale = min(1 / unit, max(w_pt / 2 - 10 / unit, 1) / strip_width)
                    rect = pymupdf.Rect(margin, tot_h - slug_pt / 2 - 6 * scale,
                                        margin + strip_width * scale, tot_h - slug_pt / 2 + 6 * scale)
                    sp.show_pdf_page(rect, strip_src, 0, clip=pymupdf.Rect(0, 0, strip_width, 12))
            except Exception:
                colors = [
                    (0.0, 0.65, 0.9), (0.85, 0.0, 0.5), (0.95, 0.85, 0.0), (0.1, 0.1, 0.1),
                    (0.3, 0.15, 0.6), (0.1, 0.6, 0.25), (0.85, 0.25, 0.1), (0.5, 0.5, 0.5)
                ]
                swatch_size = min(6.0 / unit, max(slug_pt * 0.6, 1.0 / unit))
                gap_sw = 2.0 / unit
                start_x = tot_w - margin - len(colors) * (swatch_size + gap_sw)
                start_y = slug_pt / 2 - swatch_size / 2
                for i, col in enumerate(colors):
                    sx = start_x + i * (swatch_size + gap_sw)
                    sp.draw_rect(pymupdf.Rect(sx, start_y, sx + swatch_size, start_y + swatch_size), color=black, fill=col, width=0.25 / unit)

            # 4. Información de Trabajo (Slug) en tinta de registro /All
            info_text = f"{doc_name} · Pág {idx + 1}/{total_pages} · {now_str} · IntelliPrint-SalesianosUrnieta-CIFPMendizabalaLHII"
            font_size = 6.5 / unit
            available = max(w_pt / 2 - 10 / unit, 1)
            while info_text and pymupdf.get_text_length(info_text, fontsize=font_size) > available:
                info_text = info_text[:-1]
            rp.insert_text(pymupdf.Point(margin, slug_pt / 2 + 2 / unit), info_text, fontsize=font_size, color=black)

            # Código QR de Trazabilidad vectorial 100 % K puro en área Slug (fuera de BleedBox)
            if job_id:
                try:
                    from traceability_engine import embed_traceability_qr
                    pad = min(2.0 / unit, slug_pt * 0.1)
                    qr_sz = max(4.0 / unit, min(slug_pt * 0.78, slug_pt - 2 * pad))
                    qr_x0 = pad
                    qr_y0 = max(pad, (slug_pt - qr_sz) / 2)
                    qr_rect = pymupdf.Rect(qr_x0, qr_y0, qr_x0 + qr_sz, qr_y0 + qr_sz)
                    embed_traceability_qr(sp, qr_rect, job_id=job_id, base_url=base_url)
                except Exception:
                    pass

        with pikepdf.open(BytesIO(reg_doc.tobytes())) as reg_marks, pikepdf.open(BytesIO(strip_doc.tobytes())) as strip_marks:
            for page, reg_ov, strip_ov in zip(src_doc.pages, reg_marks.pages, strip_marks.pages):
                trim = list(map(float, page.trimbox))
                unit = float(page.obj.get('/UserUnit', 1))
                if not math.isfinite(unit) or unit <= 0:
                    unit = 1.0
                bleed = bleed_mm * 72 / 25.4 / unit
                slug = slug_margin_mm * 72 / 25.4 / unit
                bb = [trim[0] - bleed, trim[1] - bleed, trim[2] + bleed, trim[3] + bleed]
                media = [bb[0] - slug, bb[1] - slug, bb[2] + slug, bb[3] + slug]
                # Clip old slug/marks, retaining all artwork INCLUDING its bleed.
                page.contents_add(('q\n' + rect_clip(bb)).encode('ascii'), prepend=True)
                page.contents_add(b'\nQ\n')

                reg_form = src_doc.copy_foreign(reg_ov.as_form_xobject(handle_transformations=False))
                reg_form.BBox = list(map(float, reg_ov.mediabox))
                _convert_form_black_to_registration_all(src_doc, reg_form)
                reg_name = add_form_resource(page, reg_form)

                strip_form = src_doc.copy_foreign(strip_ov.as_form_xobject(handle_transformations=False))
                strip_form.BBox = list(map(float, strip_ov.mediabox))
                strip_name = add_form_resource(page, strip_form)

                translate = pdf_numbers([1, 0, 0, 1, media[0], media[1]])
                page.contents_add(
                    (f'q\n{translate} cm\n{reg_name} Do\nQ\nq\n{translate} cm\n{strip_name} Do\nQ\n').encode('ascii')
                )
                page.MediaBox = media
                page.CropBox = media
                page.TrimBox = trim
                page.BleedBox = bb
            with atomic_output(output_path) as temporary:
                src_doc.save(temporary)
                src_doc.close()  # Release the source before replacing it on Windows.
    finally:
        reg_doc.close()
        strip_doc.close()
        src_doc.close()

    return {
        "status": "success", "success": True,
        "pages_processed": total_pages,
        "bleed_mm": bleed_mm,
        "slug_margin_mm": slug_margin_mm
    }

