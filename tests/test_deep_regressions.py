"""Document-level regressions from the November 2026 audit."""

import io
import json
import unittest
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pikepdf
import pymupdf
import qrcode

import app
import hotfolder_engine as hotfolder
import icc_manager
import profile_manager
from barcode_engine import fix_barcodes_in_pdf, inspect_barcodes_in_pdf
from font_vectorizer import outline_fonts_in_pdf
from imposition_engine import generate_imposed_pdf
from mirror_bleed_generator import generate_mirror_bleed
from preflight_engine import extract_pdf_spot_colors
from printer_marks_generator import add_printer_marks_to_pdf
from tac_limiter import limit_pdf_tac, measure_pdf_tac
from traceability_engine import get_press_operator_data, render_press_operator_html
import test_regressions as base


def raw_pdf(path, content=b"", image=None, inverted=False, font=False, spot=False):
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(200, 200))
        page.TrimBox = [10, 10, 190, 190]
        page.BleedBox = [0, 0, 200, 200]
        resources = pikepdf.Dictionary(ExtGState=pikepdf.Dictionary(GS=pikepdf.Dictionary(op=True, OP=True, OPM=1)))
        if font:
            resources.Font = pikepdf.Dictionary(F1=pdf.make_indirect(pikepdf.Dictionary(
                Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)))
        if spot:
            tint = pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[0, 1, 0, 0], N=1)
            resources.ColorSpace = pikepdf.Dictionary(S1=pikepdf.Array([
                pikepdf.Name.Separation, pikepdf.Name('/Barniz'), pikepdf.Name.DeviceCMYK, tint]))
        if image is not None:
            stream = pdf.make_stream(bytes(image))
            stream.Type = pikepdf.Name.XObject
            stream.Subtype = pikepdf.Name.Image
            stream.Width, stream.Height, stream.BitsPerComponent = 2, 1, 8
            stream.ColorSpace = pikepdf.Name.DeviceCMYK
            if inverted:
                stream.Decode = [1, 0] * 4
            resources.XObject = pikepdf.Dictionary(Im=stream)
        page.Resources = resources
        page.Contents = pdf.make_stream(content)
        pdf.save(path)


def native_pixels(path):
    with pymupdf.open(path) as doc:
        return list(pymupdf.Pixmap(doc, doc[0].get_images()[0][0]).samples)


class DeepRegressionTests(unittest.TestCase):
    setUp = base.RegressionTests.setUp
    upload = base.RegressionTests.upload

    def test_icc_rejects_paths_and_non_profiles_without_creating_jobs(self):
        private = self.root / 'private.txt'
        private.write_bytes(b'NOT AN ICC PROFILE ' * 20)
        for selection in (str(private), '../private.txt', '..\\private.txt', 'CAT_ECICMYK_V2'):
            with self.subTest(selection=selection):
                response = self.client.post('/api/check', files={'file': ('input.pdf', self._plain_pdf(), 'application/pdf')},
                                            data={'icc_option': 'custom_selection', 'selected_icc': selection})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertEqual(list(self.jobs.iterdir()), [])
        fake = self.root / 'fake.icc'
        fake.write_bytes(private.read_bytes())
        with patch.object(icc_manager, 'ICC_DIR', self.root), self.assertRaises(ValueError):
            icc_manager.apply_icc_to_pdf(self.root / 'unused.pdf', 'fake.icc')

    def _plain_pdf(self):
        with pymupdf.open() as doc:
            doc.new_page(width=200, height=200)
            return doc.tobytes()

    def test_catalog_id_uses_the_actual_corresponding_icc(self):
        source = self.root / 'source.pdf'
        source.write_bytes(self._plain_pdf())
        icc_manager.apply_icc_to_pdf(source, 'CAT_PSO_COATED_V3')
        with pikepdf.open(source) as pdf:
            actual = pdf.Root.OutputIntents[0].DestOutputProfile.read_bytes()
        self.assertEqual(actual, (icc_manager.ICC_DIR / 'PSOcoated_v3.icc').read_bytes())

    def test_barcode_correction_keeps_a_readable_identical_payload(self):
        source, output = self.root / 'qr.pdf', self.root / 'qr_fixed.pdf'
        payload = 'https://example.invalid/intelliprint-regression'
        image = io.BytesIO()
        qrcode.make(payload).convert('RGB').save(image, format='PNG')
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=400)
            page.insert_image(pymupdf.Rect(50, 50, 350, 350), stream=image.getvalue())
            doc.save(source)
        self.assertEqual(inspect_barcodes_in_pdf(source)['total_barcodes_found'], 1)
        result = fix_barcodes_in_pdf(source, output)
        self.assertEqual(result['codes_fixed'], 1)
        verified = inspect_barcodes_in_pdf(output)
        self.assertEqual({f['payload'] for f in verified['findings']}, {payload})
        with pymupdf.open(output) as doc:
            self.assertLess(min(doc[0].get_pixmap(colorspace=pymupdf.csGRAY).samples), 255)

    def test_tac_normalizes_decode_and_preserves_white(self):
        source, output = self.root / 'inverted.pdf', self.root / 'limited.pdf'
        raw_pdf(source, b'q 100 0 0 50 50 50 cm /Im Do Q', image=[0] * 4 + [255] * 4, inverted=True)
        result = limit_pdf_tac(source, output)
        self.assertTrue(result['success'])
        pixels = native_pixels(output)
        self.assertLessEqual(sum(pixels[:4]) * 100 / 255, 300)
        self.assertEqual(pixels[4:], [0] * 4)
        self.assertTrue(limit_pdf_tac(output, output)['success'])

    def test_font_outlining_preserves_plates_overprint_boxes_and_rotation(self):
        source, output = self.root / 'font.pdf', self.root / 'outlined.pdf'
        raw_pdf(source, b'0 1 0 0 k 20 20 40 40 re f /GS gs BT /F1 12 Tf 30 90 Td 0 0 0 1 k (Test) Tj ET /S1 cs 1 scn 100 20 40 40 re f', font=True, spot=True)
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            pdf.pages[0].Rotate = 90
            pdf.save(source)
        icc_manager.apply_icc_to_pdf(source, 'ISOcoated_v2_eci.icc')
        result = outline_fonts_in_pdf(source, output)
        self.assertEqual(result['pages_vectorized'], 1)
        with pikepdf.open(source) as before, pikepdf.open(output) as after:
            self.assertEqual([s['name'] for s in extract_pdf_spot_colors(after)], ['Barniz'])
            operations = Counter(str(op) for _, op in pikepdf.parse_content_stream(after.pages[0]))
            self.assertGreater(operations['gs'], 0)
            self.assertEqual(operations['rg'], 0)
            for key in ('/MediaBox', '/TrimBox', '/BleedBox', '/Rotate'):
                self.assertEqual(before.pages[0][key], after.pages[0][key])
            self.assertEqual(before.Root.OutputIntents[0].DestOutputProfile.read_bytes(),
                             after.Root.OutputIntents[0].DestOutputProfile.read_bytes())
        with pymupdf.open(output) as doc:
            self.assertEqual(doc[0].get_fonts(), [])
            self.assertEqual(doc[0].rotation, 90)

    def test_all_rebuilding_operations_preserve_direct_output_intents(self):
        source = self.root / 'source.pdf'
        raw_pdf(source, b'BT /F1 12 Tf 20 30 Td (Test) Tj ET', font=True)
        icc_manager.apply_icc_to_pdf(source, 'ISOcoated_v2_eci.icc')
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            intent = pdf.Root.OutputIntents[0]
            expected = intent.DestOutputProfile.read_bytes()
            pdf.Root.OutputIntents = pikepdf.Array([pikepdf.Dictionary({k: v for k, v in intent.items()})])
            pdf.save(source)
        for name, operation in (('mirror', generate_mirror_bleed), ('marks', add_printer_marks_to_pdf),
                                ('fonts', outline_fonts_in_pdf), ('imposition', generate_imposed_pdf)):
            with self.subTest(operation=name):
                output = self.root / f'{name}.pdf'
                operation(source, output)
                with pikepdf.open(output) as pdf:
                    self.assertEqual(pdf.Root.OutputIntents[0].DestOutputProfile.read_bytes(), expected)

    def test_verify_html_escapes_pdf_filename(self):
        name = '<img src=x onerror=alert(1)>.pdf'
        response = self.client.post('/api/check', files={'file': (name, self._plain_pdf(), 'application/pdf')})
        verify = self.client.get('/verify/' + response.json()['job_meta']['job_id'])
        self.assertEqual(verify.status_code, 200)
        self.assertNotIn('<img src=x', verify.text)
        self.assertIn('&lt;img', verify.text)

    def test_mass_batch_saves_a_new_verdict_and_certificate(self):
        report = self.upload()
        job_id = report['job_meta']['job_id']
        result = self.client.post('/api/batch/fix-all', json={'job_ids': [job_id]}).json()['results'][0]
        self.assertEqual(result['status'], 'success', result)
        saved = json.loads((self.jobs / f'{job_id}.json').read_text(encoding='utf-8'))
        actual = app.engine.run_preflight(saved['job_meta']['last_fixed_pdf_path'])
        self.assertEqual(saved['findings'], actual['findings'])
        self.assertEqual(result['errors_count'], actual['triple_result']['technical']['errors_count'])
        self.assertTrue((self.jobs / f'{job_id}_ficha_tecnica.pdf').is_file())

    def test_mass_batch_reports_each_failure_without_aborting_the_list(self):
        job_id = self.upload()['job_meta']['job_id']
        with patch.object(hotfolder, 'apply_full_batch_fix', side_effect=ValueError('failed')):
            result = hotfolder.batch_fix_jobs([job_id, 'missing'])
        self.assertEqual([r['status'] for r in result], ['error', 'error'])

    def test_full_batch_uses_the_tac_result_and_profile_limit(self):
        source, output = self.root / 'source.pdf', self.root / 'output.pdf'
        raw_pdf(source, b'q 100 0 0 100 50 50 cm /Im Do Q', image=[255] * 8)
        result = hotfolder.apply_full_batch_fix(source, output, profile_id='PERIODICO_TAC240')
        self.assertIn('tac', [step['action'] for step in result['steps']])
        self.assertLessEqual(measure_pdf_tac(output)['peak_percent'], 240)

    def test_profile_font_hairline_tac_and_spot_settings_are_enforced(self):
        source = self.root / 'criteria.pdf'
        raw_pdf(source, b'1 1 1 1 k 20 20 100 100 re f 0 0 0 1 K 0.3 w 20 150 m 150 150 l S BT /F1 12 Tf 20 170 Td (Test) Tj ET /S1 cs 1 scn 150 20 20 20 re f', font=True, spot=True)
        icc_manager.apply_icc_to_pdf(source, 'ISOcoated_v2_eci.icc')
        profile = profile_manager.create_custom_profile({'name': 'Strict', 'max_tac': 240, 'min_hairline_pt': 0.5,
                                                        'require_fonts_embedded': False, 'allow_spot_colors': False})
        report = app.engine.run_preflight(source, profile_id=profile['id'])
        rules = {f['rule_id'] for f in report['findings']}
        self.assertIn('MAX_INK_COVERAGE', rules)
        self.assertIn('HAIRLINE_DETECTED', rules)
        self.assertIn('SPOT_COLOR_NOT_ALLOWED', rules)
        self.assertNotIn('USED_FONTS_EMBEDDED', rules)

    def test_hotfolder_persists_downloadable_final_paths(self):
        with ExitStack() as stack:
            for name in ('IN_DIR', 'PROCESSING_DIR', 'APPROVED_DIR', 'REJECTED_DIR'):
                path = self.root / name
                path.mkdir()
                stack.enter_context(patch.object(hotfolder, name, path))
            stack.enter_context(patch.object(hotfolder, 'LOGS_FILE', self.root / 'events.json'))
            service = hotfolder.HotFolderService()
            service.auto_fix = service.generate_reports = False
            source = hotfolder.IN_DIR / 'source.pdf'
            source.write_bytes(self._plain_pdf())
            event = service.process_file_sync(source)
            saved = json.loads((self.jobs / f"{event['job_id']}.json").read_text(encoding='utf-8'))
            self.assertTrue(Path(saved['job_meta']['pdf_path']).is_file())
            self.assertEqual(self.client.get('/api/download-pdf/' + event['job_id']).status_code, 200)

    def test_repeating_cmyk_and_tac_is_successful(self):
        for action in ('convert-to-cmyk', 'limit-tac'):
            with self.subTest(action=action):
                job_id = self.upload(with_image=False)['job_meta']['job_id']
                for _ in range(2):
                    response = self.client.post(f'/api/{action}/{job_id}')
                    self.assertEqual(response.status_code, 200, response.text)

    def test_invalid_pdf_is_rejected_and_not_persisted(self):
        response = self.client.post('/api/check', files={'file': ('invalid.pdf', b'not a pdf', 'application/pdf')})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(list(self.uploads.iterdir()), [])
        response = self.client.post('/api/batch/upload', files={'files': ('invalid.pdf', b'not a pdf', 'application/pdf')})
        self.assertEqual(response.json()['jobs'][0]['status'], 'ERROR')
        self.assertEqual(list(self.jobs.iterdir()), [])
        self.assertEqual(list(self.uploads.iterdir()), [])

    def test_traceability_uses_canonical_verdict_authorization_and_measurement(self):
        report = {'job_meta': {'current_sha256': 'a' * 64, 'authorized_sha256': 'a' * 64},
                  'triple_result': {'technical': {'status': 'PASS'}, 'release': {'status': 'AUTHORIZED'}}}
        data = get_press_operator_data(report)
        self.assertTrue(data['is_ready_for_press'])
        self.assertIsNone(data['max_tac_percent'])
        self.assertEqual(data['tac_status'], 'NOT_MEASURED')
        self.assertIn('No medido', render_press_operator_html(data))
        report['job_summary'] = {'max_tac_limit': 240, 'tac_measurement': {'measured': True, 'peak_percent': 390}}
        data = get_press_operator_data(report)
        self.assertEqual(data['max_tac_percent'], 390)
        self.assertEqual(data['tac_status'], 'WARNING')
        report['triple_result']['release']['status'] = 'PENDING_AUTHORIZATION'
        self.assertFalse(get_press_operator_data(report)['is_ready_for_press'])

    def test_invalid_profile_import_is_atomic_and_does_not_poison_later_imports(self):
        invalid = self.client.post('/api/profiles/import', json={'custom_profiles': [{'name': 'Missing ID'}]})
        self.assertEqual(invalid.status_code, 422)
        valid = {'id': 'CUSTOM_valid', 'name': 'Valid'}
        response = self.client.post('/api/profiles/import', json={'custom_profiles': [valid]})
        self.assertEqual(response.status_code, 200, response.text)
        before = profile_manager.CUSTOM_PROFILES_FILE.read_bytes()
        duplicate = self.client.post('/api/profiles/import', json={'custom_profiles': [valid, valid]})
        self.assertEqual(duplicate.status_code, 422)
        self.assertEqual(profile_manager.CUSTOM_PROFILES_FILE.read_bytes(), before)

    def test_legacy_invalid_records_do_not_break_valid_profiles(self):
        profile_manager.CUSTOM_PROFILES_FILE.write_text(json.dumps({'custom_profiles': [
            {'name': 'Missing ID'}, {'id': 'CUSTOM_valid', 'name': 'Valid'},
        ]}), encoding='utf-8')
        self.assertEqual([p['id'] for p in profile_manager.load_custom_profiles()], ['CUSTOM_valid'])
        self.assertEqual(self.client.post('/api/profiles/import', json={'custom_profiles': []}).status_code, 200)

    def test_unavailable_outline_engine_never_overwrites_the_input(self):
        source = self.root / 'font.pdf'
        raw_pdf(source, b'BT /F1 12 Tf 20 30 Td (Test) Tj ET', font=True)
        original = source.read_bytes()
        with patch('font_vectorizer.find_ghostscript', side_effect=RuntimeError('Unavailable')):
            with self.assertRaises(RuntimeError):
                outline_fonts_in_pdf(source, source)
        self.assertEqual(source.read_bytes(), original)

    def test_unused_legacy_spot_catalog_is_preserved_without_inventing_plate_use(self):
        from pdf_utils import used_spot_names
        source, output = self.root / 'legacy.pdf', self.root / 'outlined.pdf'
        raw_pdf(source, b'BT /F1 12 Tf 20 30 Td (Test) Tj ET', font=True)
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            pdf.pages[0].Resources.ColorSpace = pikepdf.Dictionary(
                Unused=pikepdf.Array([pikepdf.Name.Separation, pikepdf.Name('/Legacy'), pikepdf.Name.DeviceCMYK]))
            pdf.save(source)
        outline_fonts_in_pdf(source, output)
        with pikepdf.open(output) as pdf:
            self.assertEqual([s['name'] for s in extract_pdf_spot_colors(pdf)], ['Legacy'])
            self.assertEqual(used_spot_names(pdf), set())

    def test_varnish_overprint_download_and_didactic_scenario_v1_and_phantom_fp_404(self):
        # 1. Unknown fp_* returns 404, not a fallback reto_tarjeta_richblack
        self.assertEqual(self.client.get('/api/report/fp_nonexistent_challenge_xyz').status_code, 404)

        # 2. Loading a didactic scenario captures v1 in version_history_summary
        loaded = self.client.post('/api/didactic/load-scenario/reto_tarjeta_richblack')
        self.assertEqual(loaded.status_code, 200, loaded.text)
        hist = loaded.json()['report'].get('version_history_summary', {})
        self.assertGreaterEqual(len(hist.get('versions', [])), 1)

        # 3. apply-varnish-overprint makes /api/download-overprint/{job_id} return 200
        job_id = loaded.json()['job_id']
        applied = self.client.post(f'/api/apply-varnish-overprint/{job_id}')
        self.assertEqual(applied.status_code, 200, applied.text)
        dl = self.client.get(f'/api/download-overprint/{job_id}')
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.headers.get('content-type'), 'application/pdf')

    def test_phase3_gwg_spellcheck_cid_devicen_safety_margin_and_checker(self):
        import gwg_validator
        import pdf_checker
        import pdf_graphics
        import safety_margin_engine
        import separations_viewer
        import spellcheck_engine

        # 1. pdf_graphics.visible_text detects binary CID glyph 0x0009
        self.assertTrue(pdf_graphics.visible_text('Tj', [pikepdf.String(b'\x00\x09')]))
        self.assertFalse(pdf_graphics.visible_text('Tj', [pikepdf.String(b'   ')]))
        self.assertEqual(pdf_graphics.initial_color(('CalRGB', None)), (0., 0., 0.))

        # 2. spellcheck checks capitalized words too (sentence-start typo)
        cap_pdf = self.root / 'cap_typo.pdf'
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((72, 72), 'Inpresora preparada para produccion.', fontsize=12)
            doc.save(cap_pdf)
        with pymupdf.open(cap_pdf) as doc:
            sp_findings = spellcheck_engine.PrepressSpellChecker().check_pdf_text(doc)
        self.assertTrue(any(f['word'].lower() == 'inpresora' for f in sp_findings))

        # 3. gwg_validator catches unembedded Base14 font, 0.0 w hairline, and white_overprint
        raw_gwg = self.root / 'gwg_edge.pdf'
        raw_pdf(raw_gwg, b'q 0 w 0 0 0 1 K 10 10 m 100 10 l S Q BT /F1 12 Tf 20 30 Td (Hola) Tj ET', font=True)
        rep = gwg_validator.validate_pdf_gwg(
            raw_gwg,
            standard_id='gwg_2015_sheetfed',
            job_data={'job_summary': {'overprint_stats': {'white_overprint': 2}}},
        )
        checks_map = {c['id']: c['status'] for c in rep['checks']}
        self.assertEqual(checks_map['CHK_FONTS_EMBEDDED'], 'FAIL')
        self.assertEqual(checks_map['CHK_WHITE_OVERPRINT'], 'FAIL')
        self.assertEqual(checks_map['CHK_HAIRLINES'], 'WARNING')

        # 4. separations_viewer._silence_spots_in_pdf produces FunctionType 4 on DeviceN
        dn_pdf = self.root / 'devicen.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(100, 100))
            fn = pdf.make_stream(b'{ pop pop 0 0 0 0 }', FunctionType=4,
                                 Domain=pikepdf.Array([0, 1, 0, 1]), Range=pikepdf.Array([0, 1, 0, 1, 0, 1, 0, 1]))
            page.Resources = pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(
                CS1=pikepdf.Array([pikepdf.Name.DeviceN, pikepdf.Array([pikepdf.Name('/P1'), pikepdf.Name('/P2')]), pikepdf.Name.DeviceCMYK, fn])))
            separations_viewer._silence_spots_in_pdf(pdf, {'P1', 'P2'})
            silenced_fn = page.Resources.ColorSpace.CS1[3]
            self.assertEqual(int(silenced_fn.FunctionType), 4)
            pdf.save(dn_pdf)

        # 5. tac_limiter skips 4-ink /DeviceN images instead of overwriting ColorSpace to DeviceCMYK
        dn_img_pdf = self.root / 'devicen_img.pdf'
        dn_img_out = self.root / 'devicen_img_out.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(100, 100))
            im = pdf.make_stream(b'\xff\xff\xff\xff')
            im.Type = pikepdf.Name.XObject
            im.Subtype = pikepdf.Name.Image
            im.Width = im.Height = 1
            im.BitsPerComponent = 8
            fn = pdf.make_stream(b'{ pop pop pop pop 1 1 1 1 }', FunctionType=4,
                                 Domain=pikepdf.Array([0, 1, 0, 1, 0, 1, 0, 1]),
                                 Range=pikepdf.Array([0, 1, 0, 1, 0, 1, 0, 1]))
            im.ColorSpace = pikepdf.Array([
                pikepdf.Name.DeviceN,
                pikepdf.Array([pikepdf.Name('/Cyan'), pikepdf.Name('/Magenta'), pikepdf.Name('/Yellow'), pikepdf.Name('/Spot1')]),
                pikepdf.Name.DeviceCMYK,
                fn,
            ])
            page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=im))
            page.Contents = pdf.make_stream(b'q 100 0 0 100 0 0 cm /Im Do Q')
            pdf.save(dn_img_pdf)
        res_tac = limit_pdf_tac(dn_img_pdf, dn_img_out, max_tac_percent=280.0)
        self.assertEqual(res_tac['images_clamped'], 0)

        # 6. safety_margin_engine handles rotated page TrimBox cleanly
        rot_pdf = self.root / 'rotated_trim.pdf'
        with pymupdf.open() as doc:
            p = doc.new_page(width=200, height=400)
            p.set_trimbox(pymupdf.Rect(10, 10, 190, 390))
            p.set_rotation(90)
            p.insert_text((200, 100), 'TextoSeguroCentro', fontsize=12)
            doc.save(rot_pdf)
        sm = safety_margin_engine.inspect_safety_margins(rot_pdf, safety_margin_mm=3.0)
        self.assertGreater(sm['pages'][0]['dimensions_mm'][0], sm['pages'][0]['dimensions_mm'][1])

        # 7. pdf_checker.check_pdf does not raise NameError on edge elements without bleed
        edge_pdf = self.root / 'edge_bleed.pdf'
        with pymupdf.open() as doc:
            p = doc.new_page(width=200, height=200)
            p.draw_rect(pymupdf.Rect(0, 0, 200, 200), fill=(0.2, 0.4, 0.8), color=None)
            doc.save(edge_pdf)
        pdf_checker.check_pdf(str(edge_pdf))

    def test_preflight_rotated_cropbox_userunit_and_resilient_profiles(self):
        import gwg_validator
        import preflight_engine
        import profile_manager
        import safety_margin_engine
        import separations_viewer

        # 1. Rotated (0/90/180/270) + CropBox + UserUnit=2 edge ink, knockout and safety margin stay aligned
        rot_edge_pdf = self.root / 'rot_crop_edge.pdf'
        with pikepdf.new() as pdf:
            for rot in (0, 90, 180, 270):
                pg = pdf.add_blank_page(page_size=(200, 100))
                pg.CropBox = pikepdf.Array([20, 10, 180, 90])
                pg.TrimBox = pikepdf.Array([30, 20, 170, 80])
                pg.UserUnit = 2
                pg.Rotate = rot
                font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)
                pg.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
                pg.Contents = pdf.make_stream(
                    b'q 0.9 0.1 0.1 0 k 30 20 20 60 re f Q '
                    b'BT /F1 10 Tf 0 0 0 1 k 32 45 Td (INK) Tj ET'
                )
            pdf.save(rot_edge_pdf)

        with pymupdf.open(rot_edge_pdf) as doc, pikepdf.open(rot_edge_pdf) as pike_doc:
            for idx in range(4):
                edges = preflight_engine.check_trim_edges_ink(doc[idx])
                self.assertTrue(edges['left'], f'rot={idx*90} left ink')
                self.assertFalse(edges['right'], f'rot={idx*90} right white')
                elems = preflight_engine.detect_page_edge_elements(doc[idx])
                self.assertTrue(elems, f'rot={idx*90} edge element')
                self.assertTrue(elems[0]['touches']['left'])
                self.assertFalse(elems[0]['touches']['right'])
                self.assertGreaterEqual(
                    preflight_engine._count_knockout_texts_on_ink(pike_doc, pike_doc.pages[idx], str(rot_edge_pdf), idx),
                    1,
                    f'rot={idx*90} knockout on ink',
                )

        sm_uu = safety_margin_engine.inspect_safety_margins(rot_edge_pdf, safety_margin_mm=3.0, binding_mode='single_leaf')
        # UserUnit=2 doubles 140x60 pt -> 280x120 pt (98.8 x 42.3 mm), rotated on pages 2 & 4
        self.assertAlmostEqual(sm_uu['pages'][0]['dimensions_mm'][0], 98.8, delta=0.3)
        self.assertAlmostEqual(sm_uu['pages'][1]['dimensions_mm'][1], 98.8, delta=0.3)
        for pg in sm_uu['pages']:
            self.assertGreaterEqual(pg['total_issues'], 1, f'page {pg["page_number"]} should detect near-edge text')

        # Box overlays in separations_viewer respect CropBox, Rotate=90 and UserUnit=2
        with pymupdf.open(rot_edge_pdf) as doc:
            p90 = doc[1]
            overlays = separations_viewer._extract_box_overlays(p90, 1.0, int(p90.rect.width), int(p90.rect.height))
            trim_ov = next(o for o in overlays if o['key'] == 'trimbox')
            self.assertAlmostEqual(trim_ov['width_mm'], 42.3, delta=0.3)
            self.assertAlmostEqual(trim_ov['height_mm'], 98.8, delta=0.3)
            self.assertAlmostEqual(trim_ov['coords'][0], 20.0, delta=0.5)
            self.assertAlmostEqual(trim_ov['coords'][2], 140.0, delta=0.5)

        # gwg_validator does not misclassify rotated TrimBox==MediaBox as explicit TrimBox
        rot_no_trim = self.root / 'rot_no_trim.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 100))
            pg.Rotate = 90
            pdf.save(rot_no_trim)
        gwg_checks = []
        with pymupdf.open(rot_no_trim) as doc:
            gwg_validator._check_geometry_and_boxes(doc, gwg_validator.GWG_STANDARDS['gwg_2015_sheetfed'], gwg_checks, job_data={'job_summary': {'bleed_status': 'NOT_REQUIRED'}})
        self.assertEqual(gwg_checks[0]['status'], 'WARNING')

        # hairline_fixer and geometry_fixer overwrite atomically and recurse into nested Form XObjects
        import geometry_fixer
        import hairline_fixer
        hf_pdf = self.root / 'nested_hairline.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            inner = pdf.make_stream(b'0.05 w 0 0 50 50 re S')
            inner.Type = pikepdf.Name.XObject
            inner.Subtype = pikepdf.Name.Form
            inner.BBox = [0, 0, 50, 50]
            outer = pdf.make_stream(b'/Inner Do')
            outer.Type = pikepdf.Name.XObject
            outer.Subtype = pikepdf.Name.Form
            outer.BBox = [0, 0, 100, 100]
            outer.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Inner=inner))
            pg.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Outer=outer))
            pg.Contents = pdf.make_stream(b'/Outer Do')
            pdf.save(hf_pdf)
        res_hf = hairline_fixer.fix_hairlines(hf_pdf, hf_pdf)
        self.assertTrue(res_hf['success'])
        self.assertEqual(res_hf['lines_fixed'], 1)
        res_geo = geometry_fixer.fix_pdf_boxes_and_bleed(hf_pdf, hf_pdf, target_bleed_mm=3.0)
        self.assertTrue(res_geo['success'])

        # 2. Corrupted custom_profiles.json does not crash profile loading and builtins cannot be mutated
        bad_profiles = self.root / 'custom_profiles.json'
        bad_profiles.write_text('{broken json', encoding='utf-8')
        orig_file = profile_manager.CUSTOM_PROFILES_FILE
        profile_manager.CUSTOM_PROFILES_FILE = bad_profiles
        try:
            self.assertEqual(profile_manager.load_custom_profiles(), [])
            p_copy = profile_manager.get_profile_by_id('OFFSET_300')
            p_copy['max_tac'] = 999
            self.assertEqual(profile_manager.get_profile_by_id('OFFSET_300')['max_tac'], 300)
        finally:
            profile_manager.CUSTOM_PROFILES_FILE = orig_file

    def test_prepress_marks_all_vector_qr_ctm_hairlines_and_rgb_shadings(self):
        from PIL import Image
        import color_converter
        import hairline_fixer
        import pdf_utils
        import traceability_engine

        # 1. Grayscale PNG QR bytes (never RGB) + vector 100% K QR in printer marks + Separation /All marks
        qr_png = traceability_engine.generate_traceability_qr_bytes('job_qr_1', base_url='https://example.test')
        with Image.open(io.BytesIO(qr_png)) as qr_img:
            self.assertEqual(qr_img.mode, 'L')

        src_pdf = self.root / 'marks_src.pdf'
        marks_pdf = self.root / 'marks_out.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            pg.TrimBox = [10, 10, 190, 190]
            pdf.save(src_pdf)

        res_pm = add_printer_marks_to_pdf(
            str(src_pdf),
            str(marks_pdf),
            slug_margin_mm=10.0,
            bleed_mm=3.0,
            job_id='job_qr_1',
            base_url='https://example.test',
        )
        self.assertTrue(res_pm['success'])

        with pymupdf.open(marks_pdf) as doc:
            # Vector QR + vector marks add zero RGB raster images
            self.assertEqual(doc[0].get_image_info(xrefs=True), [])

        with pikepdf.open(marks_pdf) as pike_doc:
            self.assertEqual(extract_pdf_spot_colors(pike_doc), [])
            self.assertEqual(pdf_utils.used_spot_names(pike_doc), set())
            found_all_sep = False
            for _p_idx, res in pdf_utils.iter_resources(pike_doc):
                for cs in (res.get('/ColorSpace') or {}).values():
                    if isinstance(cs, pikepdf.Array) and str(cs[0]) == '/Separation' and str(cs[1]) == '/All':
                        found_all_sep = True
            self.assertTrue(found_all_sep, 'Crop marks and registration targets must use /Separation /All')

        # 2. hairline_fixer scales strokes by active CTM and /UserUnit
        ctm_pdf = self.root / 'ctm_hairline.pdf'
        ctm_out = self.root / 'ctm_hairline_out.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            # Scaled 0.4x -> 0.40 w prints as 0.16 pt (< 0.25 pt hairline); unscaled 0.40 w stays 0.40 pt
            pg.Contents = pdf.make_stream(
                b'q 0.4 0 0 0.4 0 0 cm 0.40 w 0 0 50 50 re S Q '
                b'q 0.40 w 100 100 40 40 re S Q'
            )
            pdf.save(ctm_pdf)
        res_hf = hairline_fixer.fix_hairlines(ctm_pdf, ctm_out, hairline_threshold=0.25, target_width=0.30)
        self.assertTrue(res_hf['success'])
        self.assertEqual(res_hf['lines_fixed'], 1)
        with pikepdf.open(ctm_out) as out_doc:
            ops = [(str(op), [float(x) for x in args] if str(op) == 'w' else [])
                   for args, op in pikepdf.parse_content_stream(out_doc.pages[0])]
            w_vals = [vals[0] for name, vals in ops if name == 'w']
            self.assertIn(0.75, w_vals, f'Expected 0.30 / 0.4 = 0.75 w for CTM-scaled hairline, got {w_vals}')

        # 3. convert_rgb_vectors_to_cmyk converts RGB Shading gradients (FunctionType 2 & 0) to DeviceCMYK
        grad_pdf = self.root / 'rgb_grad.pdf'
        grad_out = self.root / 'rgb_grad_out.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            fn2 = pikepdf.Dictionary(
                FunctionType=2,
                Domain=pikepdf.Array([0, 1]),
                C0=pikepdf.Array([1.0, 0.0, 0.0]),
                C1=pikepdf.Array([0.0, 0.0, 1.0]),
                N=1,
            )
            sh2 = pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=pikepdf.Array([0, 0, 200, 0]),
                Function=fn2,
            )
            fn0 = pdf.make_stream(bytes([255, 0, 0, 0, 255, 0]))
            fn0.FunctionType = 0
            fn0.Domain = pikepdf.Array([0, 1])
            fn0.Range = pikepdf.Array([0, 1, 0, 1, 0, 1])
            fn0.Size = pikepdf.Array([2])
            fn0.BitsPerSample = 8
            sh0 = pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=pikepdf.Array([0, 100, 200, 100]),
                Function=fn0,
            )
            pg.Resources = pikepdf.Dictionary(Shading=pikepdf.Dictionary(SH1=sh2, SH2=sh0))
            pg.Contents = pdf.make_stream(b'/SH1 sh /SH2 sh')
            pdf.save(grad_pdf)

        dst_icc = Path(__file__).resolve().parent.parent / 'icc_profiles' / 'ISOcoated_v2_300_bas.icc'
        res_conv = color_converter.convert_rgb_vectors_to_cmyk(grad_pdf, dst_icc_path=dst_icc, output_path=grad_out)
        self.assertTrue(res_conv['success'], res_conv.get('errors'))
        self.assertEqual(res_conv['shadings_converted'], 2)
        with pikepdf.open(grad_out) as out_doc:
            shadings = out_doc.pages[0].Resources.Shading
            self.assertEqual(str(shadings.SH1.ColorSpace), '/DeviceCMYK')
            self.assertEqual(len(shadings.SH1.Function.C0), 4)
            self.assertEqual(str(shadings.SH2.ColorSpace), '/DeviceCMYK')
            self.assertEqual(len(shadings.SH2.Function.Range), 8)
            self.assertEqual(len(bytes(shadings.SH2.Function.read_bytes())), 8)

    def test_audit_safety_margin_rotate_indexed_shading_bg_qr_and_profiles(self):
        import color_converter
        import geometry_fixer
        import issue_viewer
        import pdf_graphics
        import profile_manager

        from preflight_engine import IntelliPrintEngine
        engine = IntelliPrintEngine()
        # 1. SAFETY_MARGIN_TRIMBOX on Rotate=90 must not double-rotate in issue_viewer
        rot_pdf = self.root / 'safety_rot90.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 300))
            pg.Rotate = 90
            pg.Resources = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
            )
            # Word near bottom-left in unrotated coordinates -> edge text in rotated page
            pg.Contents = pdf.make_stream(b'BT /F1 12 Tf 4 150 Td (BORDE) Tj ET')
            pdf.save(rot_pdf)

        rot_rep = engine.run_preflight(str(rot_pdf), 'OFFSET_300')
        sm_findings = [f for f in rot_rep.get('findings', []) if f.get('rule_id') == 'SAFETY_MARGIN_TRIMBOX']
        self.assertTrue(sm_findings, f'Expected SAFETY_MARGIN_TRIMBOX on rotated page, got {rot_rep.get("findings")}')
        sm_idx = rot_rep['findings'].index(sm_findings[0])
        rot_rep.setdefault('job_meta', {})['job_id'] = 'rot_sm'
        inspected = issue_viewer.inspect_finding(str(rot_pdf), rot_rep, sm_idx)
        self.assertEqual(inspected['location_status'], 'exact')
        reg = inspected['regions'][0]
        # Rotate=90 rotates unrotated left edge (x~4, mid y) -> top edge in visual space (small y < 0.15)
        self.assertLess(reg['y'], 0.25, f'Expected top-edge region on Rotate=90 page without double rotation, got {reg}')

        # 2. /Indexed colorspace must NOT unwrap index 0 as raw DeviceGray 0 g (false BLACK_TEXT_KNOCKOUT_100)
        idx_pdf = self.root / 'indexed_white.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            indexed_cs = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceGray, 1, pikepdf.String(b'\xff\x00')])
            pg.Resources = pikepdf.Dictionary(
                ColorSpace=pikepdf.Dictionary(CS1=indexed_cs),
                Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)),
            )
            pg.Contents = pdf.make_stream(b'/CS1 cs 0 scn BT /F1 12 Tf 40 100 Td (BLANCO) Tj ET')
            pdf.save(idx_pdf)
        idx_rep = engine.run_preflight(str(idx_pdf), 'OFFSET_300')
        ko_findings = [f for f in idx_rep.get('findings', []) if f.get('rule_id') == 'BLACK_TEXT_KNOCKOUT_100']
        self.assertEqual(ko_findings, [], 'Indexed palette index 0 (white) must not trigger BLACK_TEXT_KNOCKOUT_100')
        with pikepdf.open(idx_pdf) as pdoc:
            self.assertEqual(pdf_graphics.resolve_color_space(pikepdf.Name('/CS1'), pdoc.pages[0].Resources)[0], 'Indexed')

        # 3. RGB Shading with /Range (6) + /Background (3) updates both to 4 channels CMYK cleanly
        bg_pdf = self.root / 'rgb_grad_bg.pdf'
        bg_out = self.root / 'rgb_grad_bg_out.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            sh_bg = pikepdf.Dictionary(
                ShadingType=2,
                ColorSpace=pikepdf.Name.DeviceRGB,
                Coords=pikepdf.Array([0, 0, 200, 0]),
                Background=pikepdf.Array([1.0, 0.0, 0.0]),
                Function=pikepdf.Dictionary(
                    FunctionType=2,
                    Domain=pikepdf.Array([0, 1]),
                    Range=pikepdf.Array([0, 1, 0, 1, 0, 1]),
                    C0=pikepdf.Array([1.0, 0.0, 0.0]),
                    C1=pikepdf.Array([0.0, 0.0, 1.0]),
                    N=1,
                ),
            )
            pg.Resources = pikepdf.Dictionary(Shading=pikepdf.Dictionary(SB=sh_bg))
            pg.Contents = pdf.make_stream(b'/SB sh')
            pdf.save(bg_pdf)
        dst_icc = Path(__file__).resolve().parent.parent / 'icc_profiles' / 'ISOcoated_v2_300_bas.icc'
        res_bg = color_converter.convert_rgb_vectors_to_cmyk(bg_pdf, dst_icc_path=dst_icc, output_path=bg_out)
        self.assertTrue(res_bg['success'], res_bg.get('errors'))
        with pikepdf.open(bg_out) as bdoc:
            out_sh = bdoc.pages[0].Resources.Shading.SB
            self.assertEqual(len(out_sh.Background), 4)
            self.assertEqual(len(out_sh.Function.Range), 8)

        # 4. geometry_fixer respects inherited /MediaBox from parent /Pages node
        inh_pdf = self.root / 'inherited_mb.pdf'
        inh_out = self.root / 'inherited_mb_out.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(300, 300))
            pdf.Root.Pages.MediaBox = pikepdf.Array([0, 0, 300, 300])
            del pg['/MediaBox']
            pdf.save(inh_pdf)
        geometry_fixer.fix_pdf_boxes_and_bleed(inh_pdf, inh_out, target_bleed_mm=3.0)
        with pikepdf.open(inh_out) as gdoc:
            tb = [float(v) for v in gdoc.pages[0].trimbox]
            self.assertAlmostEqual(tb[2] - tb[0], 300.0, places=1)

        # 5. profile_manager rejects booleans disguised as numeric fields
        orig_file = profile_manager.CUSTOM_PROFILES_FILE
        profile_manager.CUSTOM_PROFILES_FILE = self.root / 'custom_bool_test.json'
        try:
            with self.assertRaises(ValueError):
                profile_manager.create_custom_profile({'name': 'BoolTest', 'max_tac': True})
        finally:
            profile_manager.CUSTOM_PROFILES_FILE = orig_file

    def test_pdf_checker_devicen_indexed_and_filename_sanitization(self):
        import pdf_checker
        import app as intelliprint_app

        # DeviceN array & Indexed base resolution
        devicen_cs = pikepdf.Array([
            pikepdf.Name.DeviceN,
            pikepdf.Array([pikepdf.Name.Cyan, pikepdf.Name('/PANTONE_485_C'), pikepdf.Name.Black]),
            pikepdf.Name.DeviceCMYK,
            pikepdf.Dictionary(),
        ])
        indexed_rgb = pikepdf.Array([
            pikepdf.Name.Indexed,
            pikepdf.Name.DeviceRGB,
            1,
            b'\xff\xff\xff\x00\x00\x00',
        ])
        self.assertEqual(pdf_checker.resolve_cs(devicen_cs, None), ('DeviceN', 'PANTONE_485_C'))
        self.assertEqual(pdf_checker.resolve_cs(indexed_rgb, None), ('DeviceRGB', None))

        sanitized = intelliprint_app.sanitize_download_filename('../../evil\r\n"quote".pdf', 'fallback.pdf')
        self.assertNotIn('\r', sanitized)
        self.assertNotIn('\n', sanitized)
        self.assertNotIn('/', sanitized)
        self.assertNotIn('"', sanitized)

    def test_job_manager_pending_authorization_filter_and_iter_resources(self):
        import json
        import zipfile
        import io
        import job_manager
        import pdf_utils

        jobs_dir = self.root / 'jm_jobs'
        jobs_dir.mkdir(parents=True, exist_ok=True)
        pdf_file = self.root / 'cmyk_only.pdf'
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(200, 200))
            pat = pdf.make_stream(b'0 0 10 10 re f')
            pat[pikepdf.Name.Type] = pikepdf.Name.Pattern
            pat[pikepdf.Name.PatternType] = 1
            pat[pikepdf.Name.PaintType] = 1
            pat[pikepdf.Name.TilingType] = 1
            pat[pikepdf.Name.BBox] = pikepdf.Array([0, 0, 10, 10])
            pat[pikepdf.Name.XStep] = 10
            pat[pikepdf.Name.YStep] = 10
            pat[pikepdf.Name.Resources] = pikepdf.Dictionary(
                ColorSpace=pikepdf.Dictionary(CS_PAT=pikepdf.Name.DeviceRGB)
            )
            pg.Resources = pikepdf.Dictionary(Pattern=pikepdf.Dictionary(P1=pat))
            pdf.save(pdf_file)

        with pikepdf.open(pdf_file) as pdf:
            visited_cs = [res.get('/ColorSpace') for _, res in pdf_utils.iter_resources(pdf) if '/ColorSpace' in res]
            self.assertTrue(any('/CS_PAT' in cs for cs in visited_cs))

        manifest = {
            'job_meta': {
                'job_id': 'a1b2c3d4',
                'filename': 'sample.pdf',
                'cmyk_converted_pdf_path': str(pdf_file),
            },
            'job_summary': {'pages': 1},
            'triple_result': {
                'technical': {'errors_count': 0, 'warnings_count': 0},
                'production': {'status': 'CONFORME'},
                'release': {'status': 'PENDING_AUTHORIZATION', 'operator': 'Ikasle'},
            },
        }
        (jobs_dir / 'a1b2c3d4.json').write_text(json.dumps(manifest), encoding='utf-8')
        pending_res = job_manager.list_managed_jobs(jobs_dir=jobs_dir, status_filter='pending')
        pending_jobs = pending_res['jobs']
        self.assertEqual(len(pending_jobs), 1)
        self.assertEqual(pending_jobs[0]['job_id'], 'a1b2c3d4')

        pkg_bytes, _pkg_name = job_manager.build_production_package('a1b2c3d4', jobs_dir=jobs_dir)
        with zipfile.ZipFile(io.BytesIO(pkg_bytes), 'r') as zf:
            self.assertIn('01_Arte_Final_Impresion/IntelliPrint_sample_FINAL.pdf', zf.namelist())
            manifest_txt = zf.read('MANIFIESTO_PRODUCCION.txt').decode('utf-8')
            self.assertIn('Ikasle', manifest_txt)

    def test_hotfolder_icc_resolution_and_color_converter_no_partial_write(self):
        from unittest.mock import patch
        from PIL import Image
        import io
        import hotfolder_engine
        import color_converter
        from icc_manager import ICC_DIR

        icc_path, icc_name = hotfolder_engine._resolve_hotfolder_cmyk_icc(
            {'id': 'PERIODICO_TAC240', 'name': 'Prensa', 'destination': 'Rotativa', 'max_tac': 240},
            ICC_DIR,
        )
        self.assertEqual(icc_name, 'PSOuncoated_v3_FOGRA52.icc')
        self.assertTrue(icc_path.exists())

        coated_path, coated_name = hotfolder_engine._resolve_hotfolder_cmyk_icc(
            {'id': 'OFFSET_300', 'name': 'Offset', 'destination': 'Estucado', 'max_tac': 300},
            ICC_DIR,
        )
        self.assertIn(coated_name, ('ISOcoated_v2_eci.icc', 'ISOcoated_v2_300_bas.icc', 'PSOcoated_v3.icc'))
        self.assertTrue(coated_path.exists())

        # Failed image conversion must NOT create a partial output file
        src_pdf = self.root / 'rgb_partial_src.pdf'
        out_pdf = self.root / 'rgb_partial_out.pdf'
        img_buf = io.BytesIO()
        Image.new('RGB', (16, 16), (255, 0, 0)).save(img_buf, format='PNG')
        with pymupdf.open() as doc:
            pg = doc.new_page(width=100, height=100)
            pg.insert_image(pymupdf.Rect(10, 10, 50, 50), stream=img_buf.getvalue())
            doc.save(src_pdf)

        with patch.object(color_converter, '_image_to_cmyk_bytes', side_effect=ValueError('boom')):
            res = color_converter.convert_rgb_images_to_cmyk(src_pdf, dst_icc_path=coated_path, output_path=out_pdf)
        self.assertFalse(res['success'])
        self.assertFalse(out_pdf.exists(), 'Partial output PDF must not be written when errors occur')

    def test_thin_vertical_trim_border_detected_as_bleed_error(self):
        import preflight_engine

        card_pdf = self.root / 'thin_frame_bleed.pdf'
        with pymupdf.open() as doc:
            # 105x75mm media, 85x55mm trim centered (10mm margins)
            mm = 72.0 / 25.4
            pg = doc.new_page(width=105 * mm, height=75 * mm)
            trim = pymupdf.Rect(10 * mm, 10 * mm, 95 * mm, 65 * mm)
            pg.set_trimbox(trim)
            pg.set_bleedbox(pymupdf.Rect(7 * mm, 7 * mm, 98 * mm, 68 * mm))
            # Thin 0.5pt black filled border along left/right/top/bottom trim edges on white background
            pg.draw_rect(pymupdf.Rect(trim.x0, trim.y0, trim.x0 + 0.5, trim.y1), color=None, fill=(0, 0, 0))
            pg.draw_rect(pymupdf.Rect(trim.x1 - 0.5, trim.y0, trim.x1, trim.y1), color=None, fill=(0, 0, 0))
            pg.draw_rect(pymupdf.Rect(trim.x0, trim.y0, trim.x1, trim.y0 + 0.5), color=None, fill=(0, 0, 0))
            pg.draw_rect(pymupdf.Rect(trim.x0, trim.y1 - 0.5, trim.x1, trim.y1), color=None, fill=(0, 0, 0))
            doc.save(card_pdf)

        with pymupdf.open(card_pdf) as doc:
            elems = preflight_engine.detect_page_edge_elements(doc[0])
            self.assertTrue(any(e['touches'].get('left') for e in elems), 'Left vertical trim border must be detected')
            self.assertTrue(any(e['touches'].get('right') for e in elems), 'Right vertical trim border must be detected')
            self.assertTrue(any(e['touches'].get('top') for e in elems), 'Top trim border must be detected')
            self.assertTrue(any(e['touches'].get('bottom') for e in elems), 'Bottom trim border must be detected')

        # Also verify 0-width stroked frame on TrimBox triggers all 4 edges
        stroke_pdf = self.root / 'zero_stroke_frame.pdf'
        with pymupdf.open() as doc:
            mm = 72.0 / 25.4
            pg = doc.new_page(width=105 * mm, height=75 * mm)
            trim = pymupdf.Rect(10 * mm, 10 * mm, 95 * mm, 65 * mm)
            pg.set_trimbox(trim)
            pg.set_bleedbox(pymupdf.Rect(7 * mm, 7 * mm, 98 * mm, 68 * mm))
            pg.draw_rect(trim, color=(0, 0, 0), width=0.0)
            doc.save(stroke_pdf)

        with pymupdf.open(stroke_pdf) as doc:
            elems = preflight_engine.detect_page_edge_elements(doc[0])
            for side in ('left', 'right', 'top', 'bottom'):
                self.assertTrue(any(e['touches'].get(side) for e in elems), f'0w stroked frame must trigger {side}')

        # Exterior color-bar swatches above TrimBox must NOT spoof left/right bleed extensions
        bar_pdf = self.root / 'colorbar_spoof.pdf'
        with pymupdf.open() as doc:
            mm = 72.0 / 25.4
            pg = doc.new_page(width=74 * mm, height=73 * mm)
            trim = pymupdf.Rect(9.4 * mm, 13.6 * mm, 64.4 * mm, 63.6 * mm)
            pg.set_trimbox(trim)
            pg.set_bleedbox(pymupdf.Rect(7.4 * mm, 11.6 * mm, 66.4 * mm, 65.6 * mm))
            # 2mm blue background filling BleedBox + exterior color-bar patch crossing trim.x0 at y=0..4mm
            pg.draw_rect(pg.bleedbox, color=None, fill=(0.0, 0.5, 0.8))
            pg.draw_rect(pymupdf.Rect(6.0 * mm, 0.5 * mm, 11.0 * mm, 4.5 * mm), color=None, fill=(0.2, 0.2, 0.2))
            doc.save(bar_pdf)

        with pymupdf.open(bar_pdf) as doc:
            elems = preflight_engine.detect_page_edge_elements(doc[0])
            left_exts = [e['exts']['left'] for e in elems if e['exts']['left'] is not None]
            self.assertTrue(left_exts)
            self.assertLess(max(left_exts), 2.5)

    def test_issue_viewer_bleed_boxes_point_outward_and_explain_all_rules(self):
        import issue_locations
        import issue_viewer

        mm = 72.0 / 25.4
        pdf_path = self.root / 'outward_bleed_viewer.pdf'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=74 * mm, height=73 * mm)
            trim = pymupdf.Rect(9.4 * mm, 13.6 * mm, 64.4 * mm, 63.6 * mm)
            pg.set_trimbox(trim)
            pg.set_bleedbox(pymupdf.Rect(7.4 * mm, 11.6 * mm, 66.4 * mm, 65.6 * mm))
            pg.draw_rect(pg.bleedbox, color=None, fill=(0.0, 0.5, 0.8))
            doc.save(pdf_path)

        with pymupdf.open(pdf_path) as doc:
            pg = doc[0]
            finding = {
                'page': 1,
                'rule_id': 'BLEED_GEOMETRY_3MM',
                'title': 'Sangrado insuficiente en pág 1',
                'message': 'Falta sangrado en borde: izquierdo (2.0 mm), superior (2.0 mm), derecho (2.0 mm), inferior (2.0 mm).',
            }
            boxes = issue_locations.locate_finding(pg, finding, {})
            self.assertEqual(len(boxes), 4)
            trim = pg.trimbox
            # Left box must sit OUTSIDE trim.x0 ([trim.x0 - 3mm, trim.x0])
            left_box = boxes[0]
            self.assertLess(left_box[0], trim.x0)
            self.assertAlmostEqual(left_box[2], trim.x0, places=2)
            # Top box must sit OUTSIDE trim.y0 ([trim.y0 - 3mm, trim.y0])
            top_box = boxes[1]
            self.assertLess(top_box[1], trim.y0)
            self.assertAlmostEqual(top_box[3], trim.y0, places=2)

        for rule_id in (
            'BLEED_GEOMETRY_3MM', 'PRINTER_MARKS_MISSING', 'SAFETY_MARGIN_TRIMBOX',
            'DOCUMENT_OUTPUT_ICC', 'SOURCE_COLOR_DIAGNOSTIC', 'PRINT_IMAGE_EFFECTIVE_PPI',
            'MAX_INK_COVERAGE', 'USED_FONTS_EMBEDDED', 'HAIRLINE_DETECTED',
            'BLACK_TEXT_KNOCKOUT_100', 'WHITE_OVERPRINT', 'BARCODE_COLOR',
        ):
            exp = issue_viewer.explain_finding({'rule_id': rule_id})
            self.assertTrue(exp['why'], rule_id)
            self.assertTrue(exp['solution'], rule_id)

    def test_version_history_reports_real_trim_dimensions_mm(self):
        import version_history

        mm = 72.0 / 25.4
        pdf_path = self.root / 'trim_with_marks.pdf'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=74 * mm, height=73 * mm)
            pg.set_trimbox(pymupdf.Rect(9.5 * mm, 11.5 * mm, 64.5 * mm, 61.5 * mm))
            doc.save(pdf_path)

        with pymupdf.open(pdf_path) as doc:
            self.assertEqual(version_history._page_trim_mm(doc[0]), [55.0, 50.0])

    def test_manual_trim_and_bleed_box_editor(self):
        import geometry_fixer

        mm = 72.0 / 25.4
        src = self.root / 'box_src.pdf'
        out = self.root / 'box_out.pdf'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=74 * mm, height=73 * mm)
            pg.set_trimbox(pymupdf.Rect(9.5 * mm, 11.5 * mm, 64.5 * mm, 61.5 * mm))
            doc.save(src)

        info_before = geometry_fixer.get_pdf_boxes_info(str(src))
        self.assertEqual(info_before['trim_mm'], [55.0, 50.0])

        geometry_fixer.set_custom_pdf_boxes(str(src), str(out), trim_width_mm=50.0, trim_height_mm=45.0, bleed_mm=3.0)
        info_after = geometry_fixer.get_pdf_boxes_info(str(out))
        self.assertEqual(info_after['trim_mm'], [50.0, 45.0])
        self.assertEqual(info_after['bleed_mm'], [56.0, 51.0])
        self.assertEqual(info_after['suggested_bleed_mm'], 3.0)

    def test_list_managed_jobs_includes_cloud_snapshots_and_owner_filter(self):
        import time
        import job_manager

        empty_jobs_dir = self.root / 'empty_jobs'
        empty_jobs_dir.mkdir(parents=True, exist_ok=True)
        now_ts = int(time.time())
        snapshots = [
            {
                'job_id': 'a1b2c3d4',
                'filename': 'tarjeta_ana.pdf',
                'updated_at': now_ts,
                'job_data': {
                    'job_meta': {
                        'job_id': 'a1b2c3d4',
                        'filename': 'tarjeta_ana.pdf',
                        'uploaded_by': 'ana01',
                        'uploaded_by_name': 'Ana López',
                        'last_activity_timestamp': now_ts,
                    },
                    'job_summary': {'pages': 2, 'profile_name': 'Offset 300'},
                    'triple_result': {'release': {'status': 'PENDING'}, 'technical': {'errors_count': 0}},
                },
            },
            {
                'job_id': 'e5f6a7b8',
                'filename': 'poster_luis.pdf',
                'updated_at': now_ts - 60,
                'job_data': {
                    'job_meta': {
                        'job_id': 'e5f6a7b8',
                        'filename': 'poster_luis.pdf',
                        'uploaded_by': 'luis02',
                        'uploaded_by_name': 'Luis Pérez',
                        'last_activity_timestamp': now_ts - 60,
                    },
                    'job_summary': {'pages': 1, 'profile_name': 'Digital'},
                    'triple_result': {'release': {'status': 'AUTHORIZED'}, 'technical': {'errors_count': 0}},
                },
            },
        ]

        all_res = job_manager.list_managed_jobs(empty_jobs_dir, cloud_snapshots=snapshots)
        self.assertEqual(all_res['total'], 2)
        self.assertEqual(all_res['jobs'][0]['job_id'], 'a1b2c3d4')
        self.assertEqual(all_res['jobs'][0]['storage_source'], 'cloud')
        self.assertEqual(all_res['jobs'][0]['uploaded_by_name'], 'Ana López')

        ana_res = job_manager.list_managed_jobs(empty_jobs_dir, owner_username='ana01', cloud_snapshots=snapshots)
        self.assertEqual(ana_res['total'], 1)
        self.assertEqual(ana_res['jobs'][0]['job_id'], 'a1b2c3d4')

    def test_separations_tac_color_and_dot_gain(self):
        import numpy as np
        from PIL import Image
        import separations_viewer

        img = Image.new('RGB', (4, 4), (200, 200, 200))
        tac = np.full((4, 4), 350.0, dtype=np.float32)
        out_green = separations_viewer._apply_tac_heatmap(img, tac, 300, tac_color='green')
        px = np.asarray(out_green)[0, 0]
        self.assertGreater(int(px[1]), int(px[0]) + 100)

        out_hex = separations_viewer._apply_tac_heatmap(img, tac, 300, tac_color='#2979ff')
        px_hex = np.asarray(out_hex)[0, 0]
        self.assertGreater(int(px_hex[2]), int(px_hex[0]) + 100)

        mid = Image.new('RGB', (4, 4), (128, 128, 128))
        out_low_gain = separations_viewer.apply_substrate_simulation(mid, paper_type='coated', dot_gain_pct=14)
        out_high_gain = separations_viewer.apply_substrate_simulation(mid, paper_type='coated', dot_gain_pct=28)
        self.assertNotEqual(int(np.asarray(out_low_gain)[0, 0, 0]), int(np.asarray(out_high_gain)[0, 0, 0]))

    def test_barcode_fix_preserves_1d_code_even_when_digits_reclassify_after_quiet_zone(self):
        import barcode_engine

        src = self.root / 'ean33_rich_black.pdf'
        out = self.root / 'ean33_fixed.pdf'
        with pymupdf.open() as doc:
            page = doc.new_page(width=300, height=300)
            x0, y0, bar_h = 80.0, 100.0, 65.0
            for i in range(95):
                if (i * 7 + 3) % 11 < 5:
                    page.draw_rect(pymupdf.Rect(x0 + i * 1.0, y0, x0 + i * 1.0 + 0.9, y0 + bar_h), fill=(0.11, 0.10, 0.10), color=None)
            page.insert_text(pymupdf.Point(x0, y0 + bar_h + 10), '9 788454 545412', fontsize=8, color=(0.11, 0.10, 0.10))
            doc.save(src)

        res = barcode_engine.fix_barcodes_in_pdf(src, out, force_pure_k=True, add_quiet_zone=True)
        self.assertEqual(res['status'], 'success')
        self.assertEqual(res['codes_fixed'], 1)
        verified = barcode_engine.inspect_barcodes_in_pdf(out)
        self.assertEqual(verified['errors_count'], 0)
        self.assertGreaterEqual(len(verified['findings']), 1)

    def test_barcode_fix_handles_rotated_cropped_and_rgb_transparency_group(self):
        import pikepdf
        import barcode_engine

        for rot in (90, 180, 270):
            src = self.root / f'bar_rot_{rot}.pdf'
            out = self.root / f'bar_rot_{rot}_out.pdf'
            with pymupdf.open() as doc:
                pg = doc.new_page(width=400, height=600)
                pg.set_mediabox(pymupdf.Rect(-20, -20, 400, 600))
                pg.set_cropbox(pymupdf.Rect(0, 0, 380, 580))
                pg.draw_rect(pymupdf.Rect(60, 180, 200, 300), fill=(0.76, 0.78, 0.80), color=None)
                x0, y0, bar_h = 80.0, 200.0, 65.0
                for i in range(95):
                    if (i * 7 + 3) % 11 < 5:
                        pg.draw_rect(pymupdf.Rect(x0 + i * 1.0, y0, x0 + i * 1.0 + 0.9, y0 + bar_h), fill=(0.1, 0.1, 0.1), color=None)
                pg.set_rotation(rot)
                doc.save(src)

            with pikepdf.open(src, allow_overwriting_input=True) as pdf:
                srgb = open('icc_profiles/sRGB2014.icc', 'rb').read()
                st = pdf.make_stream(srgb)
                st[pikepdf.Name.N] = 3
                pdf.pages[0][pikepdf.Name.Group] = pdf.make_indirect(pikepdf.Dictionary(
                    Type=pikepdf.Name.Group, S=pikepdf.Name.Transparency,
                    CS=pikepdf.Array([pikepdf.Name.ICCBased, st])
                ))
                pdf.save(src)

            res = barcode_engine.fix_barcodes_in_pdf(src, out, force_pure_k=True, add_quiet_zone=True)
            self.assertEqual(res['status'], 'success')
            self.assertEqual(res['codes_fixed'], 1)
            with pikepdf.open(out) as pk_out:
                self.assertEqual(pk_out.pages[0].Group.CS, pikepdf.Name.DeviceCMYK)
            after = barcode_engine.inspect_barcodes_in_pdf(out)
            self.assertEqual(after['errors_count'], 0)
            self.assertGreaterEqual(len(after['findings']), 1)
            self.assertTrue(after['findings'][0]['color_analysis']['is_pure_k'])

    def test_barcode_fix_preserves_digits_on_white_and_tinted_backgrounds(self):
        import numpy as np
        import barcode_engine

        # 1. White paper: quiet zone must be detected as clean (True) and digits never sliced or duplicated
        src_white = self.root / 'ean_white.pdf'
        out_white = self.root / 'ean_white_out.pdf'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=300, height=300)
            x0, y0 = 90.0, 100.0
            for i in range(95):
                is_guard = i in (0, 2, 46, 48, 92, 94)
                bar_h = 68.0 if is_guard else 61.0
                if is_guard or ((i * 7 + 3) % 11 < 5 and i not in (1, 45, 47, 49, 93)):
                    pg.draw_rect(pymupdf.Rect(x0 + i * 0.95, y0, x0 + i * 0.95 + 0.85, y0 + bar_h), fill=(0.11, 0.10, 0.10), color=None)
            pg.insert_text(pymupdf.Point(x0 - 8.0, y0 + 69.0), '9', fontsize=8.5, fontname='helv', color=(0.11, 0.10, 0.10))
            pg.insert_text(pymupdf.Point(x0 + 5.0, y0 + 69.0), '788454', fontsize=8.5, fontname='helv', color=(0.11, 0.10, 0.10))
            pg.insert_text(pymupdf.Point(x0 + 49.0, y0 + 69.0), '545452', fontsize=8.5, fontname='helv', color=(0.11, 0.10, 0.10))
            doc.save(src_white)

        insp = barcode_engine.inspect_barcodes_in_pdf(src_white)
        self.assertTrue(insp['findings'][0]['color_analysis']['has_quiet_zone'])
        barcode_engine.fix_barcodes_in_pdf(src_white, out_white, force_pure_k=True, add_quiet_zone=True)
        with pymupdf.open(out_white) as doc_out:
            # Inserted CMYK barcode image must use pure /DeviceCMYK (not ICCBased) so Acrobat won't convert 100% K to CMY
            with pikepdf.open(out_white) as pk_out:
                xobjs = pk_out.pages[0].get('/Resources', {}).get('/XObject', {})
                img_cs = [xo.get('/ColorSpace') for xo in xobjs.values() if str(xo.get('/Subtype')) == '/Image']
                self.assertIn(pikepdf.Name.DeviceCMYK, img_cs)
                self.assertFalse(any(isinstance(cs, pikepdf.Array) and str(cs[0]) == '/ICCBased' for cs in img_cs))
            words_after = [w[4] for w in doc_out[0].get_text('words')]
            self.assertEqual(words_after.count('9'), 1)
            self.assertEqual(words_after.count('788454'), 1)
            self.assertEqual(words_after.count('545452'), 1)
            # Leading digit '9' pixels to the left of the bars remain untouched and complete
            pix_9 = doc_out[0].get_pixmap(clip=pymupdf.Rect(x0 - 9.0, y0 + 59.0, x0 - 2.0, y0 + 72.0), colorspace=pymupdf.csGRAY)
            self.assertLess(int(np.min(np.frombuffer(pix_9.samples, dtype=np.uint8))), 120)

        # 2. Tinted background with outlined/vector dark digits below bars: quiet zone clears background but keeps digits
        src_tint = self.root / 'ean_tinted_outlined.pdf'
        out_tint = self.root / 'ean_tinted_outlined_out.pdf'
        with pymupdf.open() as doc:
            pg = doc.new_page(width=300, height=300)
            pg.draw_rect(pymupdf.Rect(60, 70, 220, 200), fill=(0.76, 0.78, 0.80), color=None)
            x0, y0 = 90.0, 100.0
            for i in range(95):
                is_guard = i in (0, 2, 46, 48, 92, 94)
                bar_h = 68.0 if is_guard else 61.0
                if is_guard or ((i * 7 + 3) % 11 < 5 and i not in (1, 45, 47, 49, 93)):
                    pg.draw_rect(pymupdf.Rect(x0 + i * 0.95, y0, x0 + i * 0.95 + 0.85, y0 + bar_h), fill=(0.11, 0.10, 0.10), color=None)
            # Simulate outlined vector digits below bars (not PDF text words)
            for dx in (5.0, 14.0, 23.0, 50.0, 59.0, 68.0):
                pg.draw_rect(pymupdf.Rect(x0 + dx, y0 + 64.0, x0 + dx + 4.0, y0 + 70.5), fill=(0.08, 0.08, 0.08), color=None)
            doc.save(src_tint)

        insp_t = barcode_engine.inspect_barcodes_in_pdf(src_tint)
        self.assertFalse(insp_t['findings'][0]['color_analysis']['has_quiet_zone'])
        barcode_engine.fix_barcodes_in_pdf(src_tint, out_tint, force_pure_k=True, add_quiet_zone=True)
        with pymupdf.open(out_tint) as doc_tout:
            pix_digits = doc_tout[0].get_pixmap(clip=pymupdf.Rect(x0 + 4.0, y0 + 64.5, x0 + 73.0, y0 + 70.5), colorspace=pymupdf.csGRAY)
            self.assertLess(int(np.min(np.frombuffer(pix_digits.samples, dtype=np.uint8))), 80)

    def test_hairline_fixer_skips_strokes_inside_barcodes(self):
        import hairline_fixer

        src = self.root / 'bar_plus_hairline.pdf'
        out = self.root / 'bar_plus_hairline_out.pdf'
        # Vector 1D barcode with thin 0.15 w stroked bars (re B), plus an outer 0.12 w frame outside barcode
        cmds = [b'q 0 0 0 1 k 0 0 0 1 K 0.15 w']
        x0, y0 = 80.0, 120.0
        for i in range(95):
            if (i * 7 + 3) % 11 < 5:
                x = x0 + i * 0.95
                cmds.append(f'{x:.2f} {y0:.2f} 0.85 60.0 re B'.encode('ascii'))
        cmds.append(b'Q')
        # Outer frame hairline far outside barcode
        cmds.append(b'q 0 0 0 1 K 0.12 w 10 10 280 280 re S Q')
        with pikepdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(300, 300))
            pg.Contents = pdf.make_stream(b' '.join(cmds))
            pdf.save(src)

        res = hairline_fixer.fix_hairlines(src, out, hairline_threshold=0.25, target_width=0.30)
        self.assertTrue(res['success'])
        self.assertEqual(res['lines_fixed'], 1)
        with pikepdf.open(out) as pdf:
            w_vals = [float(ops[0]) for ops, op in pikepdf.parse_content_stream(pdf.pages[0]) if str(op) == 'w']
        self.assertIn(0.15, w_vals)
        self.assertIn(0.3, w_vals)

    def test_cip3_calculate_allows_preserved_spot_colors_without_failing(self):
        import app
        from fastapi.testclient import TestClient

        src = self.root / 'spot_cip3.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(200, 200))
            tint = pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0] * 4, C1=[1, 0, 0, 0], N=1)
            page.Resources = pikepdf.Dictionary(ColorSpace=pikepdf.Dictionary(
                Spot=pikepdf.Array([pikepdf.Name.Separation, pikepdf.Name('/Pantone2727C'), pikepdf.Name.DeviceCMYK, tint])
            ))
            page.Contents = pdf.make_stream(b'/Spot cs 1 scn 20 20 120 120 re f')
            pdf.save(src)

        client = TestClient(app.app)
        with open(src, 'rb') as fh:
            check_res = client.post('/api/check', files={'file': ('spot_cip3.pdf', fh, 'application/pdf')})
        self.assertEqual(check_res.status_code, 200)
        job_id = check_res.json()['job_meta']['job_id']

        cip3_res = client.post(f'/api/cip3/calculate/{job_id}', json={'num_zones': 16, 'run_length': 500, 'paper_type': 'coated'})
        self.assertEqual(cip3_res.status_code, 200)
        payload = cip3_res.json()
        self.assertTrue(payload.get('download_ppf_url'))
        self.assertTrue(payload.get('download_pdf_url'))
        self.assertIn('Tintas planas conservadas', payload.get('ppf_skipped_reason') or '')
        spot_inks = payload.get('spot_inks') or []
        self.assertEqual(len(spot_inks), 1)
        self.assertEqual(spot_inks[0]['name'], 'Pantone2727C')
        self.assertGreater(spot_inks[0]['coverage_pct'], 20.0)
        self.assertEqual(payload['coverage_summary']['c'], 0.0)
        self.assertIn('Pantone2727C', payload['zones'][4]['spots'])

        ppf_res = client.get(payload['download_ppf_url'])
        self.assertEqual(ppf_res.status_code, 200)
        ppf_text = ppf_res.content.decode('ascii', errors='ignore')
        self.assertIn('/CIP3PreviewImageComponents 5 def', ppf_text)
        self.assertIn('(Pantone2727C)', ppf_text)

    def test_barcode_inspect_pure_k_with_output_intent_is_ok_and_rich_black_is_error(self):
        import barcode_engine
        import icc_manager

        pure_pdf = self.root / 'pure_k_oi.pdf'
        rich_pdf = self.root / 'rich_k_oi.pdf'
        x0, y0 = 80.0, 120.0
        for target_pdf, color_cmd in (
            (pure_pdf, b'0 0 0 1 k'),
            (rich_pdf, b'0.6 0.5 0.5 1 k'),
        ):
            cmds = [b'q', color_cmd]
            for i in range(95):
                if (i * 7 + 3) % 11 < 5:
                    x = x0 + i * 0.95
                    cmds.append(f'{x:.2f} {y0:.2f} 0.85 65.0 re f'.encode('ascii'))
            cmds.append(b'Q')
            with pikepdf.new() as pdf:
                pg = pdf.add_blank_page(page_size=(300, 300))
                pg.Contents = pdf.make_stream(b' '.join(cmds))
                pdf.save(target_pdf)
            icc_manager.apply_icc_to_pdf(target_pdf, 'ISOcoated_v2_300_bas.icc')

        pure_res = barcode_engine.inspect_barcodes_in_pdf(pure_pdf)
        self.assertEqual(pure_res['errors_count'], 0)
        self.assertEqual(pure_res['findings'][0]['status'], 'OK')
        self.assertTrue(pure_res['findings'][0]['color_analysis']['is_pure_k'])
        self.assertEqual(pure_res['findings'][0]['color_analysis']['c_pct'], 0.0)

        rich_res = barcode_engine.inspect_barcodes_in_pdf(rich_pdf)
        self.assertEqual(rich_res['errors_count'], 1)
        self.assertEqual(rich_res['findings'][0]['status'], 'ERROR')
        self.assertTrue(rich_res['findings'][0]['color_analysis']['is_rich_black'])

    def test_download_pdf_supports_inline_disposition_for_client_approval_iframe(self):
        import app
        from fastapi.testclient import TestClient

        src = self.root / 'approval_preview.pdf'
        with pymupdf.open() as doc:
            doc.new_page(width=200, height=200)
            doc.save(src)

        client = TestClient(app.app)
        with open(src, 'rb') as fh:
            check_res = client.post('/api/check', files={'file': ('approval_preview.pdf', fh, 'application/pdf')})
        self.assertEqual(check_res.status_code, 200)
        job_id = check_res.json()['job_meta']['job_id']

        dl_inline = client.get(f'/api/download-pdf/{job_id}?inline=1')
        self.assertEqual(dl_inline.status_code, 200)
        self.assertTrue(dl_inline.headers.get('content-disposition', '').startswith('inline;'))

        dl_att = client.get(f'/api/download-pdf/{job_id}')
        self.assertEqual(dl_att.status_code, 200)
        self.assertTrue(dl_att.headers.get('content-disposition', '').startswith('attachment;'))

    def test_cip3_paper_type_changes_consumption_and_caches_sheet_download(self):
        import app
        from fastapi.testclient import TestClient

        src = self.root / 'cip3_paper_test.pdf'
        with pymupdf.open() as doc:
            page = doc.new_page(width=200, height=200)
            page.draw_rect(pymupdf.Rect(20, 20, 180, 180), color=(0, 0, 0), fill=(0, 0, 0))
            doc.save(src)

        client = TestClient(app.app)
        with open(src, 'rb') as fh:
            check_res = client.post('/api/check', files={'file': ('cip3_paper_test.pdf', fh, 'application/pdf')})
        self.assertEqual(check_res.status_code, 200)
        job_id = check_res.json()['job_meta']['job_id']

        coated_res = client.post(
            f'/api/cip3/calculate/{job_id}',
            json={'num_zones': 16, 'run_length': 500, 'paper_type': 'coated', 'source': 'auto'},
        )
        self.assertEqual(coated_res.status_code, 200)
        coated_data = coated_res.json()
        self.assertEqual(coated_data['paper_film_weight_g_m2'], 1.2)

        news_res = client.post(
            f'/api/cip3/calculate/{job_id}',
            json={'num_zones': 16, 'run_length': 500, 'paper_type': 'newspaper', 'source': 'auto'},
        )
        self.assertEqual(news_res.status_code, 200)
        news_data = news_res.json()
        self.assertEqual(news_data['paper_film_weight_g_m2'], 0.85)
        self.assertLess(news_data['ink_consumption']['total_g'], coated_data['ink_consumption']['total_g'])

        pdf_res = client.get(f'/api/cip3/download/pdf/{job_id}?num_zones=16&run_length=500&paper_type=newspaper')
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.headers.get('content-type'), 'application/pdf')

    def test_verify_press_operator_reports_real_k_plus_spot_plates_instead_of_4c(self):
        import app
        import pikepdf
        from fastapi.testclient import TestClient
        from separations_viewer import detect_active_ink_plates

        src = self.root / 'k_plus_pantone.pdf'
        with pikepdf.Pdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(200, 200))
            tint_fn = pikepdf.Dictionary({
                '/FunctionType': 2,
                '/Domain': pikepdf.Array([0, 1]),
                '/C0': pikepdf.Array([0, 0, 0, 0]),
                '/C1': pikepdf.Array([0.0, 0.9, 0.85, 0.0]),
                '/N': 1,
            })
            cs_spot = pikepdf.Array([
                pikepdf.Name('/Separation'),
                pikepdf.Name('/PANTONE 1797 PC'),
                pikepdf.Name('/DeviceCMYK'),
                pdf.make_indirect(tint_fn),
            ])
            page.Resources = pikepdf.Dictionary({
                '/ColorSpace': pikepdf.Dictionary({'/CS1': pdf.make_indirect(cs_spot)}),
            })
            stream = b'0 0 0 1 k 20 20 60 60 re f /CS1 cs 1 scn 110 20 60 60 re f\n'
            page.Contents = pdf.make_stream(stream)
            pdf.save(src)

        # Also verify faint 1% CMY noise (e.g. ICC rounding) does not trigger false 4C plates
        noisy_src = self.root / 'k_plus_pantone_faint_noise.pdf'
        with pikepdf.open(src) as pdf:
            page = pdf.pages[0]
            old_stream = page.Contents.read_bytes()
            page.Contents = pdf.make_stream(old_stream + b'0.01 0.01 0.01 0 k 10 10 2 2 re f\n')
            pdf.save(noisy_src)
        noisy_plates = detect_active_ink_plates(noisy_src)
        self.assertEqual(noisy_plates['process_plates'], ['K'])
        self.assertEqual(noisy_plates['spot_plates'], ['PANTONE 1797 PC'])

        plates = detect_active_ink_plates(src)
        self.assertEqual(plates['process_plates'], ['K'])
        self.assertEqual(plates['spot_plates'], ['PANTONE 1797 PC'])

        client = TestClient(app.app)
        with open(src, 'rb') as fh:
            check_res = client.post('/api/check', files={'file': ('k_plus_pantone.pdf', fh, 'application/pdf')})
        self.assertEqual(check_res.status_code, 200)
        job_id = check_res.json()['job_meta']['job_id']

        verify_res = client.get(f'/verify/{job_id}')
        self.assertEqual(verify_res.status_code, 200)
        html = verify_res.text
        self.assertIn('Negro (K) + Tinta Plana: PANTONE 1797 PC (2 Cuerpos)', html)
        self.assertIn('1C + 1P', html)
        self.assertNotIn('CMYK (4 Cuerpos)', html)
        self.assertNotIn('>4C<', html)

        # InDesign PDF/X-4 realistic case: OutputIntents + Transparency Group ICCBased(FOGRA39)
        # + /Separation /All crop marks + slug CMYK color bars outside BleedBox -> still only K + Spot!
        from unittest import mock
        from traceability_engine import get_press_operator_data, render_press_operator_html

        icc_bytes = (Path(__file__).resolve().parent.parent / 'icc_profiles' / 'ISOcoated_v2_300_bas.icc').read_bytes()
        pdfx4_src = self.root / 'indesign_k_spot_marks.pdf'
        with pikepdf.Pdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(220, 220))
            pg.obj['/TrimBox'] = pikepdf.Array([20, 20, 200, 200])
            pg.obj['/BleedBox'] = pikepdf.Array([12, 12, 208, 208])
            icc_ref = pdf.make_indirect(pikepdf.Stream(pdf, icc_bytes, N=4))
            pg.obj['/Group'] = pikepdf.Dictionary({
                '/S': pikepdf.Name('/Transparency'),
                '/CS': pikepdf.Array([pikepdf.Name('/ICCBased'), icc_ref]),
            })
            fn_all = pikepdf.Dictionary({
                '/FunctionType': 2, '/Domain': pikepdf.Array([0, 1]),
                '/C0': pikepdf.Array([1.0]), '/C1': pikepdf.Array([0.0]), '/N': 1.0,
            })
            cs_all = pikepdf.Array([pikepdf.Name('/Separation'), pikepdf.Name('/All'), pikepdf.Name('/DeviceGray'), pdf.make_indirect(fn_all)])
            fn_sp = pikepdf.Dictionary({
                '/FunctionType': 2, '/Domain': pikepdf.Array([0, 1]),
                '/C0': pikepdf.Array([0, 0, 0, 0]), '/C1': pikepdf.Array([0, 0.9, 0.85, 0]), '/N': 1.0,
            })
            cs_sp = pikepdf.Array([pikepdf.Name('/Separation'), pikepdf.Name('/PANTONE 1797 PC'), pikepdf.Name('/DeviceCMYK'), pdf.make_indirect(fn_sp)])
            cs_icc4 = pikepdf.Array([pikepdf.Name('/ICCBased'), icc_ref])
            pg.Resources = pikepdf.Dictionary({
                '/ColorSpace': pikepdf.Dictionary({
                    '/CSA': pdf.make_indirect(cs_all),
                    '/CSP': pdf.make_indirect(cs_sp),
                    '/CS4': pdf.make_indirect(cs_icc4),
                }),
            })
            pg.Contents = pdf.make_stream(
                b'/CSA cs 1 scn 2 2 10 10 re f '
                b'1 0 0 0 k 2 210 15 8 re f 0 1 0 0 k 20 210 15 8 re f '
                b'0 0 0 1 k 30 30 60 60 re f '
                b'/CS4 cs 0 0 0 1 scn 30 100 40 40 re f '
                b'0.5 g 100 100 40 40 re f '
                b'/CSP cs 1 scn 120 30 60 60 re f\n'
            )
            pdf.Root['/OutputIntents'] = pikepdf.Array([pikepdf.Dictionary({
                '/Type': pikepdf.Name('/OutputIntent'),
                '/S': pikepdf.Name('/GTS_PDFX'),
                '/OutputConditionIdentifier': 'FOGRA39',
                '/DestOutputProfile': icc_ref,
            })])
            pdf.save(pdfx4_src)

        gs_plates = detect_active_ink_plates(pdfx4_src)
        self.assertEqual(gs_plates['process_plates'], ['K'])
        self.assertEqual(gs_plates['spot_plates'], ['PANTONE 1797 PC'])

        with mock.patch('separations_viewer._detect_plates_ghostscript', return_value=None):
            mupdf_plates = detect_active_ink_plates(pdfx4_src)
        self.assertEqual(mupdf_plates['process_plates'], ['K'])
        self.assertEqual(mupdf_plates['spot_plates'], ['PANTONE 1797 PC'])

        # Cyan-only + Spot and C+K formatting checks
        ck_report = {
            'job_meta': {'job_id': 'ck-test', 'filename': 'ck.pdf'},
            'job_summary': {'active_process_plates': ['C', 'K']},
            'triple_result': {'technical': {'status': 'ANALIZADO'}, 'release': {}},
            'findings': [],
        }
        ck_data = get_press_operator_data(ck_report)
        self.assertEqual(ck_data['inks_description'], 'Cian (C) + Negro (K) (2 Cuerpos)')
        self.assertEqual(ck_data['inks_badge'], '2C (C+K)')
        self.assertIn('Cian (C) + Negro (K) (2 Cuerpos)', render_press_operator_html(ck_data))

    def test_all_pdf_reports_share_the_exact_unified_header(self):
        import cip3_engine
        import client_report_generator
        import didactic_engine
        import gwg_validator
        import production_order
        import report_generator

        expected_lines = (
            'GUÍA DE ARTE FINAL',
            'Informe pedagógico para el diseñador y cliente',
            'Control de calidad y preflight de arte final para imprenta',
        )
        assets_dir = Path(__file__).resolve().parent.parent / 'assets'

        # 1. Client report
        client_pdf = self.root / 'h_client.pdf'
        client_report_generator.generate_client_educational_report_pdf(
            {
                'job_meta': {'job_id': 'hdr-1', 'filename': 'demo.pdf', 'sha256': 'a' * 64},
                'job_summary': {'total_pages': 1, 'profile_name': 'Offset Comercial (CMYK)', 'required_color_family': 'CMYK'},
                'triple_result': {'technical': {'status': 'PASS', 'label': 'APROBADO'}, 'release': {'status': 'PENDING'}},
                'findings': [],
            },
            client_pdf,
        )

        # 2. Technical certificate
        cert_pdf = self.root / 'h_cert.pdf'
        report_generator.generate_preflight_certificate_pdf(
            {
                'job_meta': {'job_id': 'hdr-2', 'filename': 'demo.pdf', 'sha256': 'b' * 64},
                'job_summary': {'total_pages': 1, 'profile_name': 'Offset Comercial (CMYK)'},
                'triple_result': {'technical': {'status': 'PASS', 'label': 'APROBADO'}, 'release': {'status': 'PENDING'}},
                'findings': [],
            },
            cert_pdf,
        )

        # 3. Didactic FP worksheet
        fp_pdf = self.root / 'h_fp.pdf'
        didactic_engine.generate_student_worksheet_pdf(
            student_name='Alumno Demo',
            school_name='Salesianos Urnieta',
            scenario_info={'title': 'Práctica', 'module': 'Preimpresión', 'level': 'FP', 'pedagogical_objective': 'Control de calidad', 'tasks': ['Revisar PDF']},
            quiz_results={'score': 9, 'total': 10, 'percentage': 90, 'level': 'Sobresaliente', 'feedback': []},
            output_pdf_path=fp_pdf,
            assets_dir=assets_dir,
        )

        # 4. GWG certificate
        gwg_pdf = self.root / 'h_gwg.pdf'
        gwg_rep = {
            'standard': {'id': 'gwg_2015_sheetfed', 'name': 'GWG 2015 Sheetfed CMYK', 'iso_reference': 'ISO 15930-7'},
            'overall_status': 'PASS',
            'overall_verdict': 'CONFORME (CERTIFICADO GWG)',
            'verdict_color': 'green',
            'score_percent': 100,
            'stats': {'passed': 1, 'warnings': 0, 'errors': 0, 'total': 1},
            'evaluated_at': '2026-12-17T20:00:00Z',
            'checks': [],
        }
        gwg_validator.generate_gwg_certificate_pdf({'job_meta': {'job_id': 'hdr-4', 'filename': 'demo.pdf', 'sha256': 'c' * 64}}, gwg_rep, gwg_pdf)

        # 5. CIP3 ink preset sheet
        cip3_pdf = self.root / 'h_cip3.pdf'
        zones = [{'zone_index': i + 1, 'x_start_mm': i * 20, 'x_end_mm': (i + 1) * 20, 'c_pct': 10.0, 'm_pct': 10.0, 'y_pct': 10.0, 'k_pct': 20.0, 'c_opening': 12.0, 'm_opening': 12.0, 'y_opening': 12.0, 'k_opening': 24.0} for i in range(16)]
        cip3_engine.generate_cip3_pdf_sheet(
            {
                'num_zones': 16,
                'paper_type': 'coated',
                'paper_film_weight_g_m2': 1.2,
                'sheet_info': {'width_mm': 320, 'height_mm': 450, 'zone_width_mm': 20.0},
                'coverage_summary': {'c': 10.0, 'm': 10.0, 'y': 10.0, 'k': 20.0, 'total': 50.0},
                'ink_consumption': {'c_kg': 0.01, 'm_kg': 0.01, 'y_kg': 0.01, 'k_kg': 0.02, 'total_kg': 0.05, 'c_g': 10, 'm_g': 10, 'y_g': 10, 'k_g': 20, 'total_g': 50, 'run_length': 1000, 'paper_type': 'coated', 'paper_film_weight_g_m2': 1.2},
                'zones': zones,
                'spot_inks': [],
            },
            str(cip3_pdf),
            job_id='hdr-5',
            job_title='demo.pdf',
        )

        # 6. Production order
        po_pdf = self.root / 'h_po.pdf'
        production_order.generate_job_ticket_pdf(
            order_recipe={
                'product': {'name': 'Tarjeta', 'id': 'tarjeta'},
                'machine': {'name': 'Offset 4C', 'standard_sheet': 'SRA3', 'sheet_dimensions_mm': (320.0, 450.0)},
                'paper': {'name': 'Estucado 300g', 'tac_limit': 300},
                'material_calculation': {'quantity_ordered': 500, 'page_count': 2, 'sheets_net': 63, 'sheets_gross': 80, 'waste_sheets': 17, 'efficiency_percent': 85},
                'finishings': [],
                'imposition': {'poses_per_sheet': 8, 'sheets_net': 63, 'sheets_gross': 80, 'waste_sheets': 17, 'efficiency_percent': 85},
            },
            job_data={'job_meta': {'job_id': 'hdr-6', 'filename': 'demo.pdf'}},
            output_path=po_pdf,
        )

        expected_titles = {
            client_pdf: 'GUÍA DE ARTE FINAL',
            cert_pdf: 'DICTAMEN OFICIAL',
            fp_pdf: 'FICHA DE EVALUACIÓN FP',
            gwg_pdf: 'CERTIFICADO OFICIAL DE CONFORMIDAD',
            cip3_pdf: 'FICHA TÉCNICA CIP3',
            po_pdf: 'ORDEN DE PRODUCCIÓN',
        }
        for pdf_file, expected_title in expected_titles.items():
            with pymupdf.open(pdf_file) as doc:
                txt = doc[0].get_text()
                imgs = doc[0].get_images()
                links = [lnk.get('uri', '') for lnk in doc[0].get_links()]
            self.assertIn('IntelliPrint', txt.replace('\n', ''))
            self.assertIn(expected_title, txt, f'{expected_title!r} missing in {pdf_file.name}')
            header_lines = [ln for ln in txt.splitlines()[:4] if ln.strip()]
            self.assertFalse(any(ln.endswith('...') for ln in header_lines), f'Header truncated in {pdf_file.name}: {header_lines}')
            self.assertGreaterEqual(len(imgs), 4, f'Expected 4 header logos in {pdf_file.name}, got {len(imgs)}')
            self.assertIn('https://salesianosurnieta.com/', links)

    def test_client_approval_status_exposes_client_notes_and_decision(self):
        import app
        from fastapi.testclient import TestClient

        src = self.root / 'client_notes_test.pdf'
        with pymupdf.open() as doc:
            doc.new_page(width=200, height=200)
            doc.save(src)

        client = TestClient(app.app)
        with open(src, 'rb') as fh:
            check_res = client.post('/api/check', files={'file': ('client_notes_test.pdf', fh, 'application/pdf')})
        self.assertEqual(check_res.status_code, 200)
        job_id = check_res.json()['job_meta']['job_id']

        create_res = client.post(f'/api/client-approval/create/{job_id}')
        self.assertEqual(create_res.status_code, 200)
        token = create_res.json()['token']
        self.assertIsNone(create_res.json()['latest_response'])

        submit_res = client.post(
            f'/api/client-approval/submit/{token}',
            json={
                'client_name': 'Imprenta Cliente S.L.',
                'client_email': 'diseno@cliente.es',
                'decision': 'rejected',
                'notes': 'Cambiar el teléfono de la portada al 943 000 111.',
            },
        )
        self.assertEqual(submit_res.status_code, 200)

        status_res = client.get(f'/api/client-approval/status/{job_id}')
        self.assertEqual(status_res.status_code, 200)
        status_data = status_res.json()
        self.assertEqual(status_data['latest_response']['status'], 'REJECTED')
        self.assertEqual(status_data['latest_response']['client_name'], 'Imprenta Cliente S.L.')
        self.assertEqual(status_data['latest_response']['client_email'], 'diseno@cliente.es')
        self.assertIn('943 000 111', status_data['latest_response']['notes'])

        # Re-opening create keeps latest_response visible and lets operator generate a fresh link
        reopen_res = client.post(f'/api/client-approval/create/{job_id}')
        self.assertEqual(reopen_res.status_code, 200)
        self.assertEqual(reopen_res.json()['latest_response']['status'], 'REJECTED')
        self.assertIn('943 000 111', reopen_res.json()['latest_response']['notes'])

        # Option 2: jobs list exposes client_approval_status + notes
        jobs_res = client.get('/api/jobs?limit=20')
        self.assertEqual(jobs_res.status_code, 200)
        job_row = next((j for j in jobs_res.json()['jobs'] if j['job_id'] == job_id), None)
        self.assertIsNotNone(job_row)
        self.assertEqual(job_row['client_approval_status'], 'REJECTED')
        self.assertIn('943 000 111', job_row['client_approval_notes'])

        # Option 3: recent client responses inbox endpoint
        recent_res = client.get('/api/client-approval/recent')
        self.assertEqual(recent_res.status_code, 200)
        recent_row = next((r for r in recent_res.json()['responses'] if r['job_id'] == job_id), None)
        self.assertIsNotNone(recent_row)
        self.assertEqual(recent_row['filename'], 'client_notes_test.pdf')
        self.assertIn('943 000 111', recent_row['notes'])

    def test_fogra29_icc_profile_and_production_order_fogra_labels(self):
        import icc_manager
        import production_order

        profiles = icc_manager.get_available_icc_profiles()
        fogra29 = next((p for p in profiles if p['id'] == 'UncoatedFOGRA29.icc'), None)
        self.assertIsNotNone(fogra29)
        self.assertEqual(fogra29['family'], 'CMYK')
        self.assertIn('FOGRA29', fogra29['name'])

        coated = production_order.propose_production_recipe('flyer', 'offset_b2', 'estucado_mate')
        self.assertEqual(coated['paper']['icc_standard'], 'FOGRA51 / PSO Coated v3 · FOGRA39')

        uncoated = production_order.propose_production_recipe('flyer', 'offset_b2', 'offset_uncoated')
        self.assertEqual(uncoated['paper']['icc_standard'], 'FOGRA52 / PSO Uncoated v3 · FOGRA29')

        # Job Ticket PDF keeps left-column long values from overlapping right-column labels
        jt_pdf = self.root / 'jt_no_overlap.pdf'
        production_order.generate_job_ticket_pdf(uncoated, {'job_meta': {'job_id': 'jt1', 'filename': 'boletin.pdf'}}, jt_pdf)
        with pymupdf.open(jt_pdf) as doc:
            words = doc[0].get_text('words')
        # Check that no word in the FOGRA52 / PSO Uncoated v3 · FOGRA29 line extends past right_lbl_x (365)
        for w in words:
            x0, y0, x1, y1, txt = w[:5]
            if 'FOGRA29' in txt:
                self.assertLess(x1, 365.0)

    def test_cip3_coverage_and_pdf_sheet_omit_inactive_cmy_plates_for_k_plus_spot(self):
        import cip3_engine
        import pikepdf

        icc_bytes = (Path(__file__).resolve().parent.parent / 'icc_profiles' / 'ISOcoated_v2_300_bas.icc').read_bytes()
        src = self.root / 'cip3_k_plus_pantone_oi.pdf'
        with pikepdf.Pdf.new() as pdf:
            pg = pdf.add_blank_page(page_size=(220, 220))
            pg.obj['/TrimBox'] = pikepdf.Array([20, 20, 200, 200])
            pg.obj['/BleedBox'] = pikepdf.Array([12, 12, 208, 208])
            icc_ref = pdf.make_indirect(pikepdf.Stream(pdf, icc_bytes, N=4))
            pg.obj['/Group'] = pikepdf.Dictionary({
                '/S': pikepdf.Name('/Transparency'),
                '/CS': pikepdf.Array([pikepdf.Name('/ICCBased'), icc_ref]),
            })
            fn_all = pikepdf.Dictionary({
                '/FunctionType': 2, '/Domain': pikepdf.Array([0, 1]),
                '/C0': pikepdf.Array([1.0]), '/C1': pikepdf.Array([0.0]), '/N': 1.0,
            })
            cs_all = pikepdf.Array([pikepdf.Name('/Separation'), pikepdf.Name('/All'), pikepdf.Name('/DeviceGray'), pdf.make_indirect(fn_all)])
            fn_sp = pikepdf.Dictionary({
                '/FunctionType': 2, '/Domain': pikepdf.Array([0, 1]),
                '/C0': pikepdf.Array([0, 0, 0, 0]), '/C1': pikepdf.Array([0, 0.9, 0.85, 0]), '/N': 1.0,
            })
            cs_sp = pikepdf.Array([pikepdf.Name('/Separation'), pikepdf.Name('/PANTONE 1797 PC'), pikepdf.Name('/DeviceCMYK'), pdf.make_indirect(fn_sp)])
            pg.Resources = pikepdf.Dictionary({
                '/ColorSpace': pikepdf.Dictionary({
                    '/CSA': pdf.make_indirect(cs_all),
                    '/CSP': pdf.make_indirect(cs_sp),
                }),
            })
            pg.Contents = pdf.make_stream(
                b'/CSA cs 1 scn 2 2 10 10 re f '
                b'0 0 0 1 k 30 30 60 60 re f '
                b'/CSP cs 1 scn 120 30 60 60 re f\n'
            )
            pdf.Root['/OutputIntents'] = pikepdf.Array([pikepdf.Dictionary({
                '/Type': pikepdf.Name('/OutputIntent'),
                '/S': pikepdf.Name('/GTS_PDFX'),
                '/OutputConditionIdentifier': 'FOGRA39',
                '/DestOutputProfile': icc_ref,
            })])
            pdf.save(src)

        cov_data = cip3_engine.calculate_ink_zone_coverage(str(src), num_zones=16, run_length=1000, paper_type='coated')
        self.assertEqual(cov_data['active_process_plates'], ['K'])
        self.assertEqual(cov_data['coverage_summary']['c'], 0.0)
        self.assertEqual(cov_data['coverage_summary']['m'], 0.0)
        self.assertEqual(cov_data['coverage_summary']['y'], 0.0)
        self.assertGreater(cov_data['coverage_summary']['k'], 0.0)
        self.assertEqual(len(cov_data['spot_inks']), 1)
        self.assertEqual(cov_data['spot_inks'][0]['name'], 'PANTONE 1797 PC')
        self.assertGreater(cov_data['spot_inks'][0]['coverage_pct'], 0.0)

        sheet_pdf = self.root / 'cip3_k_plus_pantone_sheet.pdf'
        cip3_engine.generate_cip3_pdf_sheet(cov_data, str(sheet_pdf), job_id='cip3-k-spot', job_title='k_spot.pdf')
        with pymupdf.open(sheet_pdf) as doc:
            p1_txt = doc[0].get_text()
            self.assertIn('NEGRO', p1_txt)
            self.assertNotIn('CIAN', p1_txt)
            self.assertNotIn('MAGENTA', p1_txt)
            self.assertNotIn('AMARILLO', p1_txt)
            self.assertGreaterEqual(len(doc), 2)
            self.assertIn('PANTONE 1797 PC', doc[1].get_text())

    def test_safety_margin_ignores_outside_trimbox_slugs_and_keeps_inside_critical(self):
        import safety_margin_engine
        import pymupdf

        # MediaBox = [0, 0, 300, 300], TrimBox = [25, 25, 275, 275]
        # Slug text 2 mm (~5.67 pt) outside TrimBox below bottom edge and above top edge -> ignored.
        slug_pdf = self.root / 'slug_outside_trimbox.pdf'
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=300)
        page.set_trimbox(pymupdf.Rect(25, 25, 275, 275))
        # Outside bottom (below y=275, ~2 mm outside TrimBox)
        page.insert_text((35, 286), 'Benan_kartela2018.indd 2', fontsize=6)
        # Outside top (above y=25, ~2 mm outside TrimBox)
        page.insert_text((35, 18), 'CMYK_BAR_LABEL', fontsize=6)
        # Safe text well inside TrimBox (> 3 mm from all edges)
        page.insert_text((60, 150), 'CONTENIDO SEGURO', fontsize=12)
        doc.save(str(slug_pdf))
        doc.close()

        res_clean = safety_margin_engine.inspect_safety_margins(str(slug_pdf), safety_margin_mm=3.0, binding_mode='single_leaf')
        self.assertEqual(res_clean['total_infractions'], 0, f"Unexpected infractions for outside-TrimBox slugs: {res_clean}")

        # Now add text 1.0 mm (~2.83 pt) INSIDE TrimBox bottom/left edge -> must still trigger CRITICAL
        inside_pdf = self.root / 'text_inside_trimbox_critical.pdf'
        doc2 = pymupdf.open(str(slug_pdf))
        doc2[0].insert_text((27.8, 272.0), 'TEXTO_BORDE', fontsize=8)
        doc2.save(str(inside_pdf))
        doc2.close()

        res_crit = safety_margin_engine.inspect_safety_margins(str(inside_pdf), safety_margin_mm=3.0, binding_mode='single_leaf')
        self.assertGreater(res_crit['total_infractions'], 0)
        self.assertGreater(res_crit['critical_count'], 0)
        self.assertTrue(any('TEXTO_BORDE' in iss['content'] for iss in res_crit['pages'][0]['issues']))


if __name__ == '__main__':
    unittest.main()
