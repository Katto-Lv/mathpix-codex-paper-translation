"""Workspace acceptance checks use temporary folders and synthetic PDFs only."""
import argparse
import csv
import json
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz
import paper_artifacts as artifacts
import paper_workspace as workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='paper-workspace-test-')
        self.root = Path(self.temporary.name).resolve()
        self.target = self.root / '文献工作区 with spaces'

    def tearDown(self):
        self.temporary.cleanup()

    def make_pdf(self):
        source = self.root / 'original.pdf'
        with fitz.open() as pdf:
            page = pdf.new_page(width=300, height=400)
            page.insert_text((20, 30), 'Fresh synthetic paper')
            pdf.save(source)
        return source

    def test_reinitialization_preserves_existing_notes_config_and_catalog(self):
        self.target.mkdir()
        (self.target / 'AGENTS.md').write_text('User instructions', encoding='utf-8')
        first = workspace.initialize_workspace(self.target)
        (self.target / 'inbox' / 'my-note.txt').write_text('Keep me', encoding='utf-8')
        (self.target / 'catalog.csv').write_text('Existing user file', encoding='utf-8')
        before = {str(p.relative_to(self.target)): p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        second = workspace.initialize_workspace(self.target)
        after = {str(p.relative_to(self.target)): p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(first['workspace_id'], second['workspace_id'])
        self.assertEqual(second['status'], 'already_initialized')
        self.assertEqual((self.target / 'AGENTS.md').read_text(), 'User instructions')

    def test_conflicting_folder_stops_before_creating_other_files(self):
        self.target.mkdir()
        (self.target / 'runs').write_bytes(b'Unrelated user data')
        with self.assertRaisesRegex(ValueError, 'occupied by a file'):
            workspace.initialize_workspace(self.target)
        self.assertEqual(list(self.target.iterdir()), [self.target / 'runs'])
        self.assertEqual((self.target / 'runs').read_bytes(), b'Unrelated user data')

    def test_unrelated_manifest_is_not_replaced(self):
        self.target.mkdir()
        (self.target / 'workspace.json').write_text('{"application":"another tool"}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'unrelated or unsupported'):
            workspace.initialize_workspace(self.target)
        self.assertEqual(len(list(self.target.iterdir())), 1)

    def test_non_object_manifest_is_reported_without_changes(self):
        self.target.mkdir()
        path = self.target / 'workspace.json'
        path.write_text('[]', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'unrelated or unsupported'):
            workspace.initialize_workspace(self.target)
        self.assertEqual(path.read_text(), '[]')
        self.assertEqual(len(list(self.target.iterdir())), 1)

    def test_escape_through_link_is_rejected(self):
        self.target.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        try:
            (self.target / 'runs').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('Directory symlinks are not enabled for this test user.')
        with self.assertRaisesRegex(ValueError, 'outside the selected workspace'):
            workspace.initialize_workspace(self.target)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.target / 'workspace.json').exists())

    def test_same_paper_creates_fresh_runs_with_snapshots_and_index(self):
        source = self.make_pdf()
        original_bytes = source.read_bytes()
        args = argparse.Namespace(pdf=str(source), workspace=str(self.target), output_root=None,
                                  model='test-model', thinking='HIGH')
        first = artifacts.initialize(args)
        first_manifest = artifacts.read(first['manifest'])
        first_manifest['final_ready'] = True
        first_manifest['stages'] = {k: 'passed' for k in first_manifest['stages']}
        artifacts.save(first['manifest'], first_manifest)
        second = artifacts.initialize(args)
        self.assertNotEqual(first['run'], second['run'])
        self.assertEqual(source.read_bytes(), original_bytes)
        for run in [first, second]:
            manifest = artifacts.read(run['manifest'])
            snapshot = Path(run['run']) / 'source' / 'original.pdf'
            self.assertEqual(snapshot.read_bytes(), original_bytes)
            self.assertEqual(manifest['source_pdf'], str(snapshot))
            self.assertEqual(manifest['source_sha256'], artifacts.sha(snapshot))
            self.assertEqual(manifest['original_source_pdf'], str(source))
            self.assertEqual(manifest['workspace_id'], workspace.load_workspace(self.target)[1]['workspace_id'])
        self.assertFalse(artifacts.read(second['manifest'])['final_ready'])
        result = workspace.refresh_index(self.target)
        self.assertEqual((result['runs'], result['completed'], result['skipped']), (2, 1, []))
        with (self.target / 'catalog.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['source_sha256'] for r in rows}, {artifacts.sha(source)})
        self.assertIn(Path(first['run']).name, (self.target / 'deliveries/index.md').read_text(encoding='utf-8'))
        self.assertNotIn(Path(second['run']).name, (self.target / 'deliveries/index.md').read_text(encoding='utf-8'))

    def test_unbound_and_broken_manifests_are_reported_without_repair(self):
        workspace.initialize_workspace(self.target)
        broken = self.target / 'runs' / 'broken'
        broken.mkdir()
        (broken / 'run.json').write_text('not-json', encoding='utf-8')
        foreign = self.target / 'runs' / 'foreign'
        foreign.mkdir()
        (foreign / 'run.json').write_text(json.dumps({'workspace_id': 'other', 'run_id': 'foreign'}), encoding='utf-8')
        result = workspace.refresh_index(self.target)
        self.assertEqual(result['runs'], 0)
        self.assertEqual(len(result['skipped']), 2)
        self.assertEqual((broken / 'run.json').read_text(), 'not-json')

    def prepare_pair(self):
        source = self.make_pdf()
        result = artifacts.initialize(argparse.Namespace(pdf=str(source), workspace=str(self.target),
                                      output_root=None, model='test-model', thinking='HIGH'))
        run = Path(result['run'])
        final = run / 'delivery' / 'accepted-v1.pdf'
        with fitz.open(source) as pdf:
            pdf[0].insert_text((20, 55), 'Accepted translation')
            pdf.save(final)
        manifest = artifacts.read(run / 'run.json')
        manifest.update(paper_title='Model: A/B', paper_title_zh='模型：甲乙', final_ready=True,
                        final_pdf='delivery/accepted-v1.pdf', final_pdf_sha256=artifacts.sha(final))
        artifacts.save(run / 'run.json', manifest)
        return run, manifest, final

    def test_index_publishes_title_pair_once_and_handles_revised_title(self):
        run, manifest, final = self.prepare_pair()
        stats = workspace.refresh_index(self.target)['pdf_pairs']
        folder = self.target / workspace.LIBRARY / '模型：甲乙'
        self.assertEqual((stats['changed'], stats['errors']), (1, []))
        self.assertEqual({f.name for f in folder.iterdir()}, {'Model： A／B.pdf', '模型：甲乙.pdf'})
        self.assertEqual((folder / 'Model： A／B.pdf').read_bytes(), (run / 'source/original.pdf').read_bytes())
        self.assertEqual((folder / '模型：甲乙.pdf').read_bytes(), final.read_bytes())
        mtimes = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
        self.assertEqual(workspace.refresh_index(self.target)['pdf_pairs']['changed'], 0)
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in folder.iterdir()}, mtimes)
        revised = run / 'delivery' / 'accepted-v2.pdf'
        with fitz.open(final) as pdf:
            pdf[0].insert_text((20, 80), 'Revised translation')
            pdf.save(revised)
        manifest.update(paper_title_zh='模型甲乙', final_pdf='delivery/accepted-v2.pdf',
                        final_pdf_sha256=artifacts.sha(revised))
        artifacts.save(run / 'run.json', manifest)
        stats = workspace.refresh_index(self.target)['pdf_pairs']
        self.assertEqual((stats['papers'], stats['changed'], stats['errors']), (1, 1, []))
        self.assertFalse(folder.exists())
        new_folder = folder.parent / '模型甲乙'
        self.assertEqual({p.name for p in new_folder.iterdir()}, {'Model： A／B.pdf', '模型甲乙.pdf'})
        self.assertEqual((new_folder / '模型甲乙.pdf').read_bytes(), revised.read_bytes())
        self.assertTrue(final.is_file())

    def test_invalid_input_digest_and_edited_copy_do_not_overwrite_user_files(self):
        run, manifest, final = self.prepare_pair()
        manifest['final_pdf_sha256'] = '0' * 64
        artifacts.save(run / 'run.json', manifest)
        stats = workspace.refresh_index(self.target)['pdf_pairs']
        folder = self.target / workspace.LIBRARY / '模型：甲乙'
        self.assertEqual(len(stats['errors']), 1)
        self.assertFalse(folder.exists())
        manifest['final_pdf_sha256'] = artifacts.sha(final)
        artifacts.save(run / 'run.json', manifest)
        self.assertEqual(workspace.refresh_index(self.target)['pdf_pairs']['changed'], 1)
        copy = folder / '模型：甲乙.pdf'
        copy.write_bytes(b'User-annotated copy')
        stats = workspace.refresh_index(self.target)['pdf_pairs']
        self.assertEqual(len(stats['errors']), 1)
        self.assertEqual(copy.read_bytes(), b'User-annotated copy')

    def test_cli_keeps_legacy_destination_and_rejects_ambiguous_destination(self):
        parsed = artifacts.parser().parse_args(['init', '--pdf', 'paper.pdf', '--output-root', 'legacy'])
        self.assertEqual(parsed.output_root, 'legacy')
        self.assertIsNone(parsed.workspace)
        parsed = artifacts.parser().parse_args(['init', '--pdf', 'paper.pdf', '--workspace', 'fixed'])
        self.assertEqual(parsed.workspace, 'fixed')
        with self.assertRaises(SystemExit):
            artifacts.parser().parse_args(['init', '--pdf', 'paper.pdf', '--workspace', 'fixed', '--output-root', 'legacy'])


if __name__ == '__main__':
    unittest.main()
