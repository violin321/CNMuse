"""Event notification regressions; never calls Telegram or a live CD2 service."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from app import database as db
from app.api import SubscribeModel, push_video_download, retry_task, toggle_subscription
from app.cd2_client import CD2Client
from app.notifier import Notifier
from app.scraper import MadouScraper
from tests.source_fixtures import archive_html, detail_html


class EventNotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def add_actor(self, name="测试艺人", *, subscribed=0, start_date=None):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url, is_subscribed, subscription_start_date) VALUES (?, ?, ?, ?)",
                (name, f"https://example.test/video/tag/{name}/", subscribed, start_date),
            )

    def add_video(self, code="tx4885"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, cover_url, publish_time, category, magnet)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    code, "测试作品", f"https://example.test/video/{code}/", "白虎喵",
                    "https://example.test/cover.jpg", "2026-09-16", "糖心VLOG",
                    f"magnet:?xt=urn:btih:{code}",
                ),
            )

    @staticmethod
    def accepted_result(path="/115open/媒体库/madouni/白虎喵/[tx4885] 测试作品"):
        return {
            "success": True,
            "status": "success",
            "transfer_outcome": "submitted",
            "dest_folder": path,
            "staging_folder": "/115open/媒体库/ni/tmp/CNMuse-Staging/白虎喵/[tx4885] 测试作品",
            "task_id": "remote-1",
        }

    def test_default_transfer_template_contains_rich_metadata(self):
        rendered = Notifier.format_telegram_message(
            "ignored", "", event_type="download_push",
            extra={
                "title": "测试作品", "transfer_label": "已推送转存", "code": "tx4885",
                "actor": "白虎喵", "category": "糖心VLOG", "publish_time": "2026-09-16",
                "dest_folder": "/115open/媒体库/madouni/白虎喵/[tx4885]",
                "detail_url": "https://example.test/video/tx4885/", "overview": "可选简介",
            },
        )
        for expected in (
            "已推送转存", "tx4885", "白虎喵", "糖心VLOG", "2026-09-16",
            "/115open/媒体库/madouni/白虎喵/[tx4885]", "打开详情页", "可选简介",
        ):
            self.assertIn(expected, rendered)

    def test_subscribe_and_unsubscribe_each_emit_one_committed_event(self):
        self.add_actor()
        db.set_setting("sync_on_subscribe", "false")
        with patch.object(Notifier, "send_notification", return_value={"success": True}) as send:
            subscribed = toggle_subscription(
                "测试艺人", SubscribeModel(subscribed=True, start_date="all", backfill_history=True)
            )
            self.assertTrue(subscribed["success"])
            self.assertIsNotNone(subscribed["backfill_job_id"])
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs["event_type"], "subscription")
            self.assertEqual(send.call_args.kwargs["extra"]["subscription_range"], "全部历史作品")
            with db.get_db() as conn:
                self.assertEqual(conn.execute(
                    "SELECT is_subscribed FROM actors WHERE name='测试艺人'"
                ).fetchone()[0], 1)

            unsubscribed = toggle_subscription(
                "测试艺人", SubscribeModel(subscribed=False, backfill_history=False)
            )
            self.assertTrue(unsubscribed["success"])
            self.assertEqual(send.call_count, 2)
            self.assertIn("已取消关注", send.call_args.kwargs["title"])

    def test_notification_exception_never_rolls_back_subscription(self):
        self.add_actor()
        db.set_setting("sync_on_subscribe", "false")
        with patch.object(Notifier, "send_notification", side_effect=RuntimeError("provider exploded")):
            result = toggle_subscription(
                "测试艺人", SubscribeModel(subscribed=True, start_date="today", backfill_history=False)
            )
        self.assertTrue(result["success"])
        with db.get_db() as conn:
            self.assertEqual(conn.execute(
                "SELECT is_subscribed FROM actors WHERE name='测试艺人'"
            ).fetchone()[0], 1)

    def test_manual_success_notifies_but_failure_and_local_duplicate_do_not(self):
        self.add_video()
        accepted = self.accepted_result()
        with patch.object(CD2Client, "add_offline_task", return_value=accepted), \
             patch.object(Notifier, "send_download_accepted", return_value={"success": True}) as notify:
            result = push_video_download("tx4885")
        self.assertTrue(result["success"])
        notify.assert_called_once()
        video, push_result = notify.call_args.args
        self.assertEqual(video["category"], "糖心VLOG")
        self.assertEqual(push_result["dest_folder"], accepted["dest_folder"])

        with patch.object(Notifier, "send_download_accepted") as duplicate_notify:
            duplicate = push_video_download("tx4885")
        self.assertEqual(duplicate.status_code, 409)
        duplicate_notify.assert_not_called()

        self.add_video("tx4886")
        with patch.object(CD2Client, "add_offline_task", return_value={
            "success": False, "status": "failed", "error": "rejected",
        }), patch.object(Notifier, "send_download_accepted") as failed_notify:
            failed = push_video_download("tx4886")
        self.assertFalse(failed["success"])
        failed_notify.assert_not_called()

    def test_automatic_transfer_uses_centralized_notification_helper(self):
        db.set_setting('base_url', 'https://example.test')
        db.set_setting('request_delay', '0')
        self.add_actor(subscribed=1, start_date="all")
        tag = 'https://example.test/video/tag/测试艺人/'
        url = 'https://example.test/video/tx4885/'
        pages = lambda requested: archive_html(tag, url) if '/tag/' in requested else detail_html(url, [('测试艺人', tag)], 'magnet:?xt=urn:btih:'+'a'*40)
        with patch.object(MadouScraper, "_get", side_effect=pages), \
             patch.object(CD2Client, "add_offline_task", return_value=self.accepted_result()), \
             patch.object(Notifier, "send_download_accepted", return_value={"success": True}) as notify:
            result = MadouScraper().fetch_actor_videos("测试艺人", max_pages=1, auto_push=True)
        self.assertTrue(result["success"])
        self.assertEqual(result["pushed_count"], 1)
        notify.assert_called_once()

    def test_successful_retry_also_notifies(self):
        self.add_video()
        with db.get_db() as conn:
            video_id = conn.execute("SELECT id FROM videos WHERE code='tx4885'").fetchone()[0]
            cursor = conn.execute(
                """INSERT INTO download_tasks
                   (video_id, video_code, video_title, actor_name, magnet, dest_folder, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'failed')""",
                (video_id, "tx4885", "测试作品", "白虎喵", "magnet:?xt=urn:btih:tx4885", "/old/path"),
            )
            task_id = cursor.lastrowid
        accepted = self.accepted_result()
        with patch.object(CD2Client, "add_offline_task", return_value=accepted), \
             patch.object(Notifier, "send_download_accepted", return_value={"success": True}) as notify:
            result = retry_task(task_id)
        self.assertTrue(result["success"])
        notify.assert_called_once()
        with db.get_db() as conn:
            task = conn.execute(
                "SELECT status, dest_folder, staging_folder FROM download_tasks WHERE id=?", (task_id,)
            ).fetchone()
        self.assertEqual(tuple(task), (
            "success", accepted["dest_folder"], accepted["staging_folder"],
        ))


if __name__ == "__main__":
    unittest.main()
