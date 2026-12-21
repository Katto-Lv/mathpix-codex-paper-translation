"""Offline tests with synthetic PDFs; no paper, secret, cloud call or live configuration."""
import argparse
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
import paper_artifacts as artifacts


class LocalArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / 'synthetic.pdf'
        document = fitz.open()
        page = document.new_page(width=300, height=400)
        page.insert_text((20, 25), 'Outside header')
        page.draw_rect(fitz.Rect(65, 105, 225, 215), color=(0.2, 0.5, 0.8), width=1.2)
        page.insert_text((80, 140), 'Inside figure')
        page.draw_line((80, 180), (205, 165), color=(0.8, 0.1, 0.2), width=2)
        page.insert_text((20, 330), 'Outside paragraph')
        page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(20, 15, 110, 30), 'uri': 'https://example.org/'})
        document.save(self.source)
        document.close()

    def tearDown(self):
        self.temporary.cleanup()

    def spec(self, rectangle=None, correct_hash=True):
        path = self.root / 'crops.json'
        artifacts.save(path, {'source_sha256': artifacts.sha(self.source) if correct_hash else '0' * 64,
                              'figures': [{'id': 'Fig_01', 'page': 1, 'rect': rectangle or [55, 95, 235, 230]}]})
        return path

    def test_new_runs_are_distinct_and_source_bound(self):
        args = argparse.Namespace(pdf=str(self.source), output_root=str(self.root / 'runs'), model='test-model', thinking='HIGH')
        first, second = artifacts.initialize(args), artifacts.initialize(args)
        self.assertNotEqual(first['run'], second['run'])
        manifest = artifacts.read(first['manifest'])
        self.assertEqual(manifest['source_sha256'], artifacts.sha(self.source))
        self.assertFalse(manifest['final_ready'])
        self.assertEqual(set(manifest['stages'].values()), {'pending'})

    def test_crop_keeps_vector_and_removes_external_content(self):
        source_hash = artifacts.sha(self.source)
        result = artifacts.crop(argparse.Namespace(pdf=str(self.source), spec=str(self.spec()), out=str(self.root / 'crops')))
        self.assertEqual(result['status'], 'mechanical_checks_passed_visual_review_pending')
        self.assertEqual(result['visual_review'], 'pending')
        with fitz.open(self.root / 'crops' / 'Fig_01.pdf') as pdf:
            self.assertIn('Inside figure', pdf[0].get_text())
            self.assertNotIn('Outside', pdf[0].get_text())
            self.assertFalse(pdf[0].get_links())
            self.assertGreater(len(pdf[0].get_drawings()), 0)
            self.assertEqual(pdf[0].rect, fitz.Rect(0, 0, 180, 135))
        self.assertEqual(source_hash, artifacts.sha(self.source))

    def test_wrong_hash_does_not_create_crop_output(self):
        with self.assertRaisesRegex(ValueError, 'source_sha256'):
            artifacts.crop(argparse.Namespace(pdf=str(self.source), spec=str(self.spec(correct_hash=False)), out=str(self.root / 'crops')))
        self.assertFalse((self.root / 'crops').exists())

    def test_crossing_vector_path_is_not_silently_accepted(self):
        with self.assertRaisesRegex(ValueError, 'changed visible content'):
            artifacts.crop(argparse.Namespace(pdf=str(self.source), spec=str(self.spec([70, 95, 200, 230])), out=str(self.root / 'broken')))
        self.assertEqual(artifacts.read(self.root / 'broken' / 'crop_manifest.json')['status'], 'failed')
        self.assertFalse((self.root / 'broken' / 'Fig_01.pdf').exists())

    def test_render_hashes_do_not_mark_images_reviewed(self):
        result = artifacts.render(argparse.Namespace(pdf=str(self.source), out=str(self.root / 'renders'), pages=None, dpi=100))
        self.assertEqual(result['pdf_sha256'], artifacts.sha(self.source))
        self.assertEqual(result['visual_review'], 'pending_actual_image_inspection')
        self.assertEqual(len(result['pages']), 1)
        image = self.root / 'renders' / result['pages'][0]['file']
        self.assertEqual(result['pages'][0]['sha256'], artifacts.sha(image))

    def test_geometry_detects_collision_and_rejects_stale_evidence(self):
        objects = self.root / 'objects.json'
        artifacts.save(objects, {'pdf_sha256': artifacts.sha(self.source), 'objects': [
            {'id': 'a', 'page': 1, 'rect': [20, 30, 90, 100]},
            {'id': 'b', 'page': 1, 'rect': [40, 50, 120, 110]}]})
        args = argparse.Namespace(pdf=str(self.source), objects=str(objects), report=str(self.root / 'geometry.json'))
        result = artifacts.inspect(args)
        self.assertEqual(len(result['object_overlap_candidates']), 1)
        self.assertEqual(result['status'], 'needs_review')
        value = artifacts.read(objects)
        value['pdf_sha256'] = '0' * 64
        artifacts.save(objects, value)
        with self.assertRaisesRegex(ValueError, 'stale'):
            artifacts.inspect(args)

    def test_compile_requires_fresh_actual_pdf_even_with_exit_zero(self):
        tex = self.root / 'main.tex'
        tex.write_text(r'\documentclass{article}\begin{document}Test\end{document}', encoding='utf-8')
        executable = self.root / 'fake-latexmk.exe'
        executable.write_bytes(b'not executed')
        args = argparse.Namespace(tex=str(tex), build=str(self.root / 'build'), latexmk=str(executable), timeout=10)
        with patch.dict('os.environ', {'MATHPIX_APP_KEY': 'synthetic-test-only'}), patch('paper_artifacts.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout=b'')) as runner:
            result = artifacts.compile_tex(args)
            self.assertEqual(result['status'], 'compile_failed')
            self.assertFalse(result['pdf_exists'])
            self.assertIn('-norc', runner.call_args.args[0])
            self.assertIn('-latexoption=-no-shell-escape', runner.call_args.args[0])
            self.assertEqual(runner.call_args.kwargs['env']['openin_any'], 'p')
            self.assertNotIn('MATHPIX_APP_KEY', runner.call_args.kwargs['env'])
        with self.assertRaises(FileExistsError):
            artifacts.compile_tex(args)


if __name__ == '__main__':
    unittest.main()
