import pymupdf as fitz
import pikepdf
import sys
import os
import re
import math
from decimal import Decimal

VARNISH_KEYWORDS = ['barniz', 'varnish', 'laca', 'lacquer', 'uv', 'gloss', 'brillo', 'mate', 'matt', 'acabado', 'dieline', 'troquel', 'stamping']

def is_varnish_name(name):
    clean = re.sub(r'[^a-zA-Z0-9]', '', str(name)).lower()
    return any(k in clean for k in VARNISH_KEYWORDS)

def is_pantone_name(name):
    clean = re.sub(r'[^a-zA-Z0-9]', '', str(name)).lower()
    return 'pantone' in clean or 'pms' in clean

def resolve_cs(cs_ref, resources):
    if isinstance(cs_ref, pikepdf.Name):
        cs_str = str(cs_ref).lstrip('/')
        if resources and '/ColorSpace' in resources and cs_ref in resources['/ColorSpace']:
            return resolve_cs(resources['/ColorSpace'][cs_ref], resources)
        return (cs_str, None)
    elif isinstance(cs_ref, pikepdf.Array) and len(cs_ref) > 0:
        cs_type = str(cs_ref[0]).lstrip('/')
        if cs_type == 'Indexed' and len(cs_ref) > 1:
            return resolve_cs(cs_ref[1], resources)
        if cs_type == 'Separation' and len(cs_ref) > 1:
            spot_name = str(cs_ref[1]).lstrip('/')
            if spot_name in ('All', 'None'):
                return (cs_type, None)
            return (cs_type, spot_name)
        if cs_type == 'DeviceN' and len(cs_ref) > 1:
            names_obj = cs_ref[1]
            if isinstance(names_obj, pikepdf.Array):
                spot_names = [
                    str(n).lstrip('/')
                    for n in names_obj
                    if str(n).lstrip('/') not in ('Cyan', 'Magenta', 'Yellow', 'Black', 'All', 'None')
                ]
                return (cs_type, ', '.join(spot_names) if spot_names else None)
            spot_name = str(names_obj).lstrip('/')
            if spot_name in ('Cyan', 'Magenta', 'Yellow', 'Black', 'All', 'None'):
                return (cs_type, None)
            return (cs_type, spot_name)
        return (cs_type, None)
    return (str(cs_ref), None)

def scan_content_stream(commands, resources, page_num, results):
    ext_gstates = {}
    if resources and '/ExtGState' in resources:
        for k, v in resources['/ExtGState'].items():
            ext_gstates[k] = v

    xobjects = {}
    if resources and '/XObject' in resources:
        for k, v in resources['/XObject'].items():
            xobjects[k] = v

    state_stack = []
    state = {
        'op': False,
        'OP': False,
        'OPM': 0,
        'fill_cs': ('DeviceGray', None),
        'stroke_cs': ('DeviceGray', None),
        'fill_color': (0,),
        'stroke_color': (0,),
        'text_render_mode': 0
    }

    for operands, operator in commands:
        op_str = str(operator)

        if op_str == 'q':
            state_stack.append(dict(state))
        elif op_str == 'Q':
            if state_stack:
                state = state_stack.pop()
        elif op_str == 'gs':
            if operands and operands[0] in ext_gstates:
                gs_dict = ext_gstates[operands[0]]
                if '/op' in gs_dict:
                    state['op'] = bool(gs_dict['/op'])
                if '/OP' in gs_dict:
                    state['OP'] = bool(gs_dict['/OP'])
                if '/OPM' in gs_dict:
                    state['OPM'] = int(gs_dict['/OPM'])
        elif op_str == 'Tr':
            if operands:
                try:
                    state['text_render_mode'] = int(operands[0])
                except Exception:
                    pass
        elif op_str == 'g':
            state['fill_cs'] = ('DeviceGray', None)
            state['fill_color'] = tuple(float(x) for x in operands)
        elif op_str == 'G':
            state['stroke_cs'] = ('DeviceGray', None)
            state['stroke_color'] = tuple(float(x) for x in operands)
        elif op_str == 'k':
            state['fill_cs'] = ('DeviceCMYK', None)
            state['fill_color'] = tuple(float(x) for x in operands)
        elif op_str == 'K':
            state['stroke_cs'] = ('DeviceCMYK', None)
            state['stroke_color'] = tuple(float(x) for x in operands)
        elif op_str == 'rg':
            state['fill_cs'] = ('DeviceRGB', None)
            state['fill_color'] = tuple(float(x) for x in operands)
        elif op_str == 'RG':
            state['stroke_cs'] = ('DeviceRGB', None)
            state['stroke_color'] = tuple(float(x) for x in operands)
        elif op_str == 'cs':
            if operands:
                state['fill_cs'] = resolve_cs(operands[0], resources)
        elif op_str == 'CS':
            if operands:
                state['stroke_cs'] = resolve_cs(operands[0], resources)
        elif op_str in ['sc', 'scn']:
            state['fill_color'] = tuple(float(x) for x in operands if isinstance(x, (int, float, Decimal)))
        elif op_str in ['SC', 'SCN']:
            state['stroke_color'] = tuple(float(x) for x in operands if isinstance(x, (int, float, Decimal)))
        elif op_str == 'Do':
            if operands and operands[0] in xobjects:
                xobj = xobjects[operands[0]]
                if isinstance(xobj, pikepdf.Stream) and xobj.get('/Subtype') == '/Form':
                    sub_resources = xobj.get('/Resources', resources)
                    try:
                        sub_cmds = list(pikepdf.parse_content_stream(xobj))
                        scan_content_stream(sub_cmds, sub_resources, page_num, results)
                    except Exception:
                        pass

        # Text operations (Tj, TJ, ', ")
        elif op_str in ['Tj', "'", '"', 'TJ']:
            mode = state['text_render_mode']
            is_fill = (mode in [0, 2])
            is_stroke = (mode in [1, 2])

            is_pure_black = False
            cs_type, spot_name = state['fill_cs']
            if cs_type == 'DeviceGray' and len(state['fill_color']) >= 1:
                if abs(state['fill_color'][0]) < 0.01:
                    is_pure_black = True
            elif cs_type == 'DeviceCMYK' and len(state['fill_color']) >= 4:
                c, m, y, k = state['fill_color'][:4]
                if c < 0.01 and m < 0.01 and y < 0.01 and k >= 0.99:
                    is_pure_black = True

            if is_pure_black and is_fill:
                if state['op']:
                    results["black_text_overprint"] += 1
                else:
                    results["black_text_knockout"] += 1
                    msg = f"Pág {page_num}: Texto negro 100% en calado (knockout). Debe sobreimprimir para evitar desajuste de registro."
                    if msg not in results["warnings_details"]:
                        results["warnings_details"].append(msg)

            if spot_name:
                check_spot_ink(spot_name, state['op'] if is_fill else state['OP'], page_num, results, context="texto")

        # Vector fill operations
        elif op_str in ['f', 'F', 'f*', 'b', 'b*', 'B', 'B*']:
            cs_type, spot_name = state['fill_cs']
            if spot_name:
                check_spot_ink(spot_name, state['op'], page_num, results, context="relleno")

        # Vector stroke operations
        elif op_str in ['s', 'S', 'b', 'b*', 'B', 'B*']:
            cs_type, spot_name = state['stroke_cs']
            if spot_name:
                check_spot_ink(spot_name, state['OP'], page_num, results, context="trazo")

def check_spot_ink(spot_name, is_overprinting, page_num, results, context="objeto"):
    if is_varnish_name(spot_name):
        if is_overprinting:
            results["varnish_overprint"] += 1
        else:
            results["varnish_knockout"] += 1
            msg = f"Pág {page_num}: Barniz/Acabado '{spot_name}' ({context}) en CALADO (knockout). ¡Debe sobreimprimir siempre!"
            if msg not in results["errors_details"]:
                results["errors_details"].append(msg)
    elif is_pantone_name(spot_name):
        if is_overprinting:
            results["pantone_overprint"] += 1
            msg = f"Pág {page_num}: Pantone '{spot_name}' ({context}) con SOBREIMPRESIÓN activada. No debe sobreimprimir salvo indicación expresa."
            if msg not in results["warnings_details"]:
                results["warnings_details"].append(msg)
        else:
            results["pantone_knockout"] += 1
    else:
        if is_overprinting:
            results["other_spot_overprint"] += 1
        else:
            results["other_spot_knockout"] += 1

def is_color_white(color):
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


def _unrot_to_rendered(rect, page, unit: float = None):
    if unit is None:
        unit = _page_user_unit(page)
    r = fitz.Rect(rect)
    if unit == 1.0:
        return r * page.rotation_matrix
    rot = fitz.Rect(r.x0 / unit, r.y0 / unit, r.x1 / unit, r.y1 / unit) * page.rotation_matrix
    return fitz.Rect(rot.x0 * unit, rot.y0 * unit, rot.x1 * unit, rot.y1 * unit)


def _page_trim_rects(page, raw_trim=None):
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


def check_trim_edges_ink(page, trim=None, dpi=72, threshold=246, margin_mm=1.5):
    try:
        unit = _page_user_unit(page)
        if trim is None or trim == page.trimbox or trim == page.mediabox:
            trim_unrot, trim_rendered = _page_trim_rects(page, raw_trim=trim)
        else:
            trim_unrot = fitz.Rect(trim)
            trim_rendered = _unrot_to_rendered(trim_unrot, page, unit)

        clip_rect = trim_rendered & page.rect
        if clip_rect.is_empty or clip_rect.width <= 0 or clip_rect.height <= 0:
            return {'left': True, 'top': True, 'right': True, 'bottom': True}

        pix = page.get_pixmap(dpi=dpi, clip=clip_rect, alpha=False)
        pw, ph, n = pix.width, pix.height, pix.n
        if pw <= 0 or ph <= 0:
            return {'left': True, 'top': True, 'right': True, 'bottom': True}

        samples = pix.samples
        stride = pw * n
        band_pt = max(1.0, margin_mm * 72.0 / 25.4)
        sx = pw / clip_rect.width
        sy = ph / clip_rect.height

        strips = {
            'top': fitz.Rect(trim_unrot.x0, trim_unrot.y0, trim_unrot.x1, min(trim_unrot.y1, trim_unrot.y0 + band_pt)),
            'bottom': fitz.Rect(trim_unrot.x0, max(trim_unrot.y0, trim_unrot.y1 - band_pt), trim_unrot.x1, trim_unrot.y1),
            'left': fitz.Rect(trim_unrot.x0, trim_unrot.y0, min(trim_unrot.x1, trim_unrot.x0 + band_pt), trim_unrot.y1),
            'right': fitz.Rect(max(trim_unrot.x0, trim_unrot.x1 - band_pt), trim_unrot.y0, trim_unrot.x1, trim_unrot.y1),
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
            has_ink = False
            x0_b, x1_b = ix0 * n, ix1 * n
            for y in range(iy0, iy1):
                row_start = y * stride
                if min(samples[row_start + x0_b : row_start + x1_b]) < threshold:
                    has_ink = True
                    break
            result[edge] = has_ink
        return result
    except Exception:
        return {'left': True, 'top': True, 'right': True, 'bottom': True}


def detect_page_edge_elements(page, tol_pt=2.83):
    trim, _ = _page_trim_rects(page)

    edge_elements = []
    # 1. Imágenes ráster
    for img in page.get_images(full=True):
        xref = img[0]
        for r in page.get_image_rects(xref):
            if r.width < 5 or r.height < 5:
                continue
            touches_left = (r.x0 <= trim.x0 + tol_pt and r.x1 > trim.x0)
            touches_top = (r.y0 <= trim.y0 + tol_pt and r.y1 > trim.y0)
            touches_right = (r.x1 >= trim.x1 - tol_pt and r.x0 < trim.x1)
            touches_bottom = (r.y1 >= trim.y1 - tol_pt and r.y0 < trim.y1)
            if touches_left or touches_top or touches_right or touches_bottom:
                edge_elements.append({
                    "type": "image",
                    "rect": [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)],
                    "touches": {
                        "left": touches_left,
                        "top": touches_top,
                        "right": touches_right,
                        "bottom": touches_bottom
                    }
                })

    # 2. Fondos / vectores con relleno
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []

    for d in drawings:
        fill_color = d.get("fill")
        if fill_color is None or is_color_white(fill_color):
            continue
        r = d.get("rect")
        if not r or r.width < 5 or r.height < 5:
            continue
        touches_left = (r.x0 <= trim.x0 + tol_pt and r.x1 > trim.x0)
        touches_top = (r.y0 <= trim.y0 + tol_pt and r.y1 > trim.y0)
        touches_right = (r.x1 >= trim.x1 - tol_pt and r.x0 < trim.x1)
        touches_bottom = (r.y1 >= trim.y1 - tol_pt and r.y0 < trim.y1)
        if touches_left or touches_top or touches_right or touches_bottom:
            edge_elements.append({
                "type": "vector_fill",
                "rect": [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)],
                "touches": {
                    "left": touches_left,
                    "top": touches_top,
                    "right": touches_right,
                    "bottom": touches_bottom
                }
            })

    if not edge_elements:
        return []

    edges_ink = check_trim_edges_ink(page, trim)
    verified = []
    for elem in edge_elements:
        touches = elem.get("touches", {})
        active = {k: v for k, v in touches.items() if v and edges_ink.get(k)}
        if any(active.values()):
            elem["touches"] = active
            verified.append(elem)

    return verified

def check_pdf(file_path, target_dpi=300):
    if not os.path.exists(file_path):
        print(f"Error: El archivo {file_path} no existe.")
        return

    print(f"--- Analizando: {os.path.basename(file_path)} ---")
    results = {"warnings_details": [], "errors_details": []}
    try:
        doc = fitz.open(file_path)
    except Exception as e:
        print(f"Error al abrir el PDF: {e}")
        return

    try:
        # 1. Chequear Cajas y Sangre condicional a elementos al corte
        print(f"\n[1] CAJAS DE PÁGINA Y SANGRADO CONDICIONAL")
        pages_with_edge_elems = []
        pages_failing_bleed = []

        for p_idx in range(len(doc)):
            p = doc[p_idx]
            t = p.trimbox if (p.trimbox.width > 0 and p.trimbox.height > 0) else p.mediabox
            m = p.mediabox
            unit = _page_user_unit(p)
            mm_per_pt = unit * 25.4 / 72.0

            b_top = round((t.y0 - m.y0) * mm_per_pt, 1)
            b_bottom = round((m.y1 - t.y1) * mm_per_pt, 1)
            b_left = round((t.x0 - m.x0) * mm_per_pt, 1)
            b_right = round((m.x1 - t.x1) * mm_per_pt, 1)
            p_bleed = max(0, min(b_top, b_bottom, b_left, b_right))

            edge_elems = detect_page_edge_elements(p)
            if edge_elems:
                pages_with_edge_elems.append(p_idx + 1)
                if t == m or p_bleed < 2.99:
                    pages_failing_bleed.append((p_idx + 1, p_bleed, len(edge_elems)))

        first_page = doc[0]
        print(f"  - MediaBox (Pág 1): {first_page.mediabox}")
        print(f"  - TrimBox  (Pág 1): {first_page.trimbox}")

        if not pages_with_edge_elems:
            print("  => CONCLUSIÓN: Ninguna página tiene fondos o imágenes a ras de corte.")
            print("     -> Sangrado NO obligatorio en este documento (blanco intencionado).")
        else:
            print(f"  => CONCLUSIÓN: {len(pages_with_edge_elems)} página(s) contienen fondos/imágenes a ras de corte: {pages_with_edge_elems}")
            if pages_failing_bleed:
                for p_num, b_mm, elem_count in pages_failing_bleed:
                    msg = f"Pág {p_num}: Contiene {elem_count} elementos a ras de corte sin sangre de 3 mm (detectado: ~{b_mm} mm)."
                    print(f"     [!] ALERTA: {msg}")
                    results["warnings_details"].append(msg)
            else:
                print("     -> Todas las páginas con elementos al corte disponen de al menos 3 mm de sangre.")

        # 2. Chequear Imágenes (Resolución y Color Space)
        print(f"\n[2] IMÁGENES (Color y Resolución)")
    
        warnings_color = False
        warnings_dpi = False

        for page_num in range(len(doc)):
            page = doc[page_num]
            image_list = page.get_images(full=True)
        
            if not image_list:
                continue
            
            print(f"\n  -- Página {page_num + 1} -- ({len(image_list)} imágenes encontradas)")
        
            for img_index, img in enumerate(image_list):
                xref = img[0]
            
                try:
                    base_image = doc.extract_image(xref)
                    if not base_image:
                        continue
                except Exception as e:
                    print(f"    [Img {img_index+1}] Error extrayendo: {e}")
                    continue
                
                colorspace = base_image.get("colorspace", "Desconocido")
                width = base_image.get("width", 0)
                height = base_image.get("height", 0)
            
                rects = page.get_image_rects(xref)
                dpi_x = 0
                dpi_y = 0
            
                if rects:
                    rect = rects[0]
                    if rect.width > 0:
                        physical_width_in = rect.width / 72.0
                        dpi_x = round(width / physical_width_in)
                    if rect.height > 0:
                        physical_height_in = rect.height / 72.0
                        dpi_y = round(height / physical_height_in)
            
                is_cmyk = False
                cs_name = str(colorspace)
                if colorspace == 1: cs_name = "Escala de Grises"
                elif colorspace == 3: cs_name = "RGB"
                elif colorspace == 4:
                    cs_name = "CMYK"
                    is_cmyk = True
                elif "CMYK" in cs_name.upper():
                    is_cmyk = True

                print(f"    [Img {img_index+1}] Color: {cs_name} | Tamaño original: {width}x{height} px", end="")
            
                if rects:
                    print(f" | Resolución pág: ~{dpi_x} PPI")
                    avg_dpi = (dpi_x + dpi_y) / 2
                    if avg_dpi < target_dpi and avg_dpi > 0:
                        print(f"      -> ⚠️ ADVERTENCIA: Resolución baja (Menor a {target_dpi} PPI)")
                        warnings_dpi = True
                else:
                    print(" | (Imagen sin posición explícita)")

                if not is_cmyk and colorspace != 1:
                    print(f"      -> ⚠️ ADVERTENCIA: La imagen está en {cs_name}, NO en CMYK/Grises.")
                    warnings_color = True

    finally:
        doc.close()

    # 3. Chequear Sobreimpresión y Tintas Especiales (pikepdf)
    print(f"\n[3] SOBREIMPRESIÓN Y TINTAS ESPECIALES (Texto negro 100%, Barnices y Pantones)")
    
    overprint_results = {
        'black_text_overprint': 0,
        'black_text_knockout': 0,
        'varnish_overprint': 0,
        'varnish_knockout': 0,
        'pantone_overprint': 0,
        'pantone_knockout': 0,
        'other_spot_overprint': 0,
        'other_spot_knockout': 0,
        'warnings_details': [],
        'errors_details': []
    }

    try:
        with pikepdf.open(file_path) as pike_doc:
            for page_idx, p_page in enumerate(pike_doc.pages, 1):
                cmds = list(pikepdf.parse_content_stream(p_page))
                scan_content_stream(cmds, p_page.get('/Resources'), page_idx, overprint_results)

        total_black = overprint_results['black_text_overprint'] + overprint_results['black_text_knockout']
        print(f"  - Texto Negro 100%:")
        print(f"      • En sobreimpresión (correcto): {overprint_results['black_text_overprint']}")
        print(f"      • En calado/knockout:          {overprint_results['black_text_knockout']}")
        if overprint_results['black_text_knockout'] > 0:
            print(f"      ⚠️ ADVERTENCIA: Se detectaron {overprint_results['black_text_knockout']} apariciones de texto negro 100% que calan. Deben sobreimprimir.")

        total_varnish = overprint_results['varnish_overprint'] + overprint_results['varnish_knockout']
        print(f"  - Barnices y Acabados Técnicos:")
        if total_varnish > 0:
            print(f"      • En sobreimpresión (correcto): {overprint_results['varnish_overprint']}")
            print(f"      • En calado/knockout (ERROR):   {overprint_results['varnish_knockout']}")
            if overprint_results['varnish_knockout'] > 0:
                print(f"      ❌ ERROR CRÍTICO: {overprint_results['varnish_knockout']} elementos de barniz/acabado calan el contenido inferior.")
        else:
            print("      • No se detectaron tintas de barniz/acabado.")

        total_pantone = overprint_results['pantone_overprint'] + overprint_results['pantone_knockout']
        print(f"  - Tintas Planas / Pantones:")
        if total_pantone > 0:
            print(f"      • En calado (correcto):        {overprint_results['pantone_knockout']}")
            print(f"      • En sobreimpresión (revisar):  {overprint_results['pantone_overprint']}")
            if overprint_results['pantone_overprint'] > 0:
                print(f"      ⚠️ ADVERTENCIA: {overprint_results['pantone_overprint']} apariciones de Pantone sobreimprimen (no deben sobreimprimir salvo intención de diseño).")
        else:
            print("      • No se detectaron tintas Pantone.")

        if overprint_results['errors_details']:
            print(f"\n  Detalles de Errores Críticos:")
            for e in overprint_results['errors_details'][:5]:
                print(f"    - {e}")
            if len(overprint_results['errors_details']) > 5:
                print(f"    ... y {len(overprint_results['errors_details']) - 5} más.")

        if overprint_results['warnings_details']:
            print(f"\n  Detalles de Advertencias:")
            for w in overprint_results['warnings_details'][:5]:
                print(f"    - {w}")
            if len(overprint_results['warnings_details']) > 5:
                print(f"    ... y {len(overprint_results['warnings_details']) - 5} más.")

    except Exception as e:
        print(f"  ⚠️ No se pudo completar el análisis de sobreimpresión con pikepdf: {e}")

    # 4. Resumen Final
    print("\n[4] RESUMEN FINAL")
    has_errors = (overprint_results['varnish_knockout'] > 0)
    has_warnings = (warnings_color or warnings_dpi or 
                    overprint_results['black_text_knockout'] > 0 or 
                    overprint_results['pantone_overprint'] > 0)

    if not has_errors and not has_warnings:
        print("✅ Todo parece correcto para impresión (Imágenes, geometría y sobreimpresión cumplen el estándar).")
    elif has_errors:
        print("❌ Se encontraron ERRORES CRÍTICOS (Revisar barnices en calado).")
    else:
        print("⚠️ Se encontraron ADVERTENCIAS importantes que revisar (Ver detalles arriba).")

if __name__ == "__main__":
    pdf_path = ""
    dpi = 300
    
    if len(sys.argv) < 2:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            print("Por favor, selecciona un archivo PDF en la ventana emergente...")
            pdf_path = filedialog.askopenfilename(
                title="Selecciona el PDF a revisar",
                filetypes=[("Archivos PDF", "*.pdf")]
            )
        except Exception:
            pdf_path = input("Arrastra aquí tu archivo PDF o escribe la ruta: ").strip()
            if pdf_path.startswith('"') and pdf_path.endswith('"'):
                pdf_path = pdf_path[1:-1]
    else:
        pdf_path = sys.argv[1]
        
    if len(sys.argv) > 2:
        try:
             dpi = int(sys.argv[2])
        except Exception:
             pass
             
    if pdf_path and pdf_path.strip() != "":
        check_pdf(pdf_path, target_dpi=dpi)
    else:
        print("No se seleccionó ningún archivo.")
        
    input("\nPresiona ENTER para salir...")
