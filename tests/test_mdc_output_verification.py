"""Offline contract for authoritative MDC-NG output verification."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.jobs import execute_background_job
from app.mdc_verification import read_completed_mdc_nfo


class MdcOutputVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.output = self.base / 'metadata'
        self.output.mkdir()
        self.task_db = self.base / 'mdc.db'
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('CREATE TABLE task (id INTEGER PRIMARY KEY, status INTEGER, source_path TEXT, target_path TEXT, end_at TEXT)')
        self.callback_at = datetime.now(timezone(timedelta(hours=8))).isoformat()
        self.target_prefix = '/CloudNAS/CloudDrive/媒体库/sex/madou'
        self.env = patch.dict(os.environ, {
            'CNMUSE_MDC_TASK_DB': str(self.task_db),
            'CNMUSE_MDC_NFO_ROOT': str(self.output),
            'CNMUSE_MDC_TARGET_PREFIX': self.target_prefix,
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def task(self, source='[tx4903] movie.mp4', target='TX-4903.mp4', ended=None,
             *, source_parent='[tx4903]'):
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('INSERT INTO task(status, source_path, target_path, end_at) VALUES(2,?,?,?)', (
                '/CloudNAS/CloudDrive/媒体库/ni/madouni/Actor/' + source_parent + '/' + source,
                self.target_prefix + '/Actor/TX-4903/' + target,
                ended or self.callback_at,
            ))
        nfo = self.output / 'Actor/TX-4903' / Path(target).with_suffix('.nfo')
        nfo.parent.mkdir(parents=True, exist_ok=True)
        return nfo

    def test_hyphenated_source_is_verified_among_newer_different_movie_tasks(self):
        nfo = self.task(source='[TX-4903] movie.mp4', source_parent='[TX-4903]')
        xml = '<movie><num>TX-4903</num></movie>'
        nfo.write_text(xml)
        with sqlite3.connect(self.task_db) as conn:
            conn.executemany(
                'INSERT INTO task(status, source_path, target_path, end_at) VALUES(2,?,?,?)',
                [('/watch/[tx49030]/[tx49030] another movie.mp4',
                  self.target_prefix + '/Unrelated/' + str(index) + '.mp4', self.callback_at)
                 for index in range(31)],
            )
        self.assertEqual(
            read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                   'tx4903', self.callback_at),
            (xml, str(nfo.resolve())),
        )

    def test_hyphenated_alias_parent_requires_every_output_part_to_match(self):
        first = self.task(source='movie.mp4', source_parent='[ALIAS-123]')
        first.write_text('<movie><num>ALIAS-123</num></movie>')
        arguments = (str(self.task_db), str(self.output), self.target_prefix,
                     'tx4903', self.callback_at)
        aliases = ('alias123',)
        self.assertEqual(read_completed_mdc_nfo(*arguments), (None, None))
        self.assertEqual(read_completed_mdc_nfo(*arguments, aliases=aliases)[1], str(first.resolve()))

        second = self.task(source='ALIAS-123 CD2.mp4', target='TX-4903-cd2.mp4',
                           source_parent='[ALIAS-123]')
        self.assertEqual(read_completed_mdc_nfo(*arguments, aliases=aliases), (None, None))
        second.write_text('<movie><num>wrong123</num></movie>')
        text, _ = read_completed_mdc_nfo(*arguments, aliases=aliases)
        from app.mdc_verification import verify_callback_evidence
        self.assertEqual(verify_callback_evidence('tx4903', text, aliases=aliases).status, 'conflict')

    def test_hyphenated_expected_code_reads_completed_output_with_precise_timestamp(self):
        nfo = self.task(source='[msd-115] MSD-115 Neutral movie.mp4',
                        source_parent='[msd-115] MSD-115 Neutral movie',
                        target='MSD-115.mp4', ended='2026-10-19T10:58:56.737765490+08:00')
        xml = '<movie><num>MSD-115</num></movie>'
        nfo.write_text(xml)
        self.assertEqual(
            read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                   'msd-115', '2026-10-19T10:58:56.763386+08:00'),
            (xml, str(nfo.resolve())),
        )

    def test_only_actual_mdc_output_is_accepted(self):
        nfo = self.task()
        nfo.write_text('<movie><num>tx4938</num><website>https://madouqu.com/video/tx4938/</website></movie>')
        text, path = read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                            'tx4903', self.callback_at)
        self.assertEqual(path, str(nfo.resolve()))
        self.assertIn('tx4938', text)
        old_db = db.DB_PATH
        db.DB_PATH = str(self.base / 'cnmuse.db')
        self.addCleanup(setattr, db, 'DB_PATH', old_db)
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos (code,title,detail_url,mdc_status) VALUES ('tx4903','test','https://example.test/video/tx4903/','verification_pending')")
            conn.commit()
        with patch('app.notifier.Notifier.send_notification', return_value={'success': True}) as notify, \
             patch('app.cd2_client.CD2Client.read_nfo_text', side_effect=AssertionError('source NFO must never be read')):
            result = execute_background_job('verify_mdc_result', {
                'code': 'tx4903', 'callback_at': self.callback_at,
                'evidence': {'num': 'tx4903'},
            })
        self.assertTrue(result['review_required'])
        notify.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx4903'").fetchone()[0], 'metadata_conflict')

    def test_missing_stale_and_ambiguous_output_fail_closed(self):
        nfo = self.task()
        self.assertEqual(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                'tx4903', self.callback_at), (None, None))
        nfo.write_text('<movie><num>tx4903</num></movie>')
        self.assertIsNotNone(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                     'tx4903', self.callback_at)[0])
        self.task(ended=(datetime.fromisoformat(self.callback_at) - timedelta(hours=2)).isoformat())
        # The stale row is ignored while the current one remains valid.
        self.assertIsNotNone(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                     'tx4903', self.callback_at)[0])
        second = self.task(target='TX-4903-cd2.mp4')
        # If any part is still missing, the whole scrape stays unverified.
        self.assertEqual(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                'tx4903', self.callback_at), (None, None))
        second.write_text('<movie><website>https://madouqu.com/video/tx4938/</website></movie>')
        text, _ = read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                         'tx4903', self.callback_at)
        from app.mdc_verification import verify_callback_evidence
        self.assertEqual(verify_callback_evidence('tx4903', text).status, 'conflict')

    def test_non_matching_source_and_traversal_are_not_accepted(self):
        nfo = self.task(source='[tx49030] movie.mp4')
        nfo.write_text('<movie><num>tx4903</num></movie>')
        self.assertEqual(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                'tx4903', self.callback_at), (None, None))
        self.task(target='../../../../other.mp4')
        self.assertEqual(read_completed_mdc_nfo(str(self.task_db), str(self.output), self.target_prefix,
                                                'tx4903', self.callback_at), (None, None))


if __name__ == '__main__':
    unittest.main()
