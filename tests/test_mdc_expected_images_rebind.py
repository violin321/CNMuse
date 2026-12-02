"""Rebinding must prove unchanged inputs rather than relaxing latest-task checks."""
from copy import deepcopy
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_mdc_expected_images_selection import helper

SNAPSHOT = Path(__file__).resolve().parents[1] / 'output/diagnostics/mdc-compat-20261109/prefix4-adapted-expected-images.json'

@unittest.skipUnless(SNAPSHOT.is_file(), 'Private metadata recovery snapshot is not present in this checkout')
class RebindTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = self.root / 'compat'
        (self.cfg / 'evidence').mkdir(parents=True)
        original = json.loads(SNAPSHOT.read_text())
        self.codes = ['xjx-0756', 'jdsy-615']
        original['works'] = {code: original['works'][code] for code in self.codes}
        original['provenance'] = {'selection_sha256': 'b' * 64, 'mapping_sha256': 'c' * 64,
                                  'compat_version': 'mdc-madouqu-20261110.2'}
        self.paths = {code: helper.WATCH + '/synthetic/' + code + '.mp4' for code in self.codes}
        mappings, candidates, records = [], [], []
        self.db_path = self.root / 'synthetic.db'
        conn = sqlite3.connect(self.db_path)
        conn.execute('CREATE TABLE task(id INTEGER PRIMARY KEY,source_path TEXT,parse_result TEXT)')
        for old_id, code in enumerate(self.codes, 1):
            expected = original['works'][code]
            expected.update(source_task_id=old_id, source_path_sha256=helper.sha(self.paths[code].encode()))
            parsed = deepcopy(expected['parse_flags'])
            parsed['full_parse_probe'] = 1
            conn.execute('INSERT INTO task VALUES(?,?,?)', (old_id, self.paths[code], json.dumps(parsed)))
            current_id = 3 if old_id == 1 else old_id
            if current_id != old_id:
                conn.execute('INSERT INTO task VALUES(?,?,?)', (current_id, self.paths[code], json.dumps(parsed)))
            binding = {'source_task_id': current_id, 'source_path_sha256': expected['source_path_sha256']}
            mappings.append({'source_code': code, 'mdc_number': expected['mdc_number'], **binding})
            candidates.append({'code': code, **binding})
            records.append({**expected['source_evidence'], 'route': 'detail', 'status': 200})
        conn.commit();conn.close()
        self.original = original
        self.manifest = self.root / 'original.json'
        self.selection = self.root / 'selection.json'
        helper.write_private(self.manifest, original)
        helper.write_private(self.selection, {'schema_version': 1, 'candidates': candidates})
        helper.write_private(self.cfg / 'config.json', {'work_mappings': mappings})
        (self.cfg / 'evidence/requests.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        self.args = SimpleNamespace(manifest=self.manifest, output=self.root / 'rebound.json', codes=None,
            selection=self.selection, confirm_selection_hash=helper.sha(self.selection.read_bytes()),
            confirm_manifest_hash=helper.sha(self.manifest.read_bytes()),
            confirm_mapping_hash=helper.sha((self.cfg / 'config.json').read_bytes()), changed_codes='xjx-0756',
            config_root=self.cfg, mdc_db=self.db_path, mdc_container='synthetic-mdc', compat_container='synthetic-compat',
            expected_compat_version='mdc-madouqu-20261110.2', expected_parser_version='madouqu-20261109.1')
        # The fixture's parser identity is preserved exactly, not rewritten.
        self.args.expected_parser_version = original['works'][self.codes[0]]['source_evidence']['parser_version']
        self.policy = original['works'][self.codes[0]]['image_policy']

    def invoke(self):
        def api(_base, path):
            if path == '/healthz':
                return {'status': 'ready', 'version': self.args.expected_compat_version}
            if path == '/api/config/common':
                return {'watch_dirs': [{'path': helper.WATCH, 'config_override': self.policy}]}
            raise AssertionError(path)
        with patch.object(helper, 'inspect', return_value={'Image': helper.MDC_IMAGE, 'NetworkSettings': {'Networks': {helper.NETWORK: {'IPAddress': '192.0.2.1'}}}}), \
             patch.object(helper, 'api', side_effect=api), patch.object(helper, 'get_bytes', return_value=(b'', 'text/html')), \
             contextlib.redirect_stdout(io.StringIO()):
            helper.rebind(self.args)

    def test_only_reviewed_task_id_changes_and_every_work_is_checked(self):
        self.invoke()
        after = json.loads(self.args.output.read_text())
        before = deepcopy(self.original['works'])
        before['xjx-0756']['source_task_id'] = 3
        self.assertEqual(after['works'], before)
        self.assertEqual(len(after['binding_checks']), 2)
        self.assertEqual([row['code'] for row in after['rebindings']], ['xjx-0756'])
        self.assertEqual(after['provenance'], self.original['provenance'])
        self.assertEqual(after['rebind_provenance']['selection_sha256'], self.args.confirm_selection_hash)

    def test_changed_full_parse_is_rejected_even_when_selected_flags_equal(self):
        conn = sqlite3.connect(self.db_path)
        value = json.loads(conn.execute('SELECT parse_result FROM task WHERE id=3').fetchone()[0])
        value['full_parse_probe'] = 2
        conn.execute('UPDATE task SET parse_result=? WHERE id=3', (json.dumps(value),))
        conn.commit();conn.close()
        with self.assertRaisesRegex(ValueError, 'rebind_full_parse_changed'):
            self.invoke()
        self.assertFalse(self.args.output.exists())

    def test_newer_task_or_unreviewed_change_set_is_rejected(self):
        self.args.changed_codes = 'xjx-0756,jdsy-615'
        with self.assertRaisesRegex(ValueError, 'reviewed_changed_codes_mismatch'):
            self.invoke()
        self.args.changed_codes = 'xjx-0756'
        conn = sqlite3.connect(self.db_path)
        conn.execute('INSERT INTO task SELECT 4,source_path,parse_result FROM task WHERE id=3')
        conn.commit();conn.close()
        with self.assertRaisesRegex(ValueError, 'rebind_not_latest_task'):
            self.invoke()
        self.assertFalse(self.args.output.exists())

    def test_equal_json_with_different_raw_parse_bytes_is_rejected(self):
        conn = sqlite3.connect(self.db_path)
        value = conn.execute('SELECT parse_result FROM task WHERE id=3').fetchone()[0]
        conn.execute('UPDATE task SET parse_result=? WHERE id=3', (value + '\n',))
        conn.commit();conn.close()
        with self.assertRaisesRegex(ValueError, 'rebind_full_parse_changed'):
            self.invoke()
        self.assertFalse(self.args.output.exists())


class PausedWatchPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'receipt.json'
        self.global_policy = {'watermark': {'enabled': True, 'position': 1},
                              'download': {'crop_poster': True, 'extra_fanarts': True}}
        watch = {'path': helper.WATCH, 'config_override': {'watermark': None,
                 'common': {'recognition_rules': ['preserved'], 'target_overwrite_video': True},
                 'download': {'crop_poster': False, 'crop_when_poster_low_res': True,
                              'crop_type_cn': 'Full', 'extra_fanarts': True}}}
        original = {'watch_dirs': [watch, {'path': '/synthetic/other-watch', 'config_override': {}}],
                    'keywords': ['preserved']}
        paused = deepcopy(original);paused['watch_dirs'].pop(0)
        protected = deepcopy(watch)
        protected['config_override']['common'].update(target_overwrite_video=False,
            delete_empty_parent_after_move=False, delete_metadata_folder_when_failed=False)
        protected['config_override']['download'].update(crop_when_poster_low_res=False,
            crop_type_cn='None', extra_fanarts=False)
        self.receipt = {'schema_version': 1, 'watch_path': helper.WATCH, 'watch_index': 0,
            'initial': {'api': {'common': original, **self.global_policy},
                        'config_document': {'common': original}, 'runtime': {'mdc_image': helper.MDC_IMAGE}},
            'original_watch': watch, 'protected_watch': protected, 'paused_common': paused,
            'original_common_sha256': helper.fingerprint(original), 'paused_common_sha256': helper.fingerprint(paused),
            'pause_result': {'stage': 'paused', 'readback_verified': True, 'automatic_resume': False}}
        self.current = paused
        self.args = SimpleNamespace(paused_watch_receipt=self.path)

    def invoke(self):
        helper.write_private(self.path, self.receipt)
        self.args.confirm_paused_watch_receipt_hash = helper.sha(self.path.read_bytes())
        with patch.object(helper, 'api', side_effect=lambda _base, path:self.global_policy[path.rsplit('/', 1)[1]]):
            return helper.rebind_watch_override(self.args, 'http://synthetic', self.current)

    def test_verified_pause_uses_exact_protected_override(self):
        override, provenance = self.invoke()
        self.assertEqual(override, self.receipt['protected_watch']['config_override'])
        self.assertIsNone(override['watermark'])
        self.assertEqual(provenance['paused_watch_receipt_sha256'], self.args.confirm_paused_watch_receipt_hash)
        self.assertEqual(self.current, self.receipt['paused_common'])

    def test_current_common_drift_stops_before_policy_fallback(self):
        self.current = deepcopy(self.current)
        self.current['keywords'].append('unreviewed')
        with self.assertRaisesRegex(ValueError, 'paused_common_cas_failed'):
            self.invoke()

    def test_current_global_policy_drift_is_rejected(self):
        self.global_policy = deepcopy(self.global_policy)
        self.global_policy['watermark']['position'] = 2
        with self.assertRaisesRegex(ValueError, 'pause_global_image_policy_cas_failed'):
            self.invoke()

    def test_protected_override_cannot_change_unrelated_recognition_rule(self):
        self.receipt['protected_watch']['config_override']['common']['recognition_rules'] = ['unreviewed']
        with self.assertRaisesRegex(ValueError, 'protected_watch_exceeds_reviewed_six_fields'):
            self.invoke()


if __name__ == '__main__':
    unittest.main()
