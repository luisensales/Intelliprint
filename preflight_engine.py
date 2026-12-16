import os
import io
import re
import json
import math
import numpy as np
import pymupdf as fitz
import pikepdf
from decimal import Decimal
from collections import Counter
from pathlib import Path
from pdf_utils import iter_resources
from security_limits import validate_pdf_resources, release_pdf_memory, bounded_render_dpi
from pdf_graphics import (GraphicsState, resolve_color_space, new_graphics_state,
                          form_initial_state, effective_font_size, painting_components,
                          visible_text, rewrite_page_graphics, TEXT_SHOW)
from icc_manager import detect_pdf_output_intent, apply_icc_to_pdf
from spellcheck_engine import PrepressSpellChecker

VARNISH_KEYWORDS = ['barniz', 'varnish', 'laca', 'lacquer', 'uv', 'gloss', 'brillo', 'mate', 'matt', 'acabado', 'dieline', 'troquel', 'stamping']

def is_varnish_name(name):
    clean = re.sub(r'[^a-zA-Z0-9]', '', str(name)).lower()
    return any(k in clean for k in VARNISH_KEYWORDS)

def is_pantone_name(name):
    clean = re.sub(r'[^a-zA-Z0-9]', '', str(name)).lower()
    return 'pantone' in clean or 'pms' in clean

def resolve_cs(cs_ref, resources):
    return resolve_color_space(cs_ref, resources)


def _lab_to_rgb(L, a, b):
    try:
        y = (float(L) + 16.0) / 116.0
        x = float(a) / 500.0 + y
        z = y - float(b) / 200.0
        def f_inv(t):
            return t**3 if t > 0.2068966 else 3.0 * (0.2068966**2) * (t - 4.0/29.0)
        X = 0.95047 * f_inv(x)
        Y = 1.00000 * f_inv(y)
        Z = 1.08883 * f_inv(z)
        r = 3.2406 * X - 1.5372 * Y - 0.4986 * Z
        g = -0.9689 * X + 1.8758 * Y + 0.0415 * Z
        b = 0.0557 * X - 0.2040 * Y + 1.0570 * Z
        def gamma(v):
            v = max(0.0, min(1.0, v))
            return 1.055 * (v ** (1.0/2.4)) - 0.055 if v > 0.0031308 else 12.92 * v
        R = int(round(gamma(r) * 255))
        G = int(round(gamma(g) * 255))
        B = int(round(gamma(b) * 255))
        return f"#{R:02x}{G:02x}{B:02x}"
    except Exception:
        return "#475569"


def _cmyk_to_rgb(c, m, y, k):
    try:
        r = int(round(255 * (1.0 - float(c)) * (1.0 - float(k))))
        g = int(round(255 * (1.0 - float(m)) * (1.0 - float(k))))
        b = int(round(255 * (1.0 - float(y)) * (1.0 - float(k))))
        return f"#{max(0,min(255,r)):02x}{max(0,min(255,g)):02x}{max(0,min(255,b)):02x}"
    except Exception:
        return "#475569"


def extract_pdf_spot_colors(pike_doc) -> list[dict]:
    """
    Extrae todas las tintas planas / directas (Separation y DeviceN) del documento PDF,
    identificando su nombre (ej: PANTONE 7545 C, Barniz, Troquel), su tipo y su color
    aproximado en hexadecimal para la muestra en la interfaz.
    """
    spots = {}
    try:
        for p_idx, res in iter_resources(pike_doc):
            if not res:
                continue
            cs_dict = res.get('/ColorSpace', {})
            for cs_name, cs_val in cs_dict.items():
                if not isinstance(cs_val, pikepdf.Array) or len(cs_val) < 2:
                    continue
                cs_type = str(cs_val[0])
                names = []
                if cs_type == '/Separation':
                    name = str(cs_val[1]).lstrip('/')
                    if name not in ('All', 'None'):
                        names.append(name)
                elif cs_type == '/DeviceN' and len(cs_val) >= 2:
                    names_arr = cs_val[1]
                    if isinstance(names_arr, pikepdf.Array):
                        for n in names_arr:
                            name = str(n).lstrip('/')
                            if name not in ('All', 'None', 'Cyan', 'Magenta', 'Yellow', 'Black'):
                                names.append(name)

                # Aproximar color de muestra para la interfaz
                hex_color = "#475569"
                alt_space = str(cs_val[2]) if len(cs_val) > 2 else ""
                func = cs_val[3] if len(cs_val) > 3 else None
                if func and hasattr(func, 'get') and '/C1' in func:
                    try:
                        c1 = [float(x) for x in func['/C1']]
                        if 'Lab' in alt_space or len(c1) == 3:
                            hex_color = _lab_to_rgb(c1[0], c1[1], c1[2])
                        elif len(c1) >= 4:
                            hex_color = _cmyk_to_rgb(c1[0], c1[1], c1[2], c1[3])
                    except Exception:
                        pass

                for name in names:
                    if name not in spots:
                        s_type = "PANTONE" if is_pantone_name(name) else ("BARNIZ" if is_varnish_name(name) else "DIRECTA")
                        spots[name] = {
                            "name": name,
                            "type": s_type,
                            "color_hex": hex_color,
                            "pages": []
                        }
                    if p_idx not in spots[name]["pages"]:
                        spots[name]["pages"].append(p_idx)
    except Exception:
        pass
    return list(spots.values())


def _has_visible_text(op_str: str, operands: list) -> bool:
    return visible_text(op_str, operands)


def is_fill_color_white(cs_type, fill_color):
    """Retorna True si el color de relleno es blanco (0% tinta en CMYK/Gray o 100% RGB)."""
    if not fill_color:
        return False
    if cs_type == 'DeviceGray' and len(fill_color) >= 1:
        return fill_color[0] >= 0.99
    elif cs_type == 'DeviceRGB' and len(fill_color) >= 3:
        return all(c >= 0.98 for c in fill_color[:3])
    elif cs_type == 'DeviceCMYK' and len(fill_color) >= 4:
        return all(c <= 0.01 for c in fill_color[:4])
    return False

def is_stroke_color_white(cs_type, stroke_color):
    """Retorna True si el color de trazo es blanco (0% tinta en CMYK/Gray o 100% RGB)."""
    if not stroke_color:
        return False
    if cs_type == 'DeviceGray' and len(stroke_color) >= 1:
        return stroke_color[0] >= 0.99
    elif cs_type == 'DeviceRGB' and len(stroke_color) >= 3:
        return all(c >= 0.98 for c in stroke_color[:3])
    elif cs_type == 'DeviceCMYK' and len(stroke_color) >= 4:
        return all(c <= 0.01 for c in stroke_color[:4])
    return False

def _is_dark_black_fill_state(state):
    """Devuelve True si el color de relleno activo es negro puro 100% K (Gray <= 1% o CMYK K >= 99%)."""
    cs_type, _ = state['fill_cs']
    fill_color = state['fill_color']
    if cs_type == 'DeviceGray' and len(fill_color) >= 1:
        return fill_color[0] <= 0.01
    if cs_type == 'DeviceCMYK' and len(fill_color) >= 4:
        c, m, y, k = fill_color[:4]
        return c <= 0.05 and m <= 0.05 and y <= 0.05 and k >= 0.99
    return False


def _is_dark_black_knockout_op(op_str, operands, state):
    """Devuelve True si la operación de texto visible pinta negro 100% K sin sobreimpresión."""
    if op_str not in TEXT_SHOW:
        return False
    is_fill, _ = painting_components(op_str, operands, state)
    return is_fill and not state['op'] and _is_dark_black_fill_state(state) and _has_visible_text(op_str, operands)


def _tag_idx_to_rgb_tuple(idx):
    encoded = 0x010000 + (idx % 0x7EFFFF)
    return (encoded >> 16) & 0xFF, (encoded >> 8) & 0xFF, encoded & 0xFF


def _cmyk_rect_has_ink(bg_pix, page_rect, bbox, scale, threshold=2):
    """Devuelve True si algún píxel CMYK del fondo dentro de `bbox` tiene tinta (>= 1%)."""
    clipped = fitz.Rect(bbox) & page_rect
    if clipped.is_empty or clipped.width <= 0 or clipped.height <= 0:
        return False
    if isinstance(bg_pix, np.ndarray):
        bg_arr = bg_pix
        ph, pw = bg_arr.shape[:2]
    else:
        pw, ph = bg_pix.width, bg_pix.height
        bg_arr = np.frombuffer(bg_pix.samples_mv, dtype=np.uint8).reshape(ph, pw, 4)
    ix0 = max(0, int(math.floor((clipped.x0 - page_rect.x0) * scale)))
    iy0 = max(0, int(math.floor((clipped.y0 - page_rect.y0) * scale)))
    ix1 = min(pw, int(math.ceil((clipped.x1 - page_rect.x0) * scale)))
    iy1 = min(ph, int(math.ceil((clipped.y1 - page_rect.y0) * scale)))
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    region = bg_arr[iy0:iy1, ix0:ix1]
    return bool(region.size and int(region.max()) >= threshold)


def _rewrite_knockout_tags(pdf, page):
    """Asigna un color RGB único (0x010000 + idx) a cada texto candidato 100% K en calado."""
    counter = [0]
    clone_counter = [0]

    def scope(content, original_resources, initial, ancestors):
        if len(ancestors) > 50:
            raise ValueError('Demasiados formularios PDF anidados.')
        orig_res = original_resources if original_resources is not None else pikepdf.Dictionary()
        resources = pikepdf.Dictionary(orig_res)
        if '/ColorSpace' in resources and '/DefaultRGB' in resources['/ColorSpace']:
            cs_dict = pikepdf.Dictionary(resources['/ColorSpace'])
            if '/DefaultRGB' in cs_dict:
                del cs_dict['/DefaultRGB']
            resources.ColorSpace = cs_dict
        originals = orig_res.get('/XObject', {}) or {}
        xobjects = pikepdf.Dictionary(originals)
        tracker = GraphicsState(initial)
        commands, modified = [], False

        for command in pikepdf.parse_content_stream(content):
            if isinstance(command, pikepdf.ContentStreamInlineImage):
                commands.append(command)
                continue
            operands, operator = command
            op = str(operator)
            state = tracker.feed(operands, op, orig_res)
            if op in TEXT_SHOW and _has_visible_text(op, operands):
                modified = True
                if _is_dark_black_knockout_op(op, operands, state):
                    r, g, b = _tag_idx_to_rgb_tuple(counter[0])
                    counter[0] += 1
                    commands.append(([r / 255.0, g / 255.0, b / 255.0], pikepdf.Operator('rg')))
                else:
                    commands.append(([0, 0, 0], pikepdf.Operator('rg')))
            elif op == 'Do' and operands:
                key = operands[0]
                form = originals.get(key)
                if form is not None and str(form.get('/Subtype')) == '/Form':
                    identity = form.objgen
                    if identity in ancestors:
                        raise ValueError('Referencia circular entre formularios PDF.')
                    child_cmds, child_res, changed = scope(
                        form, form.get('/Resources', orig_res),
                        form_initial_state(form, state), ancestors + (identity,))
                    if changed:
                        modified = True
                        clone_counter[0] += 1
                        replacement = pikepdf.Name(f'/IPTagForm{clone_counter[0]}')
                        while replacement in xobjects:
                            clone_counter[0] += 1
                            replacement = pikepdf.Name(f'/IPTagForm{clone_counter[0]}')
                        clone = pdf.make_stream(pikepdf.unparse_content_stream(child_cmds))
                        for attr, value in form.items():
                            if str(attr) not in ('/Length', '/Filter', '/DecodeParms', '/Resources', '/Group'):
                                clone[attr] = value
                        clone.Resources = child_res
                        xobjects[replacement] = clone
                        operands = [replacement]
            commands.append((operands, operator))
        if tracker.stack:
            raise ValueError('El PDF contiene bloques q/Q sin equilibrar.')
        if '/XObject' in orig_res:
            resources.XObject = xobjects
        return commands, resources, modified

    orig_page_res = page.get('/Resources') or pikepdf.Dictionary()
    commands, resources, changed = scope(page, orig_page_res, new_graphics_state(page), ())
    if '/Group' in page.obj:
        del page.obj['/Group']
    if changed:
        page.Contents = pdf.make_stream(pikepdf.unparse_content_stream(commands))
        page.Resources = resources
    elif '/ColorSpace' in resources:
        page.Resources = resources
    return counter[0]


def _copy_foreign_value(target_pdf, val):
    if isinstance(val, pikepdf.Object) and val.is_indirect:
        return target_pdf.copy_foreign(val)
    if isinstance(val, pikepdf.Array):
        return pikepdf.Array([_copy_foreign_value(target_pdf, item) for item in val])
    if isinstance(val, pikepdf.Dictionary):
        return pikepdf.Dictionary({k: _copy_foreign_value(target_pdf, v) for k, v in val.items()})
    return val


def _glyph_mask_has_bg_ink(orig_page, bg_page, bbox, render_dpi, threshold=2):
    """Verifica si hay tinta de fondo (>= 1%) exactamente bajo los píxeles de las letras, ignorando márgenes del bbox."""
    clipped = fitz.Rect(bbox) & bg_page.rect
    if clipped.is_empty or clipped.width <= 0 or clipped.height <= 0:
        return False
    orig_clip = orig_page.get_pixmap(colorspace=fitz.csCMYK, dpi=render_dpi, clip=clipped, alpha=False)
    bg_clip = bg_page.get_pixmap(colorspace=fitz.csCMYK, dpi=render_dpi, clip=clipped, alpha=False)
    if not orig_clip.samples or len(orig_clip.samples) != len(bg_clip.samples):
        return True
    orig_arr = np.frombuffer(orig_clip.samples, dtype=np.uint8).reshape(-1, 4).astype(np.int16)
    bg_arr = np.frombuffer(bg_clip.samples, dtype=np.uint8).reshape(-1, 4)
    glyph_mask = np.any(np.abs(orig_arr - bg_arr.astype(np.int16)) >= 16, axis=1)
    if glyph_mask.any():
        return bool(np.any(bg_arr[glyph_mask] >= threshold))
    return bool(bg_arr.size and np.all(bg_arr.max(axis=1) >= 240))


def _count_knockout_texts_on_ink(pike_doc, p_page, pdf_path=None, page_index=None):
    """Cuenta cuántos textos 100% K sin sobreimpresión pisan realmente tinta (>0%) de fondo."""
    bg_doc = None
    tag_doc = None
    orig_doc = None
    try:
        bg_buf = io.BytesIO()
        with pikepdf.new() as bg_pdf:
            bg_pdf.pages.append(p_page)
            if '/OutputIntents' in pike_doc.Root:
                bg_pdf.Root.OutputIntents = _copy_foreign_value(bg_pdf, pike_doc.Root.OutputIntents)
            bg_page = bg_pdf.pages[0]
            if '/Resources' not in bg_page:
                bg_page.Resources = pikepdf.Dictionary()

            def hide_knockout(operands, op, state, _resources):
                if _is_dark_black_knockout_op(op, operands, state):
                    return ([([3], pikepdf.Operator('Tr'))],
                            [([state['text_render_mode']], pikepdf.Operator('Tr'))])
                return [], []

            rewrite_page_graphics(bg_pdf, bg_page, hide_knockout)
            bg_pdf.save(bg_buf, compress_streams=False)

        bg_doc = fitz.open(stream=bg_buf.getvalue(), filetype='pdf')
        fitz_bg_page = bg_doc[0]
        render_dpi = bounded_render_dpi(fitz_bg_page.rect, 72)
        scale = render_dpi / 72.0
        bg_pix = fitz_bg_page.get_pixmap(colorspace=fitz.csCMYK, dpi=render_dpi, alpha=False)
        bg_arr = np.frombuffer(bg_pix.samples_mv, dtype=np.uint8).reshape(bg_pix.height, bg_pix.width, 4)

        # Fast-path: si todo el fondo de la página sin texto negro es 0% tinta (blanco puro)
        if not bg_arr.size or int(bg_arr.max()) < 2:
            return 0

        tag_buf = io.BytesIO()
        with pikepdf.new() as tag_pdf:
            tag_pdf.pages.append(p_page)
            candidate_count = _rewrite_knockout_tags(tag_pdf, tag_pdf.pages[0])
            tag_pdf.save(tag_buf, compress_streams=False)

        if candidate_count <= 0:
            return 0

        tag_doc = fitz.open(stream=tag_buf.getvalue(), filetype='pdf')
        tagged_rects = {}
        for block in tag_doc[0].get_text('dict').get('blocks', []):
            for line in block.get('lines', []):
                for span in line.get('spans', []):
                    color_int = span.get('color', 0)
                    if color_int >= 0x010000:
                        tagged_rects.setdefault(color_int, []).append(span['bbox'])

        def ensure_orig_page():
            nonlocal orig_doc
            if orig_doc is None:
                if pdf_path is not None and page_index is not None:
                    orig_doc = fitz.open(pdf_path)
                    return orig_doc[page_index]
                orig_buf = io.BytesIO()
                with pikepdf.new() as orig_pdf:
                    orig_pdf.pages.append(p_page)
                    if '/OutputIntents' in pike_doc.Root:
                        orig_pdf.Root.OutputIntents = _copy_foreign_value(orig_pdf, pike_doc.Root.OutputIntents)
                    orig_pdf.save(orig_buf, compress_streams=False)
                orig_doc = fitz.open(stream=orig_buf.getvalue(), filetype='pdf')
            return orig_doc[page_index] if (pdf_path is not None and page_index is not None) else orig_doc[0]

        inked = 0
        unit_bg = _page_user_unit(fitz_bg_page)
        for idx in range(candidate_count):
            r, g, b = _tag_idx_to_rgb_tuple(idx)
            tag_color = (r << 16) | (g << 8) | b
            rects = tagged_rects.get(tag_color)
            if not rects:
                continue
            for bbox in rects:
                vis_bbox = _unrot_to_rendered(bbox, fitz_bg_page, unit_bg)
                if _cmyk_rect_has_ink(bg_arr, fitz_bg_page.rect, vis_bbox, scale):
                    if _glyph_mask_has_bg_ink(ensure_orig_page(), fitz_bg_page, vis_bbox, render_dpi):
                        inked += 1
                        break
        return inked
    finally:
        if bg_doc is not None:
            bg_doc.close()
        if tag_doc is not None:
            tag_doc.close()
        if orig_doc is not None:
            orig_doc.close()


def _page_inline_images_and_transparency(page, resources=None, ancestors=()):
    """Inspecciona si una página usa transparencia y devuelve las dimensiones de imágenes inline reales."""
    res = resources if resources is not None else (page.get('/Resources') or pikepdf.Dictionary())
    has_transparency = False
    inline_dims = Counter()
    if len(ancestors) > 50:
        return inline_dims, has_transparency

    group = page.get('/Group')
    if group is not None and str(group.get('/S', '')) == '/Transparency':
        has_transparency = True

    ext_gs = res.get('/ExtGState') or {}
    for gs_obj in ext_gs.values():
        bm = gs_obj.get('/BM')
        if bm is not None and str(bm) not in ('/Normal', 'Normal'):
            has_transparency = True
        for alpha_key in ('/ca', '/CA'):
            alpha_val = gs_obj.get(alpha_key)
            if alpha_val is not None:
                try:
                    if float(alpha_val) < 0.999:
                        has_transparency = True
                except (TypeError, ValueError):
                    pass
        smask = gs_obj.get('/SMask')
        if smask is not None and str(smask) != '/None':
            has_transparency = True

    xobjects = res.get('/XObject') or {}
    for command in pikepdf.parse_content_stream(page):
        if isinstance(command, pikepdf.ContentStreamInlineImage):
            try:
                inline_dict = command.operands[0]
                w = int(inline_dict.get('/Width') or inline_dict.get('/W') or 0)
                h = int(inline_dict.get('/Height') or inline_dict.get('/H') or 0)
                if w > 0 and h > 0:
                    inline_dims[(w, h)] += 1
            except Exception:
                inline_dims[(0, 0)] += 1
            continue
        operands, operator = command
        if str(operator) == 'Do' and operands:
            form = xobjects.get(operands[0])
            if form is not None and str(form.get('/Subtype')) == '/Form':
                if form.objgen in ancestors:
                    continue
                sub_dims, sub_trans = _page_inline_images_and_transparency(
                    form, form.get('/Resources', res), ancestors + (form.objgen,))
                inline_dims.update(sub_dims)
                if sub_trans:
                    has_transparency = True
    return inline_dims, has_transparency


def _filter_synthetic_transparency_images(img_list, pike_page):
    """Filtra superficies raster internas de transparencia (xref=0) que PyMuPDF emite sin imagen inline real."""
    if not any(img.get("xref", 0) == 0 for img in img_list):
        return img_list
    try:
        inline_dims, has_transparency = _page_inline_images_and_transparency(pike_page)
    except Exception:
        return img_list
    if not has_transparency:
        return img_list

    remaining_inline = Counter(inline_dims)
    filtered = []
    for img in img_list:
        if img.get("xref", 0) != 0:
            filtered.append(img)
            continue
        dims = (int(img.get("width", 0) or 0), int(img.get("height", 0) or 0))
        if remaining_inline.get(dims, 0) > 0:
            remaining_inline[dims] -= 1
            filtered.append(img)
        elif remaining_inline.get((0, 0), 0) > 0:
            remaining_inline[(0, 0)] -= 1
            filtered.append(img)
    return filtered


def scan_content_stream(commands, resources, page_num, overprint_data, initial_state=None, ancestors=()):
    resources = resources if resources is not None else pikepdf.Dictionary()
    if len(ancestors) > 50:
        raise ValueError('Demasiados formularios PDF anidados.')
    tracker = GraphicsState(initial_state)
    xobjects = resources.get('/XObject', {})
    for command in commands:
        if isinstance(command, pikepdf.ContentStreamInlineImage):
            continue
        operands, operator = command
        op_str = str(operator)
        state = tracker.feed(operands, op_str, resources)
        white_counted = False
        if op_str == 'Do' and operands:
            form = xobjects.get(operands[0])
            if form is not None and str(form.get('/Subtype')) == '/Form':
                if form.objgen in ancestors:
                    raise ValueError('Referencia circular entre formularios PDF.')
                scan_content_stream(list(pikepdf.parse_content_stream(form)),
                                    form.get('/Resources', resources), page_num, overprint_data,
                                    form_initial_state(form, state), ancestors + (form.objgen,))

        # Text operations
        if op_str in ['Tj', "'", '"', 'TJ']:
            is_fill, is_stroke = painting_components(op_str, operands, state)

            is_dark_black = _is_dark_black_fill_state(state)
            cs_type, spot_name = state['fill_cs']

            # Solo evaluar sobreimpresion si hay texto visible real en negro puro 100% K
            if is_dark_black and is_fill and _has_visible_text(op_str, operands):
                if state['op']:
                    overprint_data["black_text_overprint"] += 1
                    overprint_data["black_100_overprint"] += 1
                else:
                    overprint_data["black_text_knockout"] += 1
                    overprint_data["black_100_knockout"] += 1
                    inc_type = "BLACK_TEXT_KNOCKOUT_100"
                    inc_title = "Texto 100% K en calado (knockout)"
                    inc_msg = f"Texto en negro puro 100% K sin sobreimpresión en pág {page_num}. Debe sobreimprimir para evitar filetes blancos."

                    # Registrar maximo 1 incidencia por tipo y pagina
                    if not any(inc["page"] == page_num and inc["type"] == inc_type for inc in overprint_data["incidents"]):
                        overprint_data["incidents"].append({
                            "page": page_num,
                            "type": inc_type,
                            "severity": "WARNING",
                            "category": "Sobreimpresión",
                            "title": inc_title,
                            "message": inc_msg
                        })

            # Comprobar texto blanco en sobreimpresión (Error Crítico: desaparece en plancha)
            if _has_visible_text(op_str, operands):
                is_white_fill = is_fill and not spot_name and is_fill_color_white(cs_type, state['fill_color'])
                stroke_cs_type, stroke_spot = state['stroke_cs']
                is_white_stroke = is_stroke and not stroke_spot and is_stroke_color_white(stroke_cs_type, state['stroke_color'])
                if (is_white_fill and state['op']) or (is_white_stroke and state['OP']):
                    overprint_data["white_overprint"] += 1
                    if not any(inc["page"] == page_num and inc["type"] == "WHITE_OVERPRINT" for inc in overprint_data["incidents"]):
                        overprint_data["incidents"].append({
                            "page": page_num,
                            "type": "WHITE_OVERPRINT",
                            "severity": "ERROR",
                            "category": "Sobreimpresión",
                            "title": "Texto blanco en sobreimpresión (desaparecerá en plancha)",
                            "message": f"Texto blanco configurado para sobreimprimir en pág {page_num}. En plancha se borrará por completo al no calar las tintas inferiores."
                        })

            if is_fill and spot_name:
                check_spot(spot_name, state['op'], page_num, overprint_data, "texto")
            stroke_spot = state['stroke_cs'][1]
            if is_stroke and stroke_spot:
                check_spot(stroke_spot, state['OP'], page_num, overprint_data, "texto")

            # Comprobar negro enriquecido en texto pequeño (< 12 pt)
            # En imprenta offset el negro enriquecido en cuerpo pequeño provoca halos por desajuste de registro
            if is_fill and not spot_name and _has_visible_text(op_str, operands):
                font_pt = effective_font_size(state)
                is_small = 0 < font_pt < 12.0
                cs_type_f, _ = state['fill_cs']
                if is_small and cs_type_f == 'DeviceCMYK' and len(state['fill_color']) >= 4:
                    fc, fm, fy, fk = state['fill_color'][:4]
                    # Negro enriquecido = K > 0 pero también hay CMY significativo (> 5%)
                    is_rich_black = fk > 0.3 and (fc > 0.05 or fm > 0.05 or fy > 0.05)
                    if is_rich_black:
                        overprint_data["rich_black_small_text"] += 1
                        if not any(inc["page"] == page_num and inc["type"] == "RICH_BLACK_SMALL_TEXT" for inc in overprint_data["incidents"]):
                            overprint_data["incidents"].append({
                                "page": page_num,
                                "type": "RICH_BLACK_SMALL_TEXT",
                                "severity": "WARNING",
                                "category": "Color",
                                "title": f"Texto pequeño ({font_pt:.1f} pt) en negro enriquecido",
                                "message": f"Texto de {font_pt:.1f} pt con negro enriquecido (C:{int(fc*100)}% M:{int(fm*100)}% Y:{int(fy*100)}% K:{int(fk*100)}%) en pág {page_num}. En texto < 12 pt el negro enriquecido provoca halos de color por desajuste de registro. Debe usarse negro puro 0/0/0/100."
                            })

            # Telemetría de texto en RGB (candidato a 100% K / conversión CMYK vectorial)
            if _has_visible_text(op_str, operands):
                if is_fill and state['fill_cs'][0] in ('DeviceRGB', 'CalRGB') and len(state['fill_color']) >= 3:
                    overprint_data["rgb_text_ops"] = overprint_data.get("rgb_text_ops", 0) + 1
                    fc_rgb = state['fill_color'][:3]
                    if max(fc_rgb) <= 0.08 and (max(fc_rgb) - min(fc_rgb)) <= 0.025:
                        overprint_data["rgb_black_text_ops"] = overprint_data.get("rgb_black_text_ops", 0) + 1
                elif is_stroke and state['stroke_cs'][0] in ('DeviceRGB', 'CalRGB') and len(state['stroke_color']) >= 3:
                    overprint_data["rgb_text_ops"] = overprint_data.get("rgb_text_ops", 0) + 1

        # Vector fills & strokes (RGB telemetry + existing spot/white/hairline checks)
        if op_str in ['f', 'F', 'f*', 's', 'S', 'b', 'b*', 'B', 'B*']:
            is_v_fill, is_v_stroke = painting_components(op_str, operands, state)
            if (is_v_fill and state['fill_cs'][0] in ('DeviceRGB', 'CalRGB')) or (
                is_v_stroke and state['stroke_cs'][0] in ('DeviceRGB', 'CalRGB')
            ):
                overprint_data["rgb_vector_ops"] = overprint_data.get("rgb_vector_ops", 0) + 1

        # Vector fills
        if op_str in ['f', 'F', 'f*', 'b', 'b*', 'B', 'B*']:
            cs_type, spot_name = state['fill_cs']
            if spot_name:
                check_spot(spot_name, state['op'], page_num, overprint_data, "relleno")
            elif state['op'] and is_fill_color_white(cs_type, state['fill_color']):
                overprint_data["white_overprint"] += 1
                white_counted = True
                if not any(inc["page"] == page_num and inc["type"] == "WHITE_OVERPRINT" for inc in overprint_data["incidents"]):
                    overprint_data["incidents"].append({
                        "page": page_num,
                        "type": "WHITE_OVERPRINT",
                        "severity": "ERROR",
                        "category": "Sobreimpresión",
                        "title": "Vector blanco en sobreimpresión (desaparecerá en plancha)",
                        "message": f"Relleno vectorial blanco con sobreimpresión activa en pág {page_num}. En plancha se borrará por completo."
                    })

        # Vector strokes
        if op_str in ['s', 'S', 'b', 'b*', 'B', 'B*']:
            cs_type, spot_name = state['stroke_cs']
            if spot_name:
                check_spot(spot_name, state['OP'], page_num, overprint_data, "trazo")
            elif state['OP'] and is_stroke_color_white(cs_type, state['stroke_color']):
                if not white_counted:
                    overprint_data["white_overprint"] += 1
                if not any(inc["page"] == page_num and inc["type"] == "WHITE_OVERPRINT" for inc in overprint_data["incidents"]):
                    overprint_data["incidents"].append({
                        "page": page_num,
                        "type": "WHITE_OVERPRINT",
                        "severity": "ERROR",
                        "category": "Sobreimpresión",
                        "title": "Trazo blanco en sobreimpresión (desaparecerá en plancha)",
                        "message": f"Línea o trazo blanco con sobreimpresión activa en pág {page_num}. Desaparecerá en la impresión."
                    })

            # Comprobar filetes demasiado finos (< 0.25 pt / hairline)
            lw = state.get('line_width', 1.0)
            ctm = state.get('ctm_scale', 1.0)
            effective_lw = lw * ctm if ctm > 0 else lw
            minimum_line_width = overprint_data.get("min_hairline_threshold", 0.25)
            if 0.0 <= effective_lw < minimum_line_width:
                overprint_data["hairlines_count"] = overprint_data.get("hairlines_count", 0) + 1
                if not any(inc["page"] == page_num and inc["type"] == "HAIRLINE_DETECTED" for inc in overprint_data["incidents"]):
                    overprint_data["incidents"].append({
                        "page": page_num,
                        "type": "HAIRLINE_DETECTED",
                        "severity": "WARNING",
                        "category": "Trazos y Geometría",
                        "title": f"Filetes demasiado finos (< {minimum_line_width:.2f} pt)",
                        "message": f"Se detectan trazos de {effective_lw:.2f} pt en pág {page_num}; el perfil exige {minimum_line_width:.2f} pt. En plancha CTP o imprenta pueden romperse o no imprimirse.",
                        "can_autofix": True,
                    })
    if tracker.stack:
        raise ValueError('El PDF contiene bloques q/Q sin equilibrar.')


def check_spot(spot_name, is_overprinting, page_num, overprint_data, context="objeto"):
    if isinstance(spot_name, tuple):
        for name in spot_name:
            check_spot(name, is_overprinting, page_num, overprint_data, context)
        return
    if is_varnish_name(spot_name):
        if is_overprinting:
            overprint_data["varnish_overprint"] += 1
        else:
            overprint_data["varnish_knockout"] += 1
            overprint_data["incidents"].append({
                "page": page_num,
                "type": "VARNISH_KNOCKOUT",
                "severity": "ERROR",
                "category": "Sobreimpresión",
                "title": f"Barniz/Acabado '{spot_name}' en calado",
                "message": f"El barniz o capa técnica '{spot_name}' ({context}) no sobreimprime. ¡Borrará la impresión subyacente!"
            })
    elif is_pantone_name(spot_name):
        if is_overprinting:
            overprint_data["pantone_overprint"] += 1
            overprint_data["incidents"].append({
                "page": page_num,
                "type": "PANTONE_OVERPRINT",
                "severity": "WARNING",
                "category": "Sobreimpresión",
                "title": f"Color Pantone '{spot_name}' sobreimprimiendo",
                "message": f"El color directo '{spot_name}' ({context}) sobreimprime sobre tintas inferiores, lo que puede alterar su tono real."
            })
        else:
            overprint_data["pantone_knockout"] += 1


def is_color_white(color):
    """
    Checks if a fill color is white/neutral/empty.
    In prepress, a white background does not require physical bleed.
    """
    if color is None:
        return True
    if isinstance(color, (int, float)):
        return abs(color - 1.0) < 0.02
    if isinstance(color, (list, tuple)):
        if len(color) == 1:
            return abs(color[0] - 1.0) < 0.02
        elif len(color) == 3:
            return all(abs(c - 1.0) < 0.02 for c in color)
        elif len(color) == 4:
            return all(abs(c) < 0.02 for c in color)
    return False


def _page_user_unit(page) -> float:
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
    try:
        cb = page.cropbox if (page.cropbox.width > 0 and page.cropbox.height > 0) else page.mediabox
        cb_rot = cb * page.rotation_matrix
        if cb_rot.width > 0:
            ratio = float(page.rect.width / cb_rot.width)
            if math.isfinite(ratio) and ratio > 0:
                return ratio
    except Exception:
        pass
    return 1.0


def _unrot_to_rendered(rect, page, unit: float = None) -> fitz.Rect:
    """Transform a rect from unrotated CropBox-shifted visual coords into page.rect rendered coords."""
    if unit is None:
        unit = _page_user_unit(page)
    r = fitz.Rect(rect)
    if unit == 1.0:
        return r * page.rotation_matrix
    rot = fitz.Rect(r.x0 / unit, r.y0 / unit, r.x1 / unit, r.y1 / unit) * page.rotation_matrix
    return fitz.Rect(rot.x0 * unit, rot.y0 * unit, rot.x1 * unit, rot.y1 * unit)


def _page_trim_rects(page, raw_trim=None):
    """Return (trim_unrot, trim_rendered) aligned with PyMuPDF drawings/text and pixmap clip."""
    cb = page.cropbox if (page.cropbox.width > 0 and page.cropbox.height > 0) else page.mediabox
    if raw_trim is not None and raw_trim.width > 0 and raw_trim.height > 0:
        tb = raw_trim
    else:
        tb = page.trimbox if (page.trimbox.width > 0 and page.trimbox.height > 0) else page.mediabox
    unit = _page_user_unit(page)
    unscaled_unrot = fitz.Rect(tb.x0 - cb.x0, tb.y0 - cb.y0, tb.x1 - cb.x0, tb.y1 - cb.y0)
    trim_unrot = fitz.Rect(
        unscaled_unrot.x0 * unit,
        unscaled_unrot.y0 * unit,
        unscaled_unrot.x1 * unit,
        unscaled_unrot.y1 * unit,
    )
    unscaled_rot = unscaled_unrot * page.rotation_matrix
    trim_rendered = fitz.Rect(
        unscaled_rot.x0 * unit,
        unscaled_rot.y0 * unit,
        unscaled_rot.x1 * unit,
        unscaled_rot.y1 * unit,
    )
    return trim_unrot, trim_rendered


def check_trim_edges_ink(page, trim=None, dpi=72, threshold=250, margin_mm=1.5):
    """
    Renders a fast low-resolution preview of the page inside its TrimBox
    and inspects the perimeter strip (approx. 1.5 mm).
    Returns a dict with bools indicating whether actual printed ink (> 2% coverage / non-white)
    is present at each border ('top', 'bottom', 'left', 'right') in unrotated artwork coords.
    In prepress, a white background or margin does not require physical bleed (blanco intencionado).
    """
    try:
        unit = _page_user_unit(page)
        if trim is None or trim == page.trimbox or trim == page.mediabox:
            trim_unrot, trim_rendered = _page_trim_rects(page, raw_trim=trim)
        else:
            trim_unrot = fitz.Rect(trim)
            trim_rendered = _unrot_to_rendered(trim_unrot, page, unit)

        clip_pad_pt = 0.5 * 72.0 / 25.4
        padded_trim_ren = fitz.Rect(
            trim_rendered.x0 - clip_pad_pt,
            trim_rendered.y0 - clip_pad_pt,
            trim_rendered.x1 + clip_pad_pt,
            trim_rendered.y1 + clip_pad_pt,
        )
        clip_rect = padded_trim_ren & page.rect
        if clip_rect.is_empty or clip_rect.width <= 0 or clip_rect.height <= 0:
            return {'left': True, 'top': True, 'right': True, 'bottom': True}

        pix = page.get_pixmap(dpi=dpi, clip=clip_rect, alpha=False)
        pw, ph, n = pix.width, pix.height, pix.n
        if pw <= 0 or ph <= 0:
            return {'left': True, 'top': True, 'right': True, 'bottom': True}

        arr = np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(ph, pw, n)
        band_pt = max(1.0, margin_mm * 72.0 / 25.4)
        sx = pw / clip_rect.width
        sy = ph / clip_rect.height

        strips = {
            'top': fitz.Rect(trim_unrot.x0 - clip_pad_pt, trim_unrot.y0 - clip_pad_pt, trim_unrot.x1 + clip_pad_pt, min(trim_unrot.y1, trim_unrot.y0 + band_pt)),
            'bottom': fitz.Rect(trim_unrot.x0 - clip_pad_pt, max(trim_unrot.y0, trim_unrot.y1 - band_pt), trim_unrot.x1 + clip_pad_pt, trim_unrot.y1 + clip_pad_pt),
            'left': fitz.Rect(trim_unrot.x0 - clip_pad_pt, trim_unrot.y0 - clip_pad_pt, min(trim_unrot.x1, trim_unrot.x0 + band_pt), trim_unrot.y1 + clip_pad_pt),
            'right': fitz.Rect(max(trim_unrot.x0, trim_unrot.x1 - band_pt), trim_unrot.y0 - clip_pad_pt, trim_unrot.x1 + clip_pad_pt, trim_unrot.y1 + clip_pad_pt),
        }
        result = {}
        for edge, unrot_strip in strips.items():
            vis_strip = _unrot_to_rendered(unrot_strip, page, unit) & clip_rect
            if vis_strip.is_empty:
                result[edge] = False
                continue
            ix0 = max(0, min(pw - 1, int(math.floor((vis_strip.x0 - clip_rect.x0) * sx))))
            iy0 = max(0, min(ph - 1, int(math.floor((vis_strip.y0 - clip_rect.y0) * sy))))
            ix1 = max(ix0 + 1, min(pw, int(math.ceil((vis_strip.x1 - clip_rect.x0) * sx))))
            iy1 = max(iy0 + 1, min(ph, int(math.ceil((vis_strip.y1 - clip_rect.y0) * sy))))
            result[edge] = bool(arr[iy0:iy1, ix0:ix1, :].min() < threshold)
        return result
    except Exception:
        return {'left': True, 'top': True, 'right': True, 'bottom': True}


def detect_page_edge_elements(page, tol_pt=2.83, cached_image_rects=None, cached_drawings=None):
    """
    Detects whether a PDF page contains images or non-white vector fills/backgrounds
    that touch or extend beyond the TrimBox edges (a ras de página / bleeding).
    tol_pt = 2.83 pt corresponds to ~1 mm tolerance.
    Calculates extension (mm) beyond TrimBox on each touching edge.
    Verifies that printed ink actually reaches the TrimBox perimeter (excludes pure white margins).
    """
    trim, _ = _page_trim_rects(page)

    edge_elements = []

    # 1. Raster images
    if cached_image_rects is not None:
        image_rects = cached_image_rects
    else:
        image_rects = []
        for img in page.get_images(full=True):
            xref = img[0]
            for r in page.get_image_rects(xref):
                image_rects.append((xref, r))

    for xref, r in image_rects:
        if r.width < 5 or r.height < 5:
            continue
        in_y_span = (r.y1 > trim.y0 - tol_pt and r.y0 < trim.y1 + tol_pt)
        in_x_span = (r.x1 > trim.x0 - tol_pt and r.x0 < trim.x1 + tol_pt)
        touches_left = in_y_span and (r.x0 <= trim.x0 + tol_pt and r.x1 > trim.x0)
        touches_top = in_x_span and (r.y0 <= trim.y0 + tol_pt and r.y1 > trim.y0)
        touches_right = in_y_span and (r.x1 >= trim.x1 - tol_pt and r.x0 < trim.x1)
        touches_bottom = in_x_span and (r.y1 >= trim.y1 - tol_pt and r.y0 < trim.y1)
        if touches_left or touches_top or touches_right or touches_bottom:
            ext_l = (trim.x0 - r.x0) * 25.4 / 72.0 if touches_left else None
            ext_t = (trim.y0 - r.y0) * 25.4 / 72.0 if touches_top else None
            ext_r = (r.x1 - trim.x1) * 25.4 / 72.0 if touches_right else None
            ext_b = (r.y1 - trim.y1) * 25.4 / 72.0 if touches_bottom else None
            exts = [e for e in [ext_l, ext_t, ext_r, ext_b] if e is not None]
            min_ext = min(exts) if exts else 0.0
            edge_elements.append({
                "type": "image",
                "xref": xref,
                "rect": [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)],
                "min_ext": max(0.0, min_ext),
                "touches": {
                    "left": touches_left,
                    "top": touches_top,
                    "right": touches_right,
                    "bottom": touches_bottom
                },
                "exts": {
                    "left": ext_l,
                    "top": ext_t,
                    "right": ext_r,
                    "bottom": ext_b
                }
            })

    # 2. Vector drawings / fills / backgrounds
    if cached_drawings is not None:
        drawings = cached_drawings
    else:
        try:
            drawings = page.get_drawings()
        except Exception:
            drawings = []

    def _record_edge_rect(elem_type, color_val, r):
        outer_tol = 0.5
        in_y_span = (r.y1 > trim.y0 - tol_pt and r.y0 < trim.y1 + tol_pt)
        in_x_span = (r.x1 > trim.x0 - tol_pt and r.x0 < trim.x1 + tol_pt)
        touches_left = in_y_span and (r.x0 <= trim.x0 + tol_pt and r.x1 >= trim.x0 - outer_tol)
        touches_top = in_x_span and (r.y0 <= trim.y0 + tol_pt and r.y1 >= trim.y0 - outer_tol)
        touches_right = in_y_span and (r.x1 >= trim.x1 - tol_pt and r.x0 <= trim.x1 + outer_tol)
        touches_bottom = in_x_span and (r.y1 >= trim.y1 - tol_pt and r.y0 <= trim.y1 + outer_tol)
        if touches_left or touches_top or touches_right or touches_bottom:
            ext_l = (trim.x0 - r.x0) * 25.4 / 72.0 if touches_left else None
            ext_t = (trim.y0 - r.y0) * 25.4 / 72.0 if touches_top else None
            ext_r = (r.x1 - trim.x1) * 25.4 / 72.0 if touches_right else None
            ext_b = (r.y1 - trim.y1) * 25.4 / 72.0 if touches_bottom else None
            exts = [e for e in [ext_l, ext_t, ext_r, ext_b] if e is not None]
            min_ext = min(exts) if exts else 0.0
            edge_elements.append({
                "type": elem_type,
                "color": color_val,
                "rect": [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)],
                "min_ext": max(0.0, min_ext),
                "touches": {
                    "left": touches_left,
                    "top": touches_top,
                    "right": touches_right,
                    "bottom": touches_bottom
                },
                "exts": {
                    "left": ext_l,
                    "top": ext_t,
                    "right": ext_r,
                    "bottom": ext_b
                }
            })

    def _stroke_item_rect(item, half_w):
        kind = item[0]
        if kind == "re":
            ir = item[1]
            return fitz.Rect(ir.x0 - half_w, ir.y0 - half_w, ir.x1 + half_w, ir.y1 + half_w)
        pts = [p for p in item[1:] if hasattr(p, "x") and hasattr(p, "y")]
        if not pts:
            return None
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        return fitz.Rect(min(xs) - half_w, min(ys) - half_w, max(xs) + half_w, max(ys) + half_w)

    for d in drawings:
        fill_color = d.get("fill")
        if fill_color is not None and not is_color_white(fill_color):
            r = d.get("rect")
            if r and max(r.width, r.height) >= 5 and min(r.width, r.height) > 0:
                _record_edge_rect("vector_fill", fill_color, r)

        # Filetes y trazos no blancos cerca o sobre el TrimBox (excluyendo marcas puramente exteriores)
        stroke_color = d.get("color")
        raw_w = d.get("width")
        stroke_w = float(raw_w) if raw_w is not None else -1.0
        if stroke_color is not None and not is_color_white(stroke_color) and stroke_w >= 0.0:
            half_w = max(0.25, stroke_w / 2.0)
            for item in d.get("items") or ():
                sr = _stroke_item_rect(item, half_w)
                if sr is None or max(sr.width, sr.height) < 5:
                    continue
                if sr.x1 <= trim.x0 - tol_pt or sr.x0 >= trim.x1 + tol_pt or sr.y1 <= trim.y0 - tol_pt or sr.y0 >= trim.y1 + tol_pt:
                    continue
                _record_edge_rect("vector_stroke", stroke_color, sr)

    if not edge_elements:
        return []

    # 3. Verificación de tinta real en el perímetro de corte (excluye falsos positivos de márgenes blancos)
    edges_ink = check_trim_edges_ink(page, trim)
    verified_elements = []
    for elem in edge_elements:
        active_touches = {}
        active_exts = {}
        for edge in ('left', 'top', 'right', 'bottom'):
            if elem['touches'].get(edge) and edges_ink.get(edge):
                active_touches[edge] = True
                active_exts[edge] = elem['exts'].get(edge)
            else:
                active_touches[edge] = False
                active_exts[edge] = None
        if any(active_touches.values()):
            elem['touches'] = active_touches
            elem['exts'] = active_exts
            valid_exts = [e for e in active_exts.values() if e is not None]
            elem['min_ext'] = max(0.0, min(valid_exts)) if valid_exts else 0.0
            verified_elements.append(elem)

    return verified_elements


def _page_has_crop_marks(fitz_page, raw_boxes, cached_drawings=None):
    """Devuelve True si la página incluye pautas/marcas de corte visibles fuera del TrimBox."""
    media, trim, bleed, crop, unit = raw_boxes
    if not unit or not math.isfinite(unit) or unit <= 0:
        unit = 1.0
    if len(media) < 4 or len(trim) < 4 or len(bleed) < 4 or len(crop) < 4:
        return False
    # Sin TrimBox diferenciado del MediaBox no hay zona exterior formal para pautas.
    if not any(abs(trim[i] - media[i]) > 0.5 for i in range(4)):
        return False

    mm_factor = unit * 25.4 / 72.0
    trim_clear_mm = min(trim[0] - media[0], trim[1] - media[1], media[2] - trim[2], media[3] - trim[3]) * mm_factor
    crop_clear_mm = min(trim[0] - crop[0], trim[1] - crop[1], crop[2] - trim[2], crop[3] - trim[3]) * mm_factor
    if trim_clear_mm < 2.5 or crop_clear_mm < 2.5:
        return False

    has_bleed_box = any(abs(bleed[i] - trim[i]) > 0.5 for i in range(4))
    if has_bleed_box:
        bleed_slug_mm = min(bleed[0] - media[0], bleed[1] - media[1], media[2] - bleed[2], media[3] - bleed[3]) * mm_factor
        if bleed_slug_mm < 1.5:
            return False

    orig_rot = fitz_page.rotation
    aligned_marks = 0
    try:
        if orig_rot:
            fitz_page.set_rotation(0)
        tr = fitz.Rect(
            (trim[0] - crop[0]) * unit,
            (crop[3] - trim[3]) * unit,
            (trim[2] - crop[0]) * unit,
            (crop[3] - trim[1]) * unit,
        )
        drawings = cached_drawings if (cached_drawings is not None and not orig_rot) else fitz_page.get_drawings()
        for d in drawings:
            for item in d.get("items", ()):
                kind = item[0]
                if kind == "l":
                    a, b = item[1], item[2]
                    if abs(a.x - b.x) < 0.35 and abs(a.y - b.y) >= 2.0:
                        if abs(a.x - tr.x0) <= 0.8 or abs(a.x - tr.x1) <= 0.8:
                            if max(a.y, b.y) <= tr.y0 - 0.5 or min(a.y, b.y) >= tr.y1 + 0.5:
                                aligned_marks += 1
                    elif abs(a.y - b.y) < 0.35 and abs(a.x - b.x) >= 2.0:
                        if abs(a.y - tr.y0) <= 0.8 or abs(a.y - tr.y1) <= 0.8:
                            if max(a.x, b.x) <= tr.x0 - 0.5 or min(a.x, b.x) >= tr.x1 + 0.5:
                                aligned_marks += 1
                elif kind == "re":
                    r = item[1]
                    if r.width <= 1.5 and r.height >= 2.0:
                        cx = (r.x0 + r.x1) / 2.0
                        if abs(cx - tr.x0) <= 0.8 or abs(cx - tr.x1) <= 0.8:
                            if r.y1 <= tr.y0 - 0.5 or r.y0 >= tr.y1 + 0.5:
                                aligned_marks += 1
                    elif r.height <= 1.5 and r.width >= 2.0:
                        cy = (r.y0 + r.y1) / 2.0
                        if abs(cy - tr.y0) <= 0.8 or abs(cy - tr.y1) <= 0.8:
                            if r.x1 <= tr.x0 - 0.5 or r.x0 >= tr.x1 + 0.5:
                                aligned_marks += 1
                if aligned_marks >= 4:
                    return True
    except Exception:
        return False
    finally:
        if orig_rot:
            fitz_page.set_rotation(orig_rot)
    return aligned_marks >= 4


class IntelliPrintEngine:
    def __init__(self):
        self.spellchecker = PrepressSpellChecker()

    def run_preflight(self, pdf_path, profile_id="OFFSET_300", icc_choice="preserve", selected_icc=None):
        findings = []
        rules_evaluated = {}

        # 1. Target Profile Criteria (Dinámico desde profile_manager)
        try:
            from profile_manager import get_profile_by_id
            prof = get_profile_by_id(profile_id)
        except Exception:
            prof = {}

        target_dpi = prof.get("target_dpi", 300)
        req_family = prof.get("color_family", "CMYK")
        min_bleed_req_mm = prof.get("min_bleed_mm", 3.0)
        requires_bleed = min_bleed_req_mm > 0.5
        max_tac_limit = prof.get("max_tac", 300)
        min_hairline_threshold = prof.get("min_hairline_pt", 0.25)
        allow_spot_colors = prof.get("allow_spot_colors", True)
        require_fonts_embedded = prof.get("require_fonts_embedded", True)

        validate_pdf_resources(pdf_path)

        # Inspect original OutputIntent of uploaded PDF before applying any custom choices
        original_icc_info = detect_pdf_output_intent(pdf_path)

        # Apply ICC profile to PDF if user chose a custom profile from catalog/folder
        applied_icc_info = None
        if icc_choice == "custom_selection" and selected_icc:
            applied_icc_info = apply_icc_to_pdf(pdf_path, selected_icc)

        # Reject unreadable/encrypted input before opening it in MuPDF. QPDF
        # closes failed parser inputs, including on Windows.
        try:
            with pikepdf.open(pdf_path) as checked:
                if not len(checked.pages):
                    raise ValueError("El PDF no contiene paginas.")
                page_raw_boxes = [
                    (
                        list(map(float, p.mediabox)),
                        list(map(float, p.trimbox)),
                        list(map(float, p.bleedbox)),
                        list(map(float, p.cropbox)) if "/CropBox" in p else list(map(float, p.mediabox)),
                        float(p.obj.get("/UserUnit", 1.0)),
                    )
                    for p in checked.pages
                ]
        except Exception as exc:
            raise ValueError("No se pudo abrir un PDF valido y sin cifrado.") from exc

        # Open with PyMuPDF
        try:
            doc = fitz.open(pdf_path)
        except Exception as exc:
            raise ValueError("No se pudo abrir un documento PDF valido.") from exc
        try:
            if doc.needs_pass or not doc.is_pdf or len(doc) == 0:
                raise ValueError("El PDF debe contener paginas y poder abrirse sin contrasena.")

            page_count = len(doc)
            total_images = 0
            low_res_images = 0
            non_cmyk_images = 0

            # Pre-collect placed images once per page so bleed/edge inspection avoids slow repeated get_image_rects scans
            raw_page_images = [doc[p_idx].get_image_info(xrefs=True) for p_idx in range(page_count)]
            if any(img.get("xref", 0) == 0 for imgs in raw_page_images for img in imgs):
                try:
                    with pikepdf.open(pdf_path) as pike_img_doc:
                        raw_page_images = [
                            _filter_synthetic_transparency_images(imgs, pike_img_doc.pages[p_idx])
                            for p_idx, imgs in enumerate(raw_page_images)
                        ]
                except Exception:
                    pass
                finally:
                    release_pdf_memory()

            # Boxes, Bleed and Edge-content inspection (per page)
            pages_requiring_bleed = 0
            pages_failing_bleed = 0
            pages_missing_marks = 0
            min_detected_bleed = 999.0
            has_any_bleed_req = False

            for p_idx in range(page_count):
                page = doc[p_idx]
                trimbox = page.trimbox
                mediabox = page.mediabox
                bleedbox = page.bleedbox

                if trimbox.width <= 0 or trimbox.height <= 0:
                    trimbox = mediabox

                # Has explicit trim distinct from mediabox (e.g. crop marks or PDF/X trim)
                has_explicit_trim = (trimbox != mediabox and trimbox.width > 0 and trimbox.height > 0)
                # Has explicit bleedbox distinct from trimbox
                has_explicit_bleedbox = (bleedbox != trimbox and bleedbox.width > 0 and bleedbox.height > 0)

                # Box Bleed measurement (between TrimBox and BleedBox)
                raw_unit = page_raw_boxes[p_idx][4]
                box_unit = raw_unit if (raw_unit and math.isfinite(raw_unit) and raw_unit > 0) else 1.0
                if has_explicit_trim and has_explicit_bleedbox:
                    b_top = max(0.0, (trimbox.y0 - bleedbox.y0) * box_unit * 25.4 / 72.0)
                    b_bottom = max(0.0, (bleedbox.y1 - trimbox.y1) * box_unit * 25.4 / 72.0)
                    b_left = max(0.0, (trimbox.x0 - bleedbox.x0) * box_unit * 25.4 / 72.0)
                    b_right = max(0.0, (bleedbox.x1 - trimbox.x1) * box_unit * 25.4 / 72.0)
                    box_bleed_mm = round(min(b_top, b_bottom, b_left, b_right), 1)
                else:
                    box_bleed_mm = 0.0

                cached_img_rects = [
                    (img.get("xref", 0), fitz.Rect(img["bbox"]))
                    for img in raw_page_images[p_idx]
                    if img.get("bbox")
                ]
                try:
                    page_drawings = page.get_drawings()
                except Exception:
                    page_drawings = []
                edge_elements = detect_page_edge_elements(
                    page,
                    cached_image_rects=cached_img_rects,
                    cached_drawings=page_drawings,
                )
                page_needs_bleed = (len(edge_elements) > 0)

                if requires_bleed:
                    if not _page_has_crop_marks(
                        page,
                        page_raw_boxes[p_idx],
                        cached_drawings=page_drawings if not page.rotation else None,
                    ):
                        pages_missing_marks += 1
                        findings.append({
                            "page": p_idx + 1,
                            "rule_id": "PRINTER_MARKS_MISSING",
                            "severity": "ERROR",
                            "category": "Geometría",
                            "title": f"Faltan pautas de corte en pág {p_idx+1}",
                            "message": f"La página {p_idx+1} no incluye pautas/marcas de corte exteriores al TrimBox. En perfiles de impresión ({profile_id}) son obligatorias para guillotina y registro."
                        })

                    if page_needs_bleed:
                        has_any_bleed_req = True
                        pages_requiring_bleed += 1

                        # Check each edge of TrimBox where elements reach
                        left_exts = [e["exts"]["left"] for e in edge_elements if e["exts"]["left"] is not None]
                        top_exts = [e["exts"]["top"] for e in edge_elements if e["exts"]["top"] is not None]
                        right_exts = [e["exts"]["right"] for e in edge_elements if e["exts"]["right"] is not None]
                        bottom_exts = [e["exts"]["bottom"] for e in edge_elements if e["exts"]["bottom"] is not None]

                        edges_checked = []
                        if left_exts:   edges_checked.append(('izquierdo', max(left_exts)))
                        if top_exts:    edges_checked.append(('superior',  max(top_exts)))
                        if right_exts:  edges_checked.append(('derecho',   max(right_exts)))
                        if bottom_exts: edges_checked.append(('inferior',  max(bottom_exts)))

                        # 1. Structural check: does PDF define BleedBox and TrimBox?
                        if has_explicit_trim and not has_explicit_bleedbox:
                            pages_failing_bleed += 1
                            min_detected_bleed = min(min_detected_bleed, 0.0)
                            findings.append({
                                "page": p_idx + 1,
                                "rule_id": "BLEED_GEOMETRY_3MM",
                                "severity": "ERROR",
                                "category": "Geometría",
                                "title": f"Sangrado insuficiente en pág {p_idx+1} (0.0 mm)",
                                "message": f"La página {p_idx+1} contiene elementos al corte y marcas de corte, pero el PDF carece de BleedBox (0.0 mm configurados, se requieren 3.0 mm)."
                            })
                        elif not has_explicit_trim:
                            pages_failing_bleed += 1
                            min_detected_bleed = min(min_detected_bleed, 0.0)
                            findings.append({
                                "page": p_idx + 1,
                                "rule_id": "BLEED_GEOMETRY_3MM",
                                "severity": "ERROR",
                                "category": "Geometría",
                                "title": f"Sangrado insuficiente en pág {p_idx+1} (0.0 mm)",
                                "message": f"La página {p_idx+1} contiene elementos al corte pero el documento no define TrimBox ni sangrado exterior de 3.0 mm."
                            })
                        else:
                            # 2. Per-edge content artwork check
                            failing_edges = []
                            page_eff_bleed = box_bleed_mm
                            bleed_thresh = max(0.5, min_bleed_req_mm - 0.5)
                            for edge_name, max_ext in edges_checked:
                                eff = round(max(0.0, max_ext), 1)
                                page_eff_bleed = min(page_eff_bleed, eff)
                                if eff < bleed_thresh:
                                    failing_edges.append((edge_name, eff))

                            min_detected_bleed = min(min_detected_bleed, page_eff_bleed)

                            if failing_edges:
                                pages_failing_bleed += 1
                                desc = ', '.join([f'{name} ({ext} mm)' for name, ext in failing_edges])
                                findings.append({
                                    "page": p_idx + 1,
                                    "rule_id": "BLEED_GEOMETRY_3MM",
                                    "severity": "ERROR",
                                    "category": "Geometría",
                                    "title": f"Sangrado insuficiente en pág {p_idx+1} ({page_eff_bleed} mm en borde {failing_edges[0][0]})",
                                    "message": f"La página {p_idx+1} contiene elementos a ras de corte que no alcanzan los {min_bleed_req_mm:.1f} mm exigidos por el perfil en borde: {desc}."
                                })

            if requires_bleed:
                if pages_failing_bleed == 0 and has_any_bleed_req:
                    rules_evaluated["BLEED_GEOMETRY_3MM"] = "PASS"
                elif not has_any_bleed_req:
                    rules_evaluated["BLEED_GEOMETRY_3MM"] = "NOT_APPLICABLE"
                else:
                    rules_evaluated["BLEED_GEOMETRY_3MM"] = "FAIL"
                rules_evaluated["PRINTER_MARKS_MISSING"] = "PASS" if pages_missing_marks == 0 else "FAIL"
            else:
                rules_evaluated["PRINTER_MARKS_MISSING"] = "NOT_APPLICABLE"

            # Safety Margin to TrimBox cut lines (< 3.0 mm)
            if requires_bleed or req_family == "CMYK" or min_bleed_req_mm > 0:
                try:
                    from safety_margin_engine import inspect_safety_margins
                    safety_report = inspect_safety_margins(
                        pdf_path=pdf_path,
                        safety_margin_mm=min_bleed_req_mm if min_bleed_req_mm > 0 else 3.0,
                        critical_threshold_mm=1.5,
                        binding_mode="auto",
                    )
                    cut_infractions_count = 0
                    for page_data in safety_report.get("pages", []):
                        p_num = page_data.get("page_number", 1)
                        # Exclusivamente bordes de corte (no lomo de encuadernación)
                        cut_issues = [
                            iss for iss in page_data.get("issues", [])
                            if not iss.get("is_spine_edge")
                        ]
                        cut_infractions_count += len(cut_issues)
                        for iss in cut_issues[:8]:
                            dist_val = iss.get("distance_mm", 0.0)
                            side_name = iss.get("side", "corte")
                            side_es = {"top": "superior", "bottom": "inferior", "left": "izquierdo", "right": "derecho"}.get(side_name, side_name)
                            txt_val = iss.get("content", "").strip()
                            req_m = iss.get("required_mm", 3.0)
                            findings.append({
                                "page": p_num,
                                "rule_id": "SAFETY_MARGIN_TRIMBOX",
                                "severity": "WARNING",
                                "category": "Geometría",
                                "title": f"Texto próximo al corte de guillotina (< {req_m:.1f} mm)",
                                "message": f"Texto '{txt_val}' a solo {dist_val:.1f} mm del borde de corte {side_es} (pág {p_num}). Mínimo recomendado: {req_m:.1f} mm (riesgo de ser guillotinado).",
                                "bbox": iss.get("unrot_rect_pt") or iss.get("rect_pt"),
                                "side": side_name,
                                "distance_mm": dist_val,
                                "element_content": txt_val,
                                "required_mm": req_m,
                            })
                    rules_evaluated["SAFETY_MARGIN_TRIMBOX"] = "FAIL" if cut_infractions_count > 0 else "PASS"
                except Exception:
                    rules_evaluated["SAFETY_MARGIN_TRIMBOX"] = "NOT_VERIFIED"

            # Images & Resolution inspection
            images_inventory = []

            for p_idx in range(page_count):
                img_list = raw_page_images[p_idx]
                total_images += len(img_list)

                for i_idx, img in enumerate(img_list):
                    xref = img.get("xref", 0)
                    cs = img.get("colorspace", "Desconocido")
                    cs_name = str(img.get("cs-name") or cs).strip()
                    cs_upper = cs_name.upper()
                    width_px = img.get("width", 0)
                    height_px = img.get("height", 0)
                    dpi_x, dpi_y = 0, 0
                    effective_dpi = 0
                    placed_w_mm, placed_h_mm = 0.0, 0.0
                    matrix = fitz.Matrix(img["transform"])
                    # The transform maps the unit square to the painted image. Its
                    # axis lengths remain correct after rotation, reflection and shear.
                    placed_w_pt = math.hypot(matrix.a, matrix.b)
                    placed_h_pt = math.hypot(matrix.c, matrix.d)
                    measurable = (all(math.isfinite(v) for v in matrix)
                                  and placed_w_pt > 0 and placed_h_pt > 0
                                  and abs(matrix.a * matrix.d - matrix.b * matrix.c) > 1e-12
                                  and width_px > 0 and height_px > 0)
                    if measurable:
                        dpi_x = width_px * 72.0 / placed_w_pt
                        dpi_y = height_px * 72.0 / placed_h_pt
                        minimum_dpi = min(dpi_x, dpi_y)
                        effective_dpi = (math.floor(minimum_dpi + 1e-6) if minimum_dpi >= 1
                                         else round(minimum_dpi, 3))
                        placed_w_mm = round(placed_w_pt * 25.4 / 72.0, 1)
                        placed_h_mm = round(placed_h_pt * 25.4 / 72.0, 1)
                    # Color check for images (inspect cs-name first so Indexed(2,DeviceRGB)/Indexed(162,DeviceCMYK) are accurate)
                    is_cmyk = (cs == 4 or "DEVICECMYK" in cs_upper or ("CMYK" in cs_upper and "DEVICERGB" not in cs_upper))
                    is_rgb = (not is_cmyk) and (cs == 3 or "DEVICERGB" in cs_upper or "RGB" in cs_upper)
                    is_gray = (not is_cmyk and not is_rgb) and (cs == 1 or "GRAY" in cs_upper or "GRIS" in cs_upper)

                    CS_NAMES = {1: "Escala de grises", 2: "Calcomp", 3: "RGB", 4: "CMYK"}
                    cs_label = CS_NAMES.get(cs, str(cs)) if isinstance(cs, int) else str(cs)
                    if is_cmyk:
                        cs_label = "CMYK"
                    elif is_rgb:
                        cs_label = "RGB"
                    elif is_gray:
                        cs_label = "Escala de grises"

                    bbox = list(img.get("bbox", ()))
                    if len(bbox) != 4 or not all(math.isfinite(v) for v in bbox):
                        bbox = None
                    image_details = {
                        "image_index": i_idx + 1,
                        "effective_dpi": effective_dpi,
                        "target_dpi": target_dpi,
                        "colorspace": cs_label,
                        "width_px": width_px,
                        "height_px": height_px,
                        "placed_mm": f"{placed_w_mm} × {placed_h_mm} mm" if placed_w_mm > 0 else "N/D",
                        "bbox": bbox,
                        "xref": xref,
                    }
                    if not measurable:
                        findings.append({
                            "page": p_idx + 1, "rule_id": "PRINT_IMAGE_EFFECTIVE_PPI",
                            **image_details,
                            "severity": "WARNING", "category": "Imágenes",
                            "title": "Resolución de imagen no verificable",
                            "message": f"No se pudo medir la colocación {i_idx + 1} de la página {p_idx + 1}. Revísala antes de imprimir."
                        })

                    dpi_desc = f"{effective_dpi} ppp" if effective_dpi > 0 else "Resolución N/D"

                    # Check Resolution
                    if measurable and min(dpi_x, dpi_y) < target_dpi - 1e-6:
                        low_res_images += 1
                        findings.append({
                            "page": p_idx + 1,
                            "rule_id": "PRINT_IMAGE_EFFECTIVE_PPI",
                            **image_details,
                            "severity": "ERROR" if (requires_bleed and effective_dpi < 150) else "WARNING",
                            "category": "Imágenes",
                            "title": f"Resolución insuficiente ({effective_dpi} ppp · {cs_label})",
                            "message": f"Imagen {i_idx+1} en pág {p_idx+1}: espacio {cs_label}, resolución efectiva de {effective_dpi} ppp ({width_px} × {height_px} px, tamaño colocado: {placed_w_mm} × {placed_h_mm} mm). El perfil {profile_id} exige un mínimo de {target_dpi} ppp."
                        })

                    # Color mode warning for images (e.g. RGB in Offset/Digital, or CMYK in Web/Screen)
                    if req_family == "CMYK" and not is_cmyk and not is_gray:
                        non_cmyk_images += 1
                        findings.append({
                            "page": p_idx + 1,
                            "rule_id": "SOURCE_COLOR_DIAGNOSTIC",
                            **image_details,
                            "severity": "WARNING",
                            "category": "Color",
                            "title": f"Imagen en modo {cs_label} · {dpi_desc} (requiere CMYK)",
                            "message": f"Imagen {i_idx+1} en pág {p_idx+1}: espacio de color {cs_label}, resolución efectiva {dpi_desc} ({width_px} × {height_px} px, tamaño colocado: {placed_w_mm} × {placed_h_mm} mm). El perfil {profile_id} exige imágenes CMYK. Se admite conversión gestionada pero debe verificarse su apariencia en destino."
                        })
                    elif req_family == "RGB" and is_cmyk:
                        findings.append({
                            "page": p_idx + 1,
                            "rule_id": "SOURCE_COLOR_DIAGNOSTIC",
                            **image_details,
                            "severity": "WARNING",
                            "category": "Color",
                            "title": f"Imagen en modo CMYK · {dpi_desc} (se recomienda sRGB)",
                            "message": f"Imagen {i_idx+1} en pág {p_idx+1}: espacio de color CMYK. El perfil {profile_id} está optimizado para web y pantallas (sRGB); se recomienda sRGB para evitar colores apagados en navegadores y dispositivos móviles."
                        })

                    # Register full image inventory entry
                    images_inventory.append({
                        "page": p_idx + 1,
                        "index": i_idx + 1,
                        "xref": xref,
                        "colorspace": cs_label,
                        "effective_dpi": effective_dpi,
                        "dpi_x": round(dpi_x, 1),
                        "dpi_y": round(dpi_y, 1),
                        "transform": list(matrix),
                        "bbox": bbox,
                        "width_px": width_px,
                        "height_px": height_px,
                        "placed_mm": f"{placed_w_mm} × {placed_h_mm} mm" if placed_w_mm > 0 else "N/D",
                        "is_cmyk": is_cmyk,
                        "is_rgb": is_rgb,
                        "is_gray": is_gray
                    })

            # Font Embedding Inspection
            fonts_found = []
            for p_idx in range(page_count):
                page = doc[p_idx]
                for f in page.get_fonts():
                    font_name = f[3]
                    is_embedded = (f[1] not in ("", "n/a", None))
                    fonts_found.append({"name": font_name, "embedded": is_embedded, "page": p_idx + 1})
                    if require_fonts_embedded and not is_embedded:
                        findings.append({
                            "page": p_idx + 1,
                            "rule_id": "USED_FONTS_EMBEDDED",
                            "severity": "ERROR",
                            "category": "Tipografías",
                            "title": f"Fuente no incrustada: {font_name}",
                            "message": f"La fuente '{font_name}' no está incrustada en el PDF. Puede sustituirse o corromperse al imprimir."
                        })

            # Run Spellchecker and release MuPDF document before opening pikepdf / measuring TAC
            spell_suggestions = self.spellchecker.check_pdf_text(doc)
        finally:
            doc.close()
        release_pdf_memory()

        # OutputIntent & Document Color
        output_intent_info = {"has_output_intent": False, "identifier": "No declarado"}
        overprint_data = {
            "black_100_overprint": 0,
            "black_100_knockout": 0,
            "dark_80_overprint": 0,
            "dark_80_knockout": 0,
            "black_text_overprint": 0,
            "black_text_knockout": 0,
            "white_overprint": 0,
            "rich_black_small_text": 0,
            "varnish_overprint": 0,
            "varnish_knockout": 0,
            "pantone_overprint": 0,
            "pantone_knockout": 0,
            "min_hairline_threshold": min_hairline_threshold,
            "hairlines_count": 0,
            "rgb_text_ops": 0,
            "rgb_black_text_ops": 0,
            "rgb_vector_ops": 0,
            "incidents": []
        }

        spot_colors_detected = []
        graphics_verified = True
        try:
            with pikepdf.open(pdf_path) as pike_doc:
                output_intent_info = detect_pdf_output_intent(pike_doc)
                spot_colors_detected = extract_pdf_spot_colors(pike_doc)
                for p_idx, p_page in enumerate(pike_doc.pages, 1):
                    before_ko = overprint_data["black_100_knockout"]
                    cmds = list(pikepdf.parse_content_stream(p_page))
                    scan_content_stream(cmds, p_page.resources, p_idx, overprint_data,
                                        new_graphics_state(p_page))
                    del cmds
                    page_ko = overprint_data["black_100_knockout"] - before_ko
                    if page_ko > 0:
                        inked_ko = _count_knockout_texts_on_ink(
                            pike_doc, p_page, pdf_path=pdf_path, page_index=p_idx - 1
                        )
                        if inked_ko < page_ko:
                            suppressed = page_ko - inked_ko
                            overprint_data["black_text_knockout"] = max(0, overprint_data["black_text_knockout"] - suppressed)
                            overprint_data["black_100_knockout"] = max(0, overprint_data["black_100_knockout"] - suppressed)
                            if inked_ko == 0:
                                overprint_data["incidents"] = [
                                    inc for inc in overprint_data["incidents"]
                                    if not (inc.get("page") == p_idx and inc.get("type") in ("BLACK_TEXT_KNOCKOUT_100", "BLACK_TEXT_KNOCKOUT"))
                                ]
        except Exception as exc:
            graphics_verified = False
            findings.append({"page": 1, "rule_id": "GRAPHICS_NOT_VERIFIED", "severity": "ERROR",
                             "category": "PDF", "title": "Comprobación gráfica incompleta",
                             "message": str(exc)})
        finally:
            release_pdf_memory()

        if not allow_spot_colors:
            for spot in spot_colors_detected:
                findings.append({"page": 1, "rule_id": "SPOT_COLOR_NOT_ALLOWED", "severity": "ERROR",
                                 "category": "Color", "title": "Tinta plana no admitida por el perfil",
                                 "message": f"El perfil {profile_id} no permite la tinta {spot['name']}."})

        tac_measurement = {"measured": False, "not_applicable": req_family != "CMYK"}
        if req_family == "CMYK":
            try:
                from tac_limiter import measure_pdf_tac
                tac_measurement = measure_pdf_tac(pdf_path)
                if tac_measurement["peak_percent"] > max_tac_limit + 0.5:
                    findings.append({"page": 1, "rule_id": "MAX_INK_COVERAGE", "severity": "ERROR",
                                     "category": "Color", "title": "Cobertura total de tinta superior al perfil",
                                     "message": f"TAC estimado {tac_measurement['peak_percent']:.1f} %, limite {max_tac_limit} %. Verificar en el RIP de produccion."})
            except Exception:
                findings.append({"page": 1, "rule_id": "TAC_NOT_MEASURED", "severity": "WARNING",
                                 "category": "Color", "title": "TAC no medido",
                                 "message": "No se pudo estimar la cobertura. Requiere verificacion en el RIP."})
            finally:
                release_pdf_memory()

        # Check Output Intent / embedded ICC requirements
        if req_family == "CMYK":
            if not output_intent_info.get("icc_valid", False):
                findings.append({
                    "page": 1,
                    "rule_id": "DOCUMENT_OUTPUT_ICC",
                    "severity": "ERROR",
                    "category": "Color",
                    "title": "ICC de salida CMYK ausente o no detectado",
                    "message": f"El perfil {profile_id} exige un OutputIntent documental CMYK válido incrustado."
                })
            elif output_intent_info.get("detected_family") != "CMYK":
                found_fam = output_intent_info.get("detected_family", "Desconocido")
                found_name = output_intent_info.get("profile_name") or found_fam
                findings.append({
                    "page": 1,
                    "rule_id": "DOCUMENT_OUTPUT_ICC",
                    "severity": "ERROR",
                    "category": "Color",
                    "title": f"Perfil incompatible: el PDF usa {found_fam} ({found_name})",
                    "message": f"El PDF contiene el perfil '{found_name}' ({found_fam}), pero el perfil {profile_id} exige salida CMYK."
                })
            elif output_intent_info.get("icc_source") == "iccbased" or not output_intent_info.get("has_output_intent", False):
                found_name = output_intent_info.get("profile_name") or "CMYK"
                findings.append({
                    "page": 1,
                    "rule_id": "DOCUMENT_OUTPUT_ICC",
                    "severity": "WARNING",
                    "category": "Color",
                    "title": f"Perfil CMYK detectado en contenido ({found_name}) sin OutputIntent PDF/X",
                    "message": f"El PDF incrusta el perfil CMYK '{found_name}' en recursos (/ICCBased), pero carece de diccionario OutputIntent PDF/X en el catálogo."
                })
        elif req_family == "RGB":
            if not output_intent_info.get("icc_valid", False):
                findings.append({
                    "page": 1,
                    "rule_id": "DOCUMENT_OUTPUT_ICC",
                    "severity": "WARNING",
                    "category": "Color",
                    "title": "ICC de salida RGB ausente",
                    "message": "Se recomienda declarar un perfil sRGB para garantizar reproducción uniforme en pantalla."
                })
            elif output_intent_info.get("detected_family") != "RGB":
                found_fam = output_intent_info.get("detected_family", "Desconocido")
                found_name = output_intent_info.get("profile_name") or found_fam
                findings.append({
                    "page": 1,
                    "rule_id": "DOCUMENT_OUTPUT_ICC",
                    "severity": "WARNING",
                    "category": "Color",
                    "title": f"Perfil documental {found_fam} en lugar de sRGB ({found_name})",
                    "message": f"El documento declara '{found_name}' ({found_fam}); para visualización en pantalla se recomienda sRGB."
                })

        # Merge overprint & geometry incidents
        for inc in overprint_data["incidents"]:
            finding_dict = {
                "page": inc["page"],
                "rule_id": inc["type"],
                "severity": inc["severity"],
                "category": inc["category"],
                "title": inc["title"],
                "message": inc["message"]
            }
            if inc.get("can_autofix"):
                finding_dict["can_autofix"] = True
            findings.append(finding_dict)

        rules_evaluated["HAIRLINE_DETECTED"] = (
            "FAIL" if overprint_data["hairlines_count"] else
            "PASS" if graphics_verified else "NOT_VERIFIED")

        # Compute Technical Result
        has_errors = any(f["severity"] == "ERROR" for f in findings)
        has_warnings = any(f["severity"] == "WARNING" for f in findings)
        
        if has_errors:
            tech_status = "FAIL"
            tech_label = "NO CUMPLE"
        elif has_warnings:
            tech_status = "PASS_WITH_WARNINGS"
            tech_label = "CUMPLE CON AVISOS"
        else:
            tech_status = "PASS"
            tech_label = "CUMPLE"

        content_status = "PENDING_REVIEW" if spell_suggestions else "RESOLVED"
        content_label = f"Revisión editorial pendiente ({len(spell_suggestions)} sugerencias)" if spell_suggestions else "Sin erratas detectadas"

        bleed_status = "NOT_REQUIRED" if pages_requiring_bleed == 0 else ("PASS" if pages_failing_bleed == 0 else "FAIL")
        if pages_requiring_bleed == 0:
            bleed_note = "No requerida (márgenes blancos, sin elementos al corte)"
            detected_bleed_val = 0.0
        elif pages_failing_bleed == 0:
            detected_bleed_val = round(min_detected_bleed if min_detected_bleed < 990 else 3.0, 1)
            bleed_note = f"{pages_requiring_bleed} pág(s) con elementos al corte: {detected_bleed_val} mm OK"
        else:
            detected_bleed_val = round(min_detected_bleed if min_detected_bleed < 990 else 0.0, 1)
            bleed_note = f"{pages_failing_bleed} pág(s) con elementos al corte sin 3 mm de sangre ({detected_bleed_val} mm)"

        return {
            "job_summary": {
                "profile_id": profile_id,
                "required_color_family": req_family,
                "rules_evaluated": rules_evaluated,
                "target_dpi": target_dpi,
                "min_bleed_req_mm": min_bleed_req_mm,
                "max_tac_limit": max_tac_limit,
                "tac_measurement": tac_measurement,
                "min_hairline_threshold": min_hairline_threshold,
                "pages": page_count,
                "total_images": total_images,
                "low_res_images": low_res_images,
                "non_cmyk_images": non_cmyk_images,
                "images_inventory": images_inventory,
                "fonts_count": len(fonts_found),
                "bleed_detected_mm": detected_bleed_val,
                "pages_requiring_bleed": pages_requiring_bleed,
                "pages_failing_bleed": pages_failing_bleed,
                "pages_missing_marks": pages_missing_marks,
                "printer_marks_status": "NOT_REQUIRED" if not requires_bleed else ("PASS" if pages_missing_marks == 0 else "FAIL"),
                "bleed_status": bleed_status,
                "bleed_note": bleed_note,
                "original_icc_detected": original_icc_info,
                "icc_detected": output_intent_info,
                "icc_choice_applied": icc_choice,
                "selected_icc": selected_icc,
                "spot_colors": spot_colors_detected,
                "overprint_stats": {
                    "black_100_overprint": overprint_data.get("black_100_overprint", 0),
                    "black_100_knockout": overprint_data.get("black_100_knockout", 0),
                    "dark_80_overprint": overprint_data.get("dark_80_overprint", 0),
                    "dark_80_knockout": overprint_data.get("dark_80_knockout", 0),
                    "black_text_overprint": overprint_data["black_text_overprint"],
                    "black_text_knockout": overprint_data["black_text_knockout"],
                    "white_overprint": overprint_data.get("white_overprint", 0),
                    "rich_black_small_text": overprint_data.get("rich_black_small_text", 0),
                    "varnish_overprint": overprint_data["varnish_overprint"],
                    "varnish_knockout": overprint_data["varnish_knockout"],
                    "pantone_overprint": overprint_data["pantone_overprint"],
                    "pantone_knockout": overprint_data["pantone_knockout"]
                },
                "rgb_vector_stats": {
                    "rgb_text_ops": overprint_data.get("rgb_text_ops", 0),
                    "rgb_black_text_ops": overprint_data.get("rgb_black_text_ops", 0),
                    "rgb_vector_ops": overprint_data.get("rgb_vector_ops", 0),
                }
            },
            "triple_result": {
                "technical": {
                    "status": tech_status,
                    "label": tech_label,
                    "errors_count": sum(1 for f in findings if f["severity"] == "ERROR"),
                    "warnings_count": sum(1 for f in findings if f["severity"] == "WARNING")
                },
                "content": {
                    "status": content_status,
                    "label": content_label,
                    "suggestions_count": len(spell_suggestions)
                },
                "release": {
                    "status": "PENDING_AUTHORIZATION",
                    "label": "Pendiente de visto bueno del operario"
                }
            },
            "findings": findings,
            "spell_suggestions": spell_suggestions
        }

