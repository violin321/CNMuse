"""A legacy task database can prove old previews, never current scrape success."""
import hashlib
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import test_primary_resource_preview as fixtures
from app.mdc_verification import read_completed_mdc_nfo


class LegacyMDCPrimaryPreviewTests(unittest.TestCase):
    landed = staticmethod(fixtures.PrimaryResourcePreviewTests.landed)
    business_rows = fixtures.PrimaryResourcePreviewTests.business_rows
    mapped_inspect = fixtures.CompletedMDCPrimaryPreviewTests.mapped_inspect
    mdc_snapshot = fixtures.CompletedMDCPrimaryPreviewTests.mdc_snapshot

    def setUp(self):
        fixtures.CompletedMDCPrimaryPreviewTests.setUp(self)
        self.legacy_db = Path(self.tmp.name) / 'legacy.db'
        with sqlite3.connect(self.task_db) as source, sqlite3.connect(self.legacy_db) as target:
            source.backup(target)
        self.legacy_environment = patch.dict(os.environ, {'CNMUSE_MDC_LEGACY_TASK_DB': str(self.legacy_db)})
        self.legacy_environment.start()

    def tearDown(self):
        self.legacy_environment.stop()
        fixtures.PrimaryResourcePreviewTests.tearDown(self)

    def empty_primary(self):
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('DELETE FROM task')

    def outputs(self):
        return self.api._mdc_outputs(self.api._context('test1'))

    def test_primary_record_wins_and_legacy_is_not_opened(self):
        os.environ['CNMUSE_MDC_LEGACY_TASK_DB'] = str(Path(self.tmp.name) / 'missing.db')
        outputs, proof, warnings = self.outputs()
        self.assertEqual(len(outputs), 1)
        self.assertEqual(proof['settings'][0], str(self.task_db))
        self.assertNotIn('task_db_source', proof)
        self.assertEqual(warnings, [])

    def test_empty_primary_uses_readonly_legacy_and_exposes_normal_preview(self):
        self.empty_primary()
        before = self.business_rows()
        legacy_before = hashlib.sha256(self.legacy_db.read_bytes()).hexdigest()
        outputs, proof, warnings = self.outputs()
        self.assertEqual(len(outputs), 1)
        self.assertEqual(warnings, [])
        self.assertEqual(proof['settings'][0], str(self.legacy_db))
        self.assertEqual(proof['primary_task_db'], str(self.task_db))
        self.assertEqual(proof['task_db_source'], 'legacy')
        self.assertEqual(proof['records'][0]['source_path'], self.source)
        snapshot = self.mdc_snapshot()
        self.assertEqual([row['path'] for row in snapshot['candidates']], ['test1.mp4'])
        self.assertEqual(self.business_rows(), before)
        self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(), legacy_before)

    def test_legacy_wrong_source_stale_transfer_and_wrong_nfo_are_rejected(self):
        self.empty_primary()
        original = self.nfo.read_bytes()
        cases = [
            ('wrong_source', "UPDATE task SET source_path='/host/CloudDrive/library/Actor/prefix-[test1] Neutral title/test1.mp4'", None),
            ('old_transfer', "UPDATE task SET started_at='2026-10-14T10:01:01+08:00',end_at='2026-10-14T10:02:00+08:00'", None),
            ('wrong_nfo', None, b'<movie><num>wrong2</num></movie>'),
        ]
        for name, sql, nfo in cases:
            with self.subTest(name=name):
                with sqlite3.connect(self.legacy_db) as conn:
                    conn.execute('UPDATE task SET source_path=?,started_at=?,end_at=?',
                                 (self.source,'2026-10-15T10:01:01+08:00','2026-10-15T10:02:00+08:00'))
                    if sql:
                        conn.execute(sql)
                self.nfo.write_bytes(nfo or original)
                outputs, _, warnings = self.outputs()
                self.assertEqual(outputs, [])
                self.assertTrue(warnings)

    def test_legacy_only_accepts_completed_rows(self):
        self.empty_primary()
        for status in (-1, 0, 1):
            with self.subTest(status=status):
                with sqlite3.connect(self.legacy_db) as conn:
                    conn.execute('UPDATE task SET status=?', (status,))
                self.assertEqual(self.outputs()[0], [])

    def test_missing_corrupt_or_bad_schema_primary_never_falls_back(self):
        for name in ('missing', 'corrupt', 'schema'):
            with self.subTest(name=name):
                candidate = Path(self.tmp.name) / (name + '.db')
                if name == 'corrupt':
                    candidate.write_bytes(b'not a database')
                elif name == 'schema':
                    with sqlite3.connect(candidate) as conn:
                        conn.execute('CREATE TABLE task(id INTEGER PRIMARY KEY, source_path TEXT)')
                with patch.dict(os.environ, {'CNMUSE_MDC_TASK_DB':str(candidate)}):
                    outputs, proof, warnings = self.outputs()
                self.assertEqual(outputs, [])
                self.assertTrue(proof['unavailable'])
                self.assertNotIn('task_db_source', proof)
                self.assertTrue(warnings)

    def test_primary_matching_failed_or_running_record_blocks_legacy(self):
        for status in (-1, 0, 1):
            with self.subTest(status=status):
                with sqlite3.connect(self.task_db) as conn:
                    conn.execute('UPDATE task SET status=?', (status,))
                outputs, proof, warnings = self.outputs()
                self.assertEqual(outputs, [])
                self.assertTrue(proof['unavailable'])
                self.assertNotIn('task_db_source', proof)
                self.assertTrue(warnings)

    def test_primary_matching_invalid_completion_never_falls_back(self):
        mutations = [
            ("UPDATE task SET target_path='/host/CloudDrive/elsewhere/test1.mp4'",),
            ("UPDATE task SET started_at='2026-10-14T10:01:01+08:00',end_at='2026-10-14T10:02:00+08:00'",),
            ("UPDATE task SET target_path='/host/CloudDrive/archive/Absent/test1.mp4'",),
        ]
        for (sql,) in mutations:
            with self.subTest(sql=sql):
                with sqlite3.connect(self.task_db) as conn:
                    conn.execute('UPDATE task SET target_path=?,started_at=?,end_at=?',
                                 (self.target,'2026-10-15T10:01:01+08:00','2026-10-15T10:02:00+08:00'))
                    conn.execute(sql)
                outputs, proof, warnings = self.outputs()
                self.assertEqual(outputs, [])
                self.assertNotIn('task_db_source', proof)
                self.assertTrue(warnings)

    def test_legacy_unset_preserves_empty_primary_behavior(self):
        self.empty_primary()
        with patch.dict(os.environ, {'CNMUSE_MDC_LEGACY_TASK_DB':''}):
            outputs, proof, warnings = self.outputs()
        self.assertEqual(outputs, [])
        self.assertEqual(proof['settings'][0], str(self.task_db))
        self.assertNotIn('task_db_source', proof)
        self.assertTrue(warnings)

    def test_current_success_verifier_cannot_read_legacy_database(self):
        self.empty_primary()
        # Environment fallback is deliberately scoped to historical previews.
        # A current success callback must still have a completion in its
        # explicitly selected primary database.
        self.assertEqual(read_completed_mdc_nfo(str(self.task_db), str(self.output_root), self.prefix,
                                              'test1','2026-10-15T10:02:00+08:00'), (None,None))


if __name__ == '__main__':
    unittest.main()
