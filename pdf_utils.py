"""Shared PDF preservation and atomic output helpers."""

import os
import tempfile
import math
from contextlib import contextmanager
from pathlib import Path

import pikepdf


def pdf_numbers(values):
    """Serialize finite PDF coordinates without locale-dependent formatting."""
    if not all(math.isfinite(float(value)) for value in values):
        raise ValueError('Coordenadas PDF no válidas.')
    return ' '.join(format(float(value), '.8f').rstrip('0').rstrip('.') or '0' for value in values)


def rect_clip(rect):
    x0, y0, x1, y1 = map(float, rect)
    return pdf_numbers((x0, y0, x1 - x0, y1 - y0)) + ' re W n\n'


def add_form_resource(page, form):
    """Do not mutate a resource dictionary captured by an existing page Form."""
    resources = pikepdf.Dictionary(page.resources)
    if '/XObject' in resources:
        resources.XObject = pikepdf.Dictionary(resources.XObject)
    page.Resources = resources
    return page.add_resource(form, pikepdf.Name.XObject, prefix='IntelliPrint')


@contextmanager
def atomic_output(destination):
    """Keep the previous document intact until a complete output is available."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".intelliprint_", suffix=".pdf", dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        yield temporary
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def copy_output_intents(source, destination):
    """Copy the entire object graph, including direct dictionaries and ICC streams."""
    if "/OutputIntents" in source.Root:
        intents = source.make_indirect(source.Root.OutputIntents)
        destination.Root.OutputIntents = destination.copy_foreign(intents)


def preserve_output_intents(source_path, generated_path, output_path=None):
    output_path = Path(output_path or generated_path)
    with atomic_output(output_path) as temporary:
        with pikepdf.open(source_path) as source, pikepdf.open(generated_path) as generated:
            copy_output_intents(source, generated)
            generated.save(temporary)


def copy_pdf(source_path, output_path):
    """A no-op is valid when the cumulative source is already the destination."""
    import shutil
    if Path(source_path).resolve() != Path(output_path).resolve():
        with atomic_output(output_path) as temporary:
            shutil.copyfile(source_path, temporary)


def iter_resources(pdf):
    """Include resources in nested Form XObjects, Tiling Patterns, Type3 Fonts and SMask Groups."""
    for page_index, page in enumerate(pdf.pages, 1):
        pending = [page.obj.get('/Resources', pikepdf.Dictionary())]
        seen = set()
        while pending:
            resources = pending.pop()
            yield page_index, resources
            for obj in resources.get('/XObject', {}).values():
                if str(obj.get('/Subtype')) != '/Form' or obj.objgen in seen:
                    continue
                seen.add(obj.objgen)
                pending.append(obj.get('/Resources', resources))
            for pat in resources.get('/Pattern', {}).values():
                if not isinstance(pat, pikepdf.Stream) or pat.objgen in seen:
                    continue
                if '/Resources' in pat:
                    seen.add(pat.objgen)
                    pending.append(pat.get('/Resources', resources))
            for fnt in resources.get('/Font', {}).values():
                if not isinstance(fnt, pikepdf.Dictionary) or str(fnt.get('/Subtype')) != '/Type3':
                    continue
                if fnt.objgen in seen:
                    continue
                if '/Resources' in fnt:
                    seen.add(fnt.objgen)
                    pending.append(fnt.get('/Resources', resources))
            for gs in resources.get('/ExtGState', {}).values():
                if not isinstance(gs, pikepdf.Dictionary):
                    continue
                smask = gs.get('/SMask')
                if isinstance(smask, pikepdf.Dictionary):
                    grp = smask.get('/G')
                    if isinstance(grp, pikepdf.Stream) and grp.objgen not in seen:
                        seen.add(grp.objgen)
                        pending.append(grp.get('/Resources', resources))


def used_spot_names(pdf):
    """Check actual color-space operators, excluding unused legacy resources."""
    names = set()
    seen = set()

    def scan(content, resources):
        for operands, operator in pikepdf.parse_content_stream(content):
            if str(operator) in ('cs', 'CS') and operands:
                color = resources.get('/ColorSpace', {}).get(operands[0])
                if isinstance(color, pikepdf.Array) and len(color) > 1:
                    if str(color[0]) == '/Separation':
                        names.add(str(color[1]).lstrip('/'))
                    elif str(color[0]) == '/DeviceN':
                        names.update(str(n).lstrip('/') for n in color[1])
            if str(operator) == 'Do' and operands:
                form = resources.get('/XObject', {}).get(operands[0])
                if form is not None and str(form.get('/Subtype')) == '/Form' and form.objgen not in seen:
                    seen.add(form.objgen)
                    scan(form, form.get('/Resources', resources))

    for page in pdf.pages:
        scan(page, page.obj.get('/Resources', pikepdf.Dictionary()))
    return names - {'All', 'None', 'Cyan', 'Magenta', 'Yellow', 'Black'}


def draw_standard_report_header(
    page,
    assets_dir=None,
    title='GUÍA DE ARTE FINAL',
    subtitle_1='Informe pedagógico para el diseñador y cliente',
    subtitle_2='Control de calidad y preflight de arte final para imprenta',
):
    """Dibuja la cabecera unificada de IntelliPrint (logos fijos + textos específicos de cada informe)."""
    import pymupdf

    repo_assets = Path(__file__).resolve().parent / 'assets'
    static_assets = Path(__file__).resolve().parent / 'static' / 'assets'
    if assets_dir is not None and Path(assets_dir).exists():
        assets_dir = Path(assets_dir)
    elif repo_assets.exists():
        assets_dir = repo_assets
    else:
        assets_dir = static_assets

    if not (assets_dir / 'logo-salesianos.png').exists() and repo_assets.exists():
        assets_dir = repo_assets

    page_w = float(page.rect.width)
    header_h = 70.0
    navy = (31 / 255, 38 / 255, 44 / 255)
    page.draw_rect(pymupdf.Rect(0, 0, page_w, header_h), fill=navy)

    imago_path = assets_dir / 'Logo-intelliprint-imago.png'
    if not imago_path.exists():
        imago_path = assets_dir / 'Logo-intelliprint-imago.jpg'
    full_logo_path = assets_dir / 'Logo-intelliprint.png'
    if not full_logo_path.exists():
        full_logo_path = assets_dir / 'Logo-intelliprint.jpg'

    if imago_path.exists():
        page.insert_image(pymupdf.Rect(26, 12, 74, 58), filename=str(imago_path), keep_proportion=True)
        text_x = 82
    elif full_logo_path.exists():
        page.insert_image(pymupdf.Rect(26, 14, 146, 54), filename=str(full_logo_path), keep_proportion=True)
        text_x = 154
    else:
        text_x = 35

    def _safe(val):
        return (
            str(val or '')
            .replace('\u2265', '>=')
            .replace('\u2264', '<=')
            .replace('\u2022', '-')
        )

    def _fit(val, max_w, fontname, fontsize):
        txt = _safe(val)
        if not txt or max_w <= 0:
            return ''
        if pymupdf.get_text_length(txt, fontname=fontname, fontsize=fontsize) <= max_w:
            return txt
        lo, hi = 0, len(txt)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if pymupdf.get_text_length(txt[:mid] + '...', fontname=fontname, fontsize=fontsize) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return (txt[:lo] + '...') if lo > 0 else ''

    cap_x1 = page_w - 28.0
    cap_x0 = cap_x1 - 227.0
    max_text_w = max(140.0, cap_x0 - text_x - 10.0)

    page.insert_text(pymupdf.Point(text_x, 28), 'Intelli', fontsize=12.5, color=(1, 1, 1), fontname='helv')
    w_intelli = pymupdf.get_text_length('Intelli', fontname='helv', fontsize=12.5)
    page.insert_text(pymupdf.Point(text_x + w_intelli, 28), 'Print', fontsize=12.5, color=(0.0, 0.64, 1.0), fontname='hebo')
    w_print = pymupdf.get_text_length('Print', fontname='hebo', fontsize=12.5)
    title_x = text_x + w_intelli + w_print + 6
    title_max_w = max(60.0, cap_x0 - title_x - 10.0)
    if title:
        safe_title = _safe(title)
        title_fs = 9.5
        for cand_fs in (9.5, 8.5, 7.8, 7.2, 6.8):
            title_fs = cand_fs
            if pymupdf.get_text_length(safe_title, fontname='helv', fontsize=cand_fs) <= title_max_w:
                break
        page.insert_text(
            pymupdf.Point(title_x, 28),
            _fit(safe_title, title_max_w, 'helv', title_fs),
            fontsize=title_fs,
            color=(0.85, 0.90, 0.95),
            fontname='helv',
        )
    if subtitle_1:
        page.insert_text(
            pymupdf.Point(text_x, 41),
            _fit(subtitle_1, max_text_w, 'helv', 7.6),
            fontsize=7.6,
            color=(0.78, 0.85, 0.92),
            fontname='helv',
        )
    if subtitle_2:
        page.insert_text(
            pymupdf.Point(text_x, 52),
            _fit(subtitle_2, max_text_w, 'helv', 7.2),
            fontsize=7.2,
            color=(0.65, 0.74, 0.84),
            fontname='helv',
        )

    p_sales = assets_dir / 'logo-salesianos.png'
    p_mendi = assets_dir / 'logo-mendizabala.png'
    p_edu = assets_dir / 'logo-dept-educacion-1.png'

    if p_sales.exists() and p_mendi.exists() and p_edu.exists():
        cap_x1 = page_w - 28.0
        cap_x0 = cap_x1 - 227.0
        capsule = pymupdf.Rect(cap_x0, 12, cap_x1, 58)
        page.draw_rect(capsule, fill=(1, 1, 1), radius=0.08)

        x0 = cap_x0 + 6.0
        slot_w = 68.0
        r_sales = pymupdf.Rect(x0, 16, x0 + slot_w, 54)
        page.insert_image(r_sales, filename=str(p_sales), keep_proportion=True)
        div1_x = x0 + slot_w + 3.0
        page.draw_line(pymupdf.Point(div1_x, 18), pymupdf.Point(div1_x, 52), color=(0.88, 0.88, 0.88), width=0.6)

        x1 = div1_x + 4.0
        r_mendi = pymupdf.Rect(x1, 16, x1 + slot_w, 54)
        page.insert_image(r_mendi, filename=str(p_mendi), keep_proportion=True)
        div2_x = x1 + slot_w + 3.0
        page.draw_line(pymupdf.Point(div2_x, 18), pymupdf.Point(div2_x, 52), color=(0.88, 0.88, 0.88), width=0.6)

        x2 = div2_x + 4.0
        r_edu = pymupdf.Rect(x2, 16, cap_x1 - 6.0, 54)
        page.insert_image(r_edu, filename=str(p_edu), keep_proportion=True)

        page.insert_link({'kind': pymupdf.LINK_URI, 'from': r_sales, 'uri': 'https://salesianosurnieta.com/'})
        page.insert_link({'kind': pymupdf.LINK_URI, 'from': r_mendi, 'uri': 'https://www.mendizabala.eus/'})
        page.insert_link({'kind': pymupdf.LINK_URI, 'from': r_edu, 'uri': 'https://www.euskadi.eus/gobierno-vasco/departamento-educacion/'})
    return header_h
