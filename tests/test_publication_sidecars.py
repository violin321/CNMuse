"""Local sidecar publication contracts; no cloud or production media access."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import quote

from app import publication_sidecars as sidecars


def token(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


class PublicationSidecarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.output = self.root / 'metadata'
        self.output.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.env = patch.dict(os.environ, {'CNMUSE_MDC_NFO_ROOT': str(self.output),
            'CNMUSE_PUBLICATION_OUTPUT_ROOT': str(self.output), 'DATA_DIR': str(self.data)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cloud = '/115/media/Movies/Neutral/Neutral.mov'
        self.host = '/CloudNAS/CloudDrive/media/Movies/Neutral/Neutral.mov'
        self.prefix = '/CloudNAS/CloudDrive/media/Movies'
        self.nfo = self.output / 'Neutral/Neutral.nfo'
        self.nfo.parent.mkdir()
        self.nfo.write_bytes(b'<movie><num>TEST1</num></movie>')
        self.strm = self.nfo.with_suffix('.strm')
        self.strm.write_bytes(self.host.encode())
        self.art = self.nfo.parent / 'poster.png'
        self.art.write_bytes(b'artwork')
        self.ident = 'a' * 32
        self.anchor = {'paths': [self.cloud], 'mappings': [{'host': self.host, 'cloud': self.cloud}],
            'proof': {'settings': ['unused.db', str(self.output), self.prefix],
                      'nfos': {self.host: {'path': str(self.nfo), **token(self.nfo.read_bytes())}}}}
        self.journal = {'other': {'preserved': True}}
        self.receipts = []

    def checkpoint(self, state):
        self.receipts.append(copy.deepcopy(state))

    def target(self, name='Neutral - Version.mp4'):
        return str(Path(self.cloud).parent / name)

    def build(self, *, targets=None, kind='supplement', ident=None, anchor=None):
        return sidecars.build_sidecars(anchor or self.anchor, targets or [self.target()], ident or self.ident, kind)

    def publish(self, plan, checkpoint=None):
        return sidecars.publish_sidecars(plan, self.journal, checkpoint or self.checkpoint)

    def test_plan_is_readonly_body_free_and_real_video_extension_is_preserved(self):
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob('*'))
        plan = self.build()
        self.assertEqual(sorted(str(path.relative_to(self.root)) for path in self.root.rglob('*')), before)
        encoded = json.dumps(plan)
        self.assertNotIn(self.host + '\\n', encoded)
        self.assertNotIn('https://', encoded)
        self.assertEqual(plan['files'][1]['host'], self.host.replace('.mov', ' - Version.mp4'))
        self.assertEqual(plan['files'][1]['relative'], 'Neutral/Neutral - Version.strm')
        self.assertEqual(self.publish(plan), {'success': True, 'sidecars_published': True})
        new = self.output / 'Neutral/Neutral - Version.strm'
        self.assertEqual(new.read_text(), self.host.replace('.mov', ' - Version.mp4'))
        self.assertEqual(new.with_suffix('.nfo').read_bytes(), self.nfo.read_bytes())
        self.assertEqual(self.strm.read_text(), self.host)
        self.assertEqual(self.art.read_bytes(), b'artwork')
        self.assertEqual(self.journal['other'], {'preserved': True})

    def test_http_encoded_suffix_preserves_url_prefix_query_and_fragment_without_persisting(self):
        url = 'https://streams.test/api' + quote(self.cloud, safe='/') + '?sign=private-test#media'
        self.strm.write_text(url + '\n')
        plan = self.build(targets=[self.target('Neutral 补充.mp4')])
        self.assertNotIn('private-test', json.dumps(plan))
        self.assertNotIn('streams.test', json.dumps(plan))
        self.assertTrue(self.publish(plan)['success'])
        created = self.output / 'Neutral/Neutral 补充.strm'
        expected = 'https://streams.test/api' + quote(self.target('Neutral 补充.mp4'), safe='/') + '?sign=private-test#media\n'
        self.assertEqual(created.read_text(), expected)
        # A percent-encoded original suffix stays encoded as well.
        self.strm.write_text('https://streams.test/api' + quote(self.cloud, safe='') + '?q=secret')
        second = self.build(targets=[self.target('Neutral Extra.mkv')], ident='b' * 32)
        self.journal = {}
        self.assertTrue(self.publish(second)['success'])
        self.assertIn('%20Extra.mkv?q=secret', (self.output / 'Neutral/Neutral Extra.strm').read_text())

    def test_same_stem_new_extension_archives_old_strm_and_keeps_nfo(self):
        plan = self.build(kind='replace', targets=[self.target('Neutral.mp4')])
        self.assertEqual([item['action'] for item in plan['files']], ['retained', 'install'])
        self.assertEqual(len(plan['old_sidecars']), 1)
        original_nfo, original_strm = self.nfo.read_bytes(), self.strm.read_bytes()
        self.assertTrue(self.publish(plan)['success'])
        self.assertEqual(self.strm.read_text(), self.host.replace('.mov', '.mp4'))
        self.assertEqual(self.nfo.read_bytes(), original_nfo)
        self.assertEqual(Path(plan['old_sidecars'][0]['archive']).read_bytes(), original_strm)
        self.assertEqual(Path(plan['reusable_template']['strm']).read_bytes(), original_strm)
        with patch.object(sidecars.os, 'link', side_effect=AssertionError('must only read existing results')):
            self.assertTrue(self.publish(plan)['success'])

    def test_same_stem_same_extension_retains_original_strm(self):
        plan = self.build(kind='replace', targets=[self.cloud])
        self.assertEqual([row['action'] for row in plan['files']], ['retained', 'retained'])
        self.assertEqual(plan['old_sidecars'], [])
        before = self.strm.stat().st_ino
        self.assertTrue(self.publish(plan)['success'])
        self.assertEqual(self.strm.stat().st_ino, before)

    def test_parts_replace_then_second_replacement_can_reuse_original_template(self):
        targets = [self.target('Neutral-cd1.mp4'), self.target('Neutral-cd2.mp4')]
        plan = self.build(kind='replace', targets=targets)
        self.assertTrue(self.publish(plan)['success'])
        self.assertFalse(self.strm.exists())
        self.assertTrue(self.nfo.exists())
        next_anchor = copy.deepcopy(self.anchor)
        next_anchor['paths'] = targets
        next_anchor['template_override'] = plan['reusable_template']
        next_plan = self.build(kind='replace', targets=[self.target('Neutral.mkv')], ident='b' * 32, anchor=next_anchor)
        self.assertEqual(len(next_plan['old_sidecars']), 2)
        self.journal = {}
        self.assertTrue(self.publish(next_plan)['success'])
        self.assertEqual(self.strm.read_text(), self.host.replace('.mov', '.mkv'))
        self.assertFalse((self.strm.parent / 'Neutral-cd1.strm').exists())
        self.assertTrue((self.strm.parent / 'Neutral-cd1.nfo').exists())

    def test_historical_owned_nfo_can_be_reused_but_unknown_or_changed_metadata_cannot(self):
        target = self.target('Neutral-cd1.mp4')
        old_nfo = self.output / 'Neutral/Neutral-cd1.nfo'
        old_nfo.write_bytes(self.nfo.read_bytes())
        with self.assertRaises(sidecars.SidecarError):
            self.build(kind='replace', targets=[target])
        anchor = copy.deepcopy(self.anchor)
        anchor['published_nfos'] = [{'path': str(old_nfo), 'token': token(old_nfo.read_bytes())}]
        plan = self.build(kind='replace', targets=[target], anchor=anchor)
        self.assertEqual(plan['files'][0]['action'], 'retained')
        self.assertEqual(plan['files'][1]['action'], 'install')
        old_nfo.write_bytes(b'<movie><num>OTHER</num></movie>')
        with self.assertRaises(sidecars.SidecarError):
            self.build(kind='replace', targets=[target], anchor=anchor)
        old_nfo.write_bytes(self.nfo.read_bytes())
        anchor['published_nfos'][0]['path'] = str(self.output / 'Neutral/Other.nfo')
        with self.assertRaises(sidecars.SidecarError):
            self.build(kind='replace', targets=[target], anchor=anchor)

    def test_installed_link_then_fsync_interruption_is_read_back_on_resume(self):
        plan = self.build()
        original_fsync = sidecars._fsync_dir
        interrupted = False
        def fail_after_final(path):
            nonlocal interrupted
            if not interrupted and (self.output / 'Neutral/Neutral - Version.strm').exists():
                interrupted = True
                raise OSError('simulated no secret')
            return original_fsync(path)
        with patch.object(sidecars, '_fsync_dir', side_effect=fail_after_final):
            result = self.publish(plan)
        self.assertFalse(result['success'])
        with patch.object(sidecars.os, 'link', side_effect=AssertionError('no replay')):
            self.assertTrue(self.publish(plan)['success'])

    def test_unlink_completed_but_checkpoint_failed_resumes_from_template_archive(self):
        plan = self.build(kind='replace', targets=[self.target('Neutral.mp4')])
        def fail_verified_remove(state):
            operation = state.get('sidecars', {}).get('operations', {}).get('remove:0') or {}
            if operation.get('state') == 'verified':
                raise RuntimeError('checkpoint failed')
            self.checkpoint(state)
        self.assertFalse(self.publish(plan, fail_verified_remove)['success'])
        self.assertFalse(self.strm.exists())
        self.assertEqual(self.journal['sidecars']['operations']['remove:0']['state'], 'requested')
        self.assertTrue(self.publish(plan)['success'])
        self.assertEqual(self.strm.read_text(), self.host.replace('.mov', '.mp4'))

    def test_no_unjournalled_same_content_adoption(self):
        plan = self.build()
        target = self.output / 'Neutral/Neutral - Version.strm'
        target.write_text(self.host.replace('.mov', ' - Version.mp4'))
        with self.assertRaisesRegex(sidecars.SidecarError, 'occupied'):
            sidecars.validate_sidecars(plan)
        self.assertFalse(self.publish(plan)['success'])
        with self.assertRaisesRegex(sidecars.SidecarError, 'occupied'):
            self.build()

    def test_checkpoint_failure_prevents_corresponding_file_write(self):
        plan = self.build()
        def reject_nfo(state):
            operation = state.get('sidecars', {}).get('operations', {}).get('file:0') or {}
            if operation.get('state') == 'requested':
                raise OSError('not persisted')
            self.checkpoint(state)
        result = self.publish(plan, reject_nfo)
        self.assertEqual(result['reason'], 'checkpoint_failed')
        self.assertFalse((self.output / 'Neutral/Neutral - Version.nfo').exists())
        self.assertFalse((self.output / 'Neutral/Neutral - Version.strm').exists())
        self.assertNotIn('file:0', self.journal['sidecars']['operations'])

    def test_changed_nfo_or_strm_fails_before_any_mutation(self):
        plan = self.build()
        self.strm.write_text('/unexpected/video.mp4')
        self.assertFalse(self.publish(plan)['success'])
        self.assertEqual(self.journal, {'other': {'preserved': True}})
        self.assertFalse((self.data / 'publication-retained').exists())
        self.strm.write_text(self.host)
        self.nfo.write_bytes(b'changed')
        self.assertFalse(self.publish(plan)['success'])
        self.assertFalse((self.data / 'publication-retained').exists())

    def test_read_only_mount_or_permission_failure_is_rejected_without_write_probe(self):
        plan = self.build()
        with patch.object(sidecars.os, 'statvfs', return_value=SimpleNamespace(f_flag=getattr(os, 'ST_RDONLY', 1))), \
             patch.object(sidecars.tempfile, 'mkstemp', side_effect=AssertionError('no write probe')):
            with self.assertRaisesRegex(sidecars.SidecarError, 'read_only'):
                sidecars.validate_sidecars(plan)
            self.assertFalse(self.publish(plan)['success'])
        with patch.object(sidecars.os, 'access', return_value=False), \
             patch.object(sidecars.tempfile, 'mkstemp', side_effect=AssertionError('no write probe')):
            with self.assertRaisesRegex(sidecars.SidecarError, 'not_writable'):
                sidecars.validate_sidecars(plan)
        self.assertFalse((self.data / 'publication-retained').exists())

    def test_ro_rw_mapping_must_contain_identical_nfo_and_strm(self):
        writable = self.root / 'different-tree'
        (writable / 'Neutral').mkdir(parents=True)
        (writable / 'Neutral/Neutral.nfo').write_bytes(self.nfo.read_bytes())
        (writable / 'Neutral/Neutral.strm').write_bytes(b'other')
        with patch.dict(os.environ, {'CNMUSE_PUBLICATION_OUTPUT_ROOT': str(writable)}):
            with self.assertRaises(sidecars.SidecarError):
                self.build()

    def test_symlink_and_traversal_are_refused(self):
        plan = self.build()
        outside = self.root / 'outside'
        outside.write_bytes(b'not touched')
        target = self.output / 'Neutral/Neutral - Version.nfo'
        target.symlink_to(outside)
        self.assertFalse(self.publish(plan)['success'])
        self.assertEqual(outside.read_bytes(), b'not touched')
        target.unlink()
        (self.data / 'publication-retained').symlink_to(self.output, target_is_directory=True)
        self.assertFalse(self.publish(plan)['success'])
        with self.assertRaises(sidecars.SidecarError):
            self.build(targets=['/115/media/Movies/Neutral/../escape.mp4'])

    def test_multiline_relative_or_inexact_strm_is_refused(self):
        for content in ('relative/file.mp4', self.host + '\n' + self.host,
                        'https://test/path' + self.cloud + 'suffix', 'file://' + self.host,
                        self.host + '?unexpected'):
            with self.subTest(content=content):
                self.strm.write_text(content)
                with self.assertRaises(sidecars.SidecarError):
                    self.build()

    def test_old_strm_modified_after_plan_is_not_archived_or_deleted(self):
        plan = self.build(kind='replace', targets=[self.target('Neutral-cd1.mp4'), self.target('Neutral-cd2.mp4')])
        self.strm.write_text('/unrelated/owner.mp4')
        self.assertFalse(self.publish(plan)['success'])
        self.assertEqual(self.strm.read_text(), '/unrelated/owner.mp4')
        self.assertFalse((self.data / 'publication-retained').exists())


if __name__ == '__main__':
    unittest.main()
