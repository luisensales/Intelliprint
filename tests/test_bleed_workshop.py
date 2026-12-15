"""Visible bleed/crop-mark regressions for the complete one-click workflow."""

import json
import tempfile
import unittest
from pathlib import Path

import pikepdf
import pymupdf

import app
from geometry_fixer import fix_pdf_boxes_and_bleed
from mirror_bleed_generator import generate_mirror_bleed
from printer_marks_generator import add_printer_marks_to_pdf
import test_regressions as base


def orange_pdf(path, rotation=0, origin=(0, 0), unit=1, white=False):
    x, y = origin
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(300, 420))
        page.MediaBox = [x, y, x + 300, y + 420]
        page.Rotate = rotation
        page.UserUnit = unit
        fill = '0 0 0 0' if white else '0 .6 1 0'
        page.Contents = pdf.make_stream(
            f'{fill} k {x} {y} 300 420 re f 0 0 0 1 k {x+50} {y+100} 100 60 re f'.encode())
        page.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
            Rect=[x + 50, y + 100, x + 150, y + 160], Border=[0, 0, 0],
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI='https://example.invalid/')))])
        pdf.save(path)


def pixel(path, x, y):
    """Sample PDF coordinates even with negative origins, rotation and UserUnit."""
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        media = page.mediabox
        ux, uy = x - media.x0, media.y1 - y
        w, h = media.width, media.height
        positions = {0:(ux,uy),90:(h-uy,ux),180:(w-ux,h-uy),270:(uy,w-ux)}
        sx, sy = positions[page.rotation]
        unit = page.rect.width / (h if page.rotation in (90,270) else w)
        pixmap = page.get_pixmap(colorspace=pymupdf.csCMYK)
        return pixmap.pixel(round(sx*unit) - pixmap.x, round(sy*unit) - pixmap.y)


class BleedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_coloured_bleed_and_marks_keep_artwork_size_colour_and_annotations(self):
        for rotation, origin, unit in [(0, (0, 0), 1), (90, (-20, 15), 1), (270, (30, -40), 2)]:
            with self.subTest(rotation=rotation, origin=origin, unit=unit):
                source, boxes, bled, marked = [self.root / (name + '.pdf') for name in ('source', 'boxes', 'bled', 'marked')]
                orange_pdf(source, rotation, origin, unit)
                fix_pdf_boxes_and_bleed(source, boxes)
                self.assertTrue(generate_mirror_bleed(boxes, bled)['success'])
                self.assertTrue(add_printer_marks_to_pdf(bled, marked)['success'])
                x, y = origin
                original_colour = pixel(source, x + 10, y + 10)
                bleed = 3 * 72 / 25.4 / unit
                # Four edges and four corners must contain the ORIGINAL CMYK.
                for path in (bled, marked):
                    for bx, by in [(x-bleed/2,y+210), (x+300+bleed/2,y+210),
                                   (x+150,y-bleed/2), (x+150,y+420+bleed/2),
                                   (x-bleed/2,y-bleed/2), (x+300+bleed/2,y-bleed/2),
                                   (x-bleed/2,y+420+bleed/2), (x+300+bleed/2,y+420+bleed/2)]:
                        self.assertEqual(pixel(path, bx, by), original_colour)
                    # The black rectangle still starts at its original coordinate.
                    self.assertEqual(pixel(path, x+47, y+125), original_colour)
                    self.assertEqual(pixel(path, x+54, y+125), pixel(source, x+54, y+125))
                    with pikepdf.open(path) as result:
                        page = result.pages[0]
                        self.assertEqual(list(page.TrimBox), [x,y,x+300,y+420])
                        self.assertEqual(int(page.Rotate), rotation)
                        self.assertEqual(float(page.UserUnit), unit)
                        self.assertEqual(len(page.Annots), 1)
                    with pymupdf.open(path) as result:
                        self.assertEqual(result[0].get_images(), [])

    def test_marks_are_aligned_with_trim_and_outside_the_bleed(self):
        source, marked = self.root/'source.pdf', self.root/'marked.pdf'
        orange_pdf(source)
        generate_mirror_bleed(source, source)
        add_printer_marks_to_pdf(source, marked)
        bleed, gap = 3 * 72 / 25.4, 72 / 25.4
        with pymupdf.open(marked) as pdf:
            page = pdf[0]
            inverse = ~page.transformation_matrix
            marks = []
            for drawing in page.get_drawings():
                if drawing['type'] == 's' and len(drawing['items']) == 1 and drawing['items'][0][0] == 'l':
                    _, a, b = drawing['items'][0]
                    a, b = a * inverse, b * inverse
                    if abs(a.x-b.x) < .01 and any(abs(a.x-edge) < .01 for edge in (0,300)):
                        marks.append((a,b))
                        self.assertTrue(max(a.y,b.y) <= -bleed-gap+.01 or min(a.y,b.y) >= 420+bleed+gap-.01)
                    elif abs(a.y-b.y) < .01 and any(abs(a.y-edge) < .01 for edge in (0,420)):
                        marks.append((a,b))
                        self.assertTrue(max(a.x,b.x) <= -bleed-gap+.01 or min(a.x,b.x) >= 300+bleed+gap-.01)
            self.assertEqual(len(marks), 8)

    def test_repeating_both_actions_preserves_boxes_and_existing_real_bleed(self):
        source, first, second = [self.root/(name+'.pdf') for name in ('source','first','second')]
        orange_pdf(source)
        generate_mirror_bleed(source, first)
        add_printer_marks_to_pdf(first, first, job_filename='source.pdf')
        generate_mirror_bleed(first, second)
        add_printer_marks_to_pdf(second, second, job_filename='source.pdf')
        with pikepdf.open(first) as a, pikepdf.open(second) as b:
            for box in ('/MediaBox','/TrimBox','/BleedBox'):
                self.assertEqual(a.pages[0][box], b.pages[0][box])
        for point in [(-4,210), (304,210), (150,-4), (150,424), (49,125), (51,125)]:
            self.assertEqual(pixel(first,*point), pixel(second,*point))

    def test_a_white_design_keeps_its_white_bleed(self):
        source, target = self.root/'white.pdf', self.root/'bled.pdf'
        orange_pdf(source, white=True)
        generate_mirror_bleed(source, target)
        self.assertEqual(pixel(target,-4,210), (0,0,0,0))

    def test_existing_real_bleed_takes_precedence_over_the_reflection(self):
        source, target = self.root/'real.pdf', self.root/'bled.pdf'
        orange_pdf(source)
        with pikepdf.open(source,allow_overwriting_input=True) as pdf:
            p=pdf.pages[0]
            p.TrimBox=[10,10,290,410]
            p.Contents=pdf.make_stream(b'1 0 0 0 k 0 0 300 420 re f 0 .6 1 0 k 10 10 280 400 re f')
            pdf.save(source)
        generate_mirror_bleed(source,target)
        self.assertEqual(pixel(source,6,200),pixel(target,6,200))


class WorkshopTests(unittest.TestCase):
    setUp = base.RegressionTests.setUp

    def test_default_workshop_actually_uses_both_generated_results(self):
        source = self.root/'orange.pdf'
        orange_pdf(source)
        upload = self.client.post('/api/check', files={'file': ('orange.pdf',source.read_bytes(),'application/pdf')})
        self.assertEqual(upload.status_code,200,upload.text)
        job_id = upload.json()['job_meta']['job_id']
        options = {name:'false' for name in ('trapping','hairlines','fonts','cmyk_images','icc','tac')}
        response = self.client.post('/api/batch-fix/'+job_id,params=options)
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['success'],response.text)
        self.assertEqual([s['action'] for s in response.json()['steps_applied']], ['geometry','mirror_bleed','printer_marks'])
        report = json.loads((self.jobs/(job_id+'.json')).read_text(encoding='utf-8'))
        output = Path(report['job_meta']['last_fixed_pdf_path'])
        self.assertEqual(pixel(source,10,10),pixel(output,-4,210))
        download = self.client.get(response.json()['download_url'])
        self.assertEqual(download.content,output.read_bytes())

    def test_screen_profile_adds_neither_bleed_nor_print_marks(self):
        source = self.root/'screen.pdf'
        orange_pdf(source)
        upload = self.client.post('/api/check', files={'file': ('screen.pdf',source.read_bytes(),'application/pdf')},
                                  data={'profile_id':'PANTALLA_RGB'})
        job_id=upload.json()['job_meta']['job_id']
        options={name:'false' for name in ('trapping','hairlines','fonts','cmyk_images','icc','tac')}
        response=self.client.post('/api/batch-fix/'+job_id,params=options)
        self.assertTrue(response.json()['success'],response.text)
        self.assertNotIn('mirror_bleed',[s['action'] for s in response.json()['steps_applied']])
        self.assertNotIn('printer_marks',[s['action'] for s in response.json()['steps_applied']])

    def test_preflight_reports_safety_margin_infraction_near_cut_edge(self):
        source = self.root / 'margin_test.pdf'
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=300)
        page.insert_text(pymupdf.Point(50, 6), 'ALERTA', fontsize=8)
        doc.save(str(source))
        doc.close()

        upload = self.client.post('/api/check', files={'file': ('margin_test.pdf', source.read_bytes(), 'application/pdf')},
                                  data={'profile_id': 'OFFSET_300'})
        self.assertEqual(upload.status_code, 200, upload.text)
        report = upload.json()
        findings = [f for f in report['findings'] if f.get('rule_id') == 'SAFETY_MARGIN_TRIMBOX']
        self.assertTrue(len(findings) >= 1)
        self.assertEqual(findings[0]['severity'], 'WARNING')
        self.assertEqual(findings[0]['side'], 'top')
        self.assertIn('ALERTA', findings[0]['element_content'])
        self.assertIsNotNone(findings[0]['bbox'])

    def test_print_pdf_without_crop_marks_is_error_and_add_printer_marks_resolves_it(self):
        # 1) Print PDF with 3 mm bleed (BleedBox == MediaBox) but NO crop marks -> ERROR
        bled_only = self.root / 'bled_no_marks.pdf'
        bleed_pt = 3 * 72 / 25.4
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(200 + 2 * bleed_pt, 200 + 2 * bleed_pt))
            page.TrimBox = [bleed_pt, bleed_pt, 200 + bleed_pt, 200 + bleed_pt]
            page.BleedBox = list(page.MediaBox)
            page.Contents = pdf.make_stream(f'0 .6 1 0 k 0 0 {200 + 2*bleed_pt:.2f} {200 + 2*bleed_pt:.2f} re f'.encode())
            pdf.save(bled_only)

        up1 = self.client.post('/api/check', files={'file': ('bled.pdf', bled_only.read_bytes(), 'application/pdf')},
                               data={'profile_id': 'OFFSET_300'})
        self.assertEqual(up1.status_code, 200, up1.text)
        rep1 = up1.json()
        self.assertEqual(rep1['triple_result']['technical']['status'], 'FAIL')
        self.assertIn('PRINTER_MARKS_MISSING', {f['rule_id'] for f in rep1['findings']})
        self.assertEqual(rep1['job_summary']['printer_marks_status'], 'FAIL')

        # Adding printer marks resolves PRINTER_MARKS_MISSING cleanly
        job_id = rep1['job_meta']['job_id']
        marked_resp = self.client.post('/api/add-printer-marks/' + job_id)
        self.assertEqual(marked_resp.status_code, 200, marked_resp.text)
        rep_after = marked_resp.json()['report']
        self.assertNotIn('PRINTER_MARKS_MISSING', {f['rule_id'] for f in rep_after['findings']})
        self.assertEqual(rep_after['job_summary']['printer_marks_status'], 'PASS')

        # 2) Print PDF with white margins (bleed not required) WITHOUT marks -> ALSO ERROR
        white_doc = self.root / 'white_no_marks.pdf'
        orange_pdf(white_doc, white=True, rotation=90)
        up2 = self.client.post('/api/check', files={'file': ('white.pdf', white_doc.read_bytes(), 'application/pdf')},
                               data={'profile_id': 'DIGITAL_200'})
        rep2 = up2.json()
        self.assertIn('PRINTER_MARKS_MISSING', {f['rule_id'] for f in rep2['findings']})
        self.assertEqual(rep2['triple_result']['technical']['status'], 'FAIL')

        # 3) Screen profile (PANTALLA_RGB) never requires printer marks
        up3 = self.client.post('/api/check', files={'file': ('screen.pdf', white_doc.read_bytes(), 'application/pdf')},
                               data={'profile_id': 'PANTALLA_RGB'})
        rep3 = up3.json()
        self.assertNotIn('PRINTER_MARKS_MISSING', {f['rule_id'] for f in rep3['findings']})
        self.assertEqual(rep3['job_summary']['printer_marks_status'], 'NOT_REQUIRED')

    def test_edge_border_stroke_with_white_fill_triggers_bleed_error(self):
        # White-filled rectangle with a 1 pt dark border right on the TrimBox cut edge (even with marks & BleedBox).
        source = self.root / 'border_on_edge.pdf'
        marked = self.root / 'border_on_edge_marked.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(200, 200))
            page.Contents = pdf.make_stream(b'1 1 1 rg 0 0 0 1 K 1 w 0 0 200 200 re B')
            pdf.save(source)
        add_printer_marks_to_pdf(str(source), str(marked))

        up = self.client.post('/api/check', files={'file': ('border.pdf', marked.read_bytes(), 'application/pdf')},
                              data={'profile_id': 'OFFSET_300'})
        self.assertEqual(up.status_code, 200, up.text)
        rep = up.json()
        self.assertEqual(rep['triple_result']['technical']['status'], 'FAIL')
        self.assertIn('BLEED_GEOMETRY_3MM', {f['rule_id'] for f in rep['findings']})
        self.assertEqual(rep['job_summary']['bleed_status'], 'FAIL')
        self.assertEqual(rep['job_summary']['printer_marks_status'], 'PASS')

    def test_mirror_bleed_on_multistream_and_transparent_pages_has_no_cycle_or_double_alpha_fillet(self):
        import subprocess
        from font_vectorizer import find_ghostscript
        from mirror_bleed_generator import _page_has_transparency

        source = self.root / 'multi_stream.pdf'
        bled = self.root / 'multi_stream_bled.pdf'
        marked = self.root / 'multi_stream_marked.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(200, 200))
            page.TrimBox = [0, 0, 200, 200]
            page.Group = pikepdf.Dictionary(S=pikepdf.Name.Transparency, CS=pikepdf.Name.DeviceCMYK, I=True)
            gs = pikepdf.Dictionary(Type=pikepdf.Name.ExtGState, ca=0.6, CA=0.6)
            page.Resources = pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(GS0=gs))
            # Multi-stream Contents array (triggers QPDF StreamDataProvider in as_form_xobject)
            page.Contents = pikepdf.Array([
                pdf.make_stream(b'/GS0 gs\n'),
                pdf.make_stream(b'0.8 0 0.8 0 k 0 0 200 200 re f\n'),
            ])
            self.assertTrue(_page_has_transparency(page))
            pdf.save(source)

        generate_mirror_bleed(str(source), str(bled), bleed_mm=3.0)
        add_printer_marks_to_pdf(str(bled), str(marked))

        with pikepdf.open(marked) as pdf:
            xobjs = pdf.pages[0].Resources.get('/XObject', {})
            for name, xo in xobjs.items():
                if str(xo.get('/Subtype')) == '/Form':
                    self.assertNotIn(str(name).encode('ascii'), xo.read_bytes())

        try:
            gs_bin = find_ghostscript()
        except RuntimeError:
            gs_bin = None
        if gs_bin:
            res = subprocess.run(
                [gs_bin, '-dBATCH', '-dNOPAUSE', '-dPDFSTOPONERROR', '-sDEVICE=nullpage', str(marked)],
                capture_output=True, text=True
            )
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


if __name__ == '__main__':
    unittest.main()
