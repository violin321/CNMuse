"""Manually supplied magnets are saved without triggering CD2 or changing task history."""
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import database as db
from app.api import VideoMagnetUpdateModel, update_video_magnet


class ManualMagnetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO videos
                (code, title, detail_url, actor_name, download_status)
                VALUES ('tx-test', '测试影片', 'https://example.test/video', '甲', 'pending')""")

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def save(self, value):
        return update_video_magnet('tx-test', VideoMagnetUpdateModel(magnet=value))

    def test_saves_normalized_magnet_only(self):
        with patch('app.cd2_client.CD2Client.add_offline_task') as submit:
            result = self.save('magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Example')
            submit.assert_not_called()
        self.assertEqual(result['magnet'], 'magnet:?xt=urn:btih:' + 'A' * 40)
        with db.get_db() as conn:
            record = conn.execute("SELECT magnet, source, download_status FROM videos WHERE code='tx-test'").fetchone()
            tasks = conn.execute("SELECT COUNT(*) FROM download_tasks").fetchone()[0]
        self.assertEqual(record['source'], 'manual')
        self.assertEqual(record['download_status'], 'pending')
        self.assertEqual(tasks, 0)

    def test_rejects_bad_links_and_missing_video(self):
        for value in ('https://example.test', 'magnet:?xt=urn:btih:bad',
                      'magnet:?xt=urn:btih:' + 'a'*40 + '\nmore', ''):
            with self.subTest(value=value), self.assertRaises(HTTPException) as raised:
                self.save(value)
            self.assertEqual(raised.exception.status_code, 422)
        with self.assertRaises(HTTPException) as raised:
            update_video_magnet('missing', VideoMagnetUpdateModel(magnet='magnet:?xt=urn:btih:'+'A'*40))
        self.assertEqual(raised.exception.status_code, 404)

    def test_protects_accepted_task_and_same_magnet_is_idempotent(self):
        original = 'magnet:?xt=urn:btih:' + 'A'*40
        self.save(original)
        with db.get_db() as conn:
            conn.execute("""INSERT INTO download_tasks (video_code,magnet,status)
                VALUES ('tx-test',?,'success')""", (original,))
        self.assertEqual(self.save(original)['magnet'], original)
        with self.assertRaises(HTTPException) as raised:
            self.save('magnet:?xt=urn:btih:' + 'B'*40)
        self.assertEqual(raised.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT magnet FROM videos WHERE code='tx-test'").fetchone()[0], original)

    def test_manual_success_state_requires_review(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='success' WHERE code='tx-test'")
        with self.assertRaises(HTTPException) as raised:
            self.save('magnet:?xt=urn:btih:' + 'A'*40)
        self.assertEqual(raised.exception.status_code, 409)
