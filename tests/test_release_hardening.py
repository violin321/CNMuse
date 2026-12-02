import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import database as db
from app.api import (
    PushDownloadModel, TaskBatchModel, _normalize_stored_source_urls,
    delete_tasks_batch, list_tasks, push_video_download, release_task, release_tasks_batch,
)
from app.mdc_client import MDCClient
from app.notifier import Notifier
from app.source_urls import canonical_source_url


class ReleaseHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def test_source_aliases_rewrite_only_source_pages(self):
        self.assertEqual(
            canonical_source_url(
                "https://madouqu.com/video/tx4751/",
                "https://wangzhi.icu",
                "madouqu.com,www.madouqu.com",
            ),
            "https://wangzhi.icu/video/tx4751/",
        )
        self.assertEqual(
            canonical_source_url(
                "https://cdn.example/video/tx4751-cover.jpg",
                "https://wangzhi.icu",
                "madouqu.com",
            ),
            "https://cdn.example/video/tx4751-cover.jpg",
        )

    def test_stored_source_links_can_be_normalized(self):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url) VALUES (?, ?)",
                ("测试艺人", "https://madouqu.com/video/tag/test/"),
            )
            conn.execute(
                "INSERT INTO videos (code, title, detail_url) VALUES (?, ?, ?)",
                ("tx4751", "测试片", "https://madouqu.com/video/tx4751/"),
            )
        self.assertEqual(
            _normalize_stored_source_urls("https://wangzhi.icu", "madouqu.com"), 2
        )
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT tag_url FROM actors").fetchone()[0], "https://wangzhi.icu/video/tag/test/")
            self.assertEqual(conn.execute("SELECT detail_url FROM videos").fetchone()[0], "https://wangzhi.icu/video/tx4751/")

    def test_duplicate_cd2_task_returns_conflict_without_new_task(self):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (code, title, detail_url, actor_name, magnet) VALUES (?, ?, ?, ?, ?)",
                ("tx4751", "测试片", "https://example.test/video/tx4751/", "测试艺人", "magnet:?xt=urn:btih:demo"),
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code='tx4751'").fetchone()[0]
            conn.execute(
                "INSERT INTO download_tasks (video_id, video_code, video_title, magnet, dest_folder, status) VALUES (?, ?, ?, ?, ?, ?)",
                (video_id, "tx4751", "测试片", "magnet:?xt=urn:btih:demo", "/115/测试片", "success"),
            )
        response = push_video_download("tx4751")
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.body)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_tasks").fetchone()[0], 1)

    def test_release_local_cd2_lock_allows_explicit_resubmission(self):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (code, title, detail_url, actor_name, magnet, download_status) VALUES (?, ?, ?, ?, ?, ?)",
                ("tx4752", "测试片", "https://example.test/video/tx4752/", "测试艺人", "magnet:?xt=urn:btih:demo2", "success"),
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code='tx4752'").fetchone()[0]
            conn.execute(
                "INSERT INTO download_tasks (video_id, video_code, video_title, magnet, dest_folder, status) VALUES (?, ?, ?, ?, ?, ?)",
                (video_id, "tx4752", "测试片", "magnet:?xt=urn:btih:demo2", "/115/测试片", "success"),
            )
            task_id = conn.execute("SELECT id FROM download_tasks WHERE video_code='tx4752'").fetchone()[0]

        released = release_task(task_id)
        self.assertTrue(released["success"])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM download_tasks WHERE id=?", (task_id,)).fetchone()[0], "released")
            self.assertEqual(conn.execute("SELECT download_status FROM videos WHERE code='tx4752'").fetchone()[0], "pending")

        with patch("app.api.CD2Client.add_offline_task", return_value={
            "success": True, "status": "success", "dest_folder": "/115/测试片", "staging_folder": None,
            "message": "accepted",
        }) as add_task:
            result = push_video_download("tx4752")
        self.assertTrue(result["success"])
        add_task.assert_called_once()

    def test_task_filters_and_batch_operations_are_local_and_scoped(self):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (code, title, detail_url, actor_name, magnet, download_status) VALUES (?, ?, ?, ?, ?, ?)",
                ("tx6001", "片库测试一", "https://example.test/video/tx6001/", "甲", "magnet:?xt=urn:btih:a", "success"),
            )
            conn.execute(
                "INSERT INTO videos (code, title, detail_url, actor_name, magnet, download_status) VALUES (?, ?, ?, ?, ?, ?)",
                ("tx6002", "片库测试二", "https://example.test/video/tx6002/", "乙", "magnet:?xt=urn:btih:b", "failed"),
            )
            rows = conn.execute("SELECT id, code FROM videos WHERE code IN ('tx6001', 'tx6002') ORDER BY code").fetchall()
            ids = {}
            for row in rows:
                status = "success" if row[1] == "tx6001" else "failed"
                cursor = conn.execute(
                    """INSERT INTO download_tasks
                       (video_id, video_code, video_title, actor_name, magnet, dest_folder, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (row[0], row[1], row[1], "甲" if row[1] == "tx6001" else "乙",
                     "magnet:?xt=urn:btih:" + ("a" if row[1] == "tx6001" else "b"), "/115/" + row[1], status),
                )
                ids[row[1]] = cursor.lastrowid

        filtered = list_tasks(status="failed", actor="乙", page=1, limit=50)
        self.assertEqual([task["video_code"] for task in filtered["tasks"]], ["tx6002"])

        released = release_tasks_batch(TaskBatchModel(ids=[ids["tx6001"]]))
        self.assertEqual(released["released_count"], 1)
        deleted = delete_tasks_batch(TaskBatchModel(ids=[ids["tx6001"], ids["tx6002"]]))
        self.assertEqual(deleted["deleted_count"], 2)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_tasks").fetchone()[0], 0)

            conn.execute(
                "INSERT INTO download_tasks (video_id, video_code, video_title, actor_name, magnet, dest_folder, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rows[0][0], "tx6003", "片库测试三", "甲", "magnet:?xt=urn:btih:c", "/115/tx6003", "queued"),
            )
            conn.execute(
                "INSERT INTO download_tasks (video_id, video_code, video_title, actor_name, magnet, dest_folder, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rows[0][0], "tx6004", "片库测试四", "甲", "magnet:?xt=urn:btih:d", "/115/tx6004", "running"),
            )
        active = list_tasks(status="active", page=1, limit=50)
        self.assertEqual(
            {task["video_code"] for task in active["tasks"]},
            {"tx6003", "tx6004"},
        )

    def test_mdc_console_probe_does_not_claim_api_or_scrape(self):
        reply = Mock(status_code=200)
        with patch("app.mdc_client.requests.get", return_value=reply), patch("app.mdc_client.log_event"):
            result = MDCClient(server_url="http://mdc.test:9208").test_connection()
        self.assertTrue(result["reachable"])
        self.assertTrue(result["authenticated"])
        self.assertFalse(result["usable"])
        self.assertFalse(result["scrape_triggered"])

    def test_telegram_template_escapes_values_and_supports_conditionals(self):
        db.set_setting("telegram_template_download", "<b>{{title}}</b>{% if code %} <code>{{code}}</code>{% endif %}")
        rendered = Notifier.format_telegram_message(
            "ignored", "", event_type="download_push",
            extra={"title": "<片名>", "code": "tx4751"},
        )
        self.assertEqual(rendered, "<b>&lt;片名&gt;</b> <code>tx4751</code>")


if __name__ == "__main__":
    unittest.main()
