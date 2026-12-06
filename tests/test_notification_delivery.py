"""Tests for Stage 1 multi-channel notification delivery, outbox retry, TG spoiler/deep-links, and digests."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import database as db
from app.settings_validation import validate_settings_update


class NotificationDeliveryTask1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_notification_deliveries_schema_created_idempotently(self):
        db.init_db()
        with db.get_db() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(notification_deliveries)").fetchall()}
            self.assertTrue({
                "id", "notification_id", "channel", "event_type", "title", "content",
                "cover_url", "extra_json", "status", "attempt", "max_attempts",
                "next_retry_at", "last_error", "created_at", "updated_at", "sent_at",
            }.issubset(cols))
            nid = conn.execute(
                """INSERT INTO app_notifications (event_type, level, title, content, created_at)
                   VALUES ('info', 'info', 't', 'c', '2026-12-06T00:00:00')"""
            ).lastrowid
            conn.execute(
                """INSERT INTO notification_deliveries
                   (notification_id, channel, event_type, title, content, next_retry_at, created_at, updated_at)
                   VALUES (?, 'telegram', 'info', 't', 'c', '2026-12-06T00:00:00', '2026-12-06T00:00:00', '2026-12-06T00:00:00')""",
                (nid,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO notification_deliveries
                       (notification_id, channel, event_type, title, content, next_retry_at, created_at, updated_at)
                       VALUES (?, 'telegram', 'info', 't', 'c', '2026-12-06T00:00:00', '2026-12-06T00:00:00', '2026-12-06T00:00:00')""",
                    (nid,),
                )

    def test_legacy_settings_map_to_active_channel_with_all_groups(self):
        from app.notification_delivery import (
            EVENT_GROUPS,
            SUPPORTED_CHANNELS,
            resolve_notification_channels,
        )

        disabled = resolve_notification_channels({"webhook_enabled": "false", "webhook_type": "telegram", "notification_channels_json": ""})
        self.assertEqual(set(disabled.keys()), set(SUPPORTED_CHANNELS))
        self.assertTrue(all(not cfg["enabled"] for cfg in disabled.values()))

        legacy = resolve_notification_channels({"webhook_enabled": "true", "webhook_type": "telegram", "notification_channels_json": ""})
        self.assertTrue(legacy["telegram"]["enabled"])
        self.assertEqual(set(legacy["telegram"]["events"]), set(EVENT_GROUPS))
        for ch in SUPPORTED_CHANNELS:
            if ch != "telegram":
                self.assertFalse(legacy[ch]["enabled"])

    def test_validate_notification_channels_json_rejects_unknown_channel_and_group(self):
        current = db.get_all_settings()
        allowed = set(db.DEFAULT_SETTINGS.keys())
        valid_payload = json.dumps({
            "telegram": {"enabled": True, "events": ["review_alerts", "emby_ready"]},
            "bark": {"enabled": False, "events": ["review_alerts"]},
        })
        merged = validate_settings_update(
            current,
            {
                "notification_channels_json": valid_payload,
                "telegram_spoiler": True,
                "cnmuse_public_url": "https://cnmuse.example.test/",
            },
            allowed,
            db.SECRET_SETTING_KEYS,
        )
        self.assertEqual(merged["telegram_spoiler"], "true")
        self.assertEqual(merged["cnmuse_public_url"], "https://cnmuse.example.test")
        self.assertEqual(merged["webhook_enabled"], "true")

        for bad in (
            "not-json",
            json.dumps({"sms": {"enabled": True, "events": ["review_alerts"]}}),
            json.dumps({"telegram": {"enabled": True, "events": ["spam_group"]}}),
        ):
            with self.assertRaises(ValueError):
                validate_settings_update(current, {"notification_channels_json": bad}, allowed, db.SECRET_SETTING_KEYS)

        with self.assertRaises(ValueError):
            validate_settings_update(current, {"cnmuse_public_url": "javascript:alert(1)"}, allowed, db.SECRET_SETTING_KEYS)

    def test_event_group_mapping_and_delivery_failed_never_routes(self):
        from app.notification_delivery import event_group_for, matching_channels_for_event

        self.assertEqual(event_group_for("emby_imported"), "emby_ready")
        self.assertEqual(event_group_for("mdc_metadata_conflict"), "review_alerts")
        self.assertEqual(event_group_for("collection_review"), "review_alerts")
        self.assertEqual(event_group_for("sync_summary"), "sync_digest")
        self.assertEqual(event_group_for("subscription"), "sync_digest")
        self.assertEqual(event_group_for("download_push"), "transfer_process")
        self.assertIsNone(event_group_for("delivery_failed"))
        self.assertIsNone(event_group_for("test"))

        settings = {
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["emby_ready", "sync_digest"]},
                "bark": {"enabled": True, "events": ["review_alerts"]},
            })
        }
        self.assertEqual(matching_channels_for_event("emby_imported", settings), ["telegram"])
        self.assertEqual(matching_channels_for_event("mdc_metadata_conflict", settings), ["bark"])
        self.assertEqual(matching_channels_for_event("delivery_failed", settings), [])

    def test_wecom_webhook_url_is_secret_and_masked_in_public_settings(self):
        db.update_settings({"wecom_webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret123"})
        public = db.get_public_settings()
        self.assertEqual(public["wecom_webhook_url"], "")
        self.assertTrue(public["wecom_webhook_url_configured"])
        self.assertIn("notification_channels", public)
        self.assertNotIn("secret123", json.dumps(public))


class NotificationDeliveryTask2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_telegram_spoiler_sent_for_remote_url_and_cached_upload(self):
        from app.notifier import Notifier

        db.update_settings({
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
            "telegram_spoiler": "true",
        })
        calls = []

        def fake_post(url, *, json_data=None, form_data=None, files_data=None, channel=""):
            calls.append((url, json_data, form_data, files_data))
            if len(calls) == 1:
                # Remote sendPhoto succeeds in first scenario
                return None
            if len(calls) == 2:
                # Fail remote sendPhoto to force cached cover upload fallback
                raise ValueError("remote cover blocked")
            return None

        with patch.object(Notifier, "_post_checked", side_effect=fake_post), \
             patch.object(Notifier, "_cached_cover_bytes", return_value=b"\xff\xd8\xff\xd9"):
            res1 = Notifier.deliver_to_channel(
                "telegram", "新片入库", "番号：tx4165",
                cover_url="https://img.example.test/c.jpg", event_type="emby_imported",
                extra={"code": "tx4165", "title": "测试片"},
            )
            self.assertTrue(res1["success"])
            self.assertTrue(calls[0][1]["has_spoiler"])

            res2 = Notifier.deliver_to_channel(
                "telegram", "新片入库", "番号：tx4165",
                cover_url="https://img.example.test/c.jpg", event_type="emby_imported",
                extra={"code": "tx4165", "title": "测试片"},
            )
            self.assertTrue(res2["success"])
            self.assertEqual(calls[2][2]["has_spoiler"], "true")

    def test_telegram_reply_markup_deep_links_and_no_duplicate_on_split(self):
        from app.notifier import Notifier

        db.update_settings({
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
            "cnmuse_public_url": "https://cnmuse.example.test/",
        })
        review_markup = Notifier.build_telegram_reply_markup(
            "collection_review",
            {"code": "TX-4165", "detail_url": "https://madouqu.com/video/tx4165/"},
            "https://cnmuse.example.test/",
        )
        self.assertEqual(
            review_markup["inline_keyboard"][0][0]["url"],
            "https://cnmuse.example.test/?tab=workbench&q=TX-4165",
        )
        self.assertEqual(
            review_markup["inline_keyboard"][0][1]["url"],
            "https://madouqu.com/video/tx4165/",
        )

        emby_markup = Notifier.build_telegram_reply_markup(
            "emby_imported",
            {"code": "TX-4165"},
            "https://cnmuse.example.test",
        )
        self.assertEqual(
            emby_markup["inline_keyboard"][0][0]["url"],
            "https://cnmuse.example.test/?tab=library&q=TX-4165",
        )
        self.assertIsNone(Notifier.build_telegram_reply_markup("emby_imported", {"code": "TX-4165"}, ""))

        # Split long message (>900 chars): reply_markup must only attach to sendMessage, not sendPhoto
        sent = []
        with patch.object(Notifier, "_post_checked", side_effect=lambda url, **kw: sent.append((url, kw))):
            long_overview = "很长的详情" * 260
            res = Notifier.deliver_to_channel(
                "telegram", "长消息", long_overview,
                cover_url="https://img.example.test/c.jpg",
                event_type="mdc_fallback",
                extra={"code": "TX-4165", "overview": long_overview},
            )
            self.assertTrue(res["success"])
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0][0].endswith("/sendPhoto"))
        self.assertNotIn("reply_markup", sent[0][1]["json_data"])
        self.assertTrue(sent[1][0].endswith("/sendMessage"))
        self.assertIn("reply_markup", sent[1][1]["json_data"])

    def test_wecom_and_generic_webhook_isolation(self):
        from app.notifier import Notifier

        db.update_settings({
            "webhook_type": "generic",
            "webhook_url": "https://generic.example.test/hook",
            "wecom_webhook_url": "",
        })
        with patch.object(Notifier, "_post_checked") as post:
            res = Notifier.deliver_to_channel("wecom", "标题", "内容")
            self.assertFalse(res["success"])
            self.assertIn("企业微信", res["error"])
            post.assert_not_called()

        # Legacy wecom installation using webhook_url continues working when webhook_type == wecom
        db.update_settings({"webhook_type": "wecom"})
        with patch.object(Notifier, "_post_checked") as post:
            res = Notifier.deliver_to_channel("wecom", "标题", "内容")
            self.assertTrue(res["success"])
            post.assert_called_once()
            self.assertEqual(post.call_args.args[0], "https://generic.example.test/hook")

    def test_test_notification_endpoint_targets_explicit_channel(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.notifier import Notifier
        from app.security import SESSION_COOKIE_NAME, create_control_session

        db.update_settings({
            "webhook_type": "telegram",
            "bark_key": "bark-secret-key",
            "bark_server_url": "https://bark.example.test",
        })
        with patch.dict(os.environ, {"CNMUSE_USERNAME": "qa", "CNMUSE_PASSWORD": "local-notification-test-only"}), \
             patch("app.api.start_scheduler"), TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
            headers = {"Origin": "http://testserver"}
            with patch.object(Notifier, "_post_checked") as post:
                resp = client.post(
                    "/api/settings/test-notification",
                    json={"channel": "bark"},
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.json()["success"])
                post.assert_called_once()
                self.assertEqual(post.call_args.kwargs["channel"], "bark")

                bad = client.post(
                    "/api/settings/test-notification",
                    json={"channel": "sms"},
                    headers=headers,
                )
                self.assertEqual(bad.status_code, 422)


class NotificationDeliveryTask3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_dispatch_multi_channel_routing_and_dedupe_prevents_duplicate_delivery(self):
        from app.notification_delivery import dispatch_notification
        from app.notifier import Notifier

        db.update_settings({
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["emby_ready"]},
                "bark": {"enabled": True, "events": ["review_alerts"]},
            }),
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
            "bark_key": "bark-key-secret",
        })
        sent_channels = []

        def fake_deliver(channel, title, content, **kw):
            sent_channels.append(channel)
            return {"success": True, "channel": channel, "message": "ok"}

        with patch.object(Notifier, "deliver_to_channel", side_effect=fake_deliver):
            r1 = dispatch_notification(
                "元数据冲突", "编号：tx4165",
                event_type="mdc_metadata_conflict",
                code="tx4165",
                dedupe_key="conflict:tx4165:v1",
                defer=False,
            )
            r2 = dispatch_notification(
                "元数据冲突", "编号：tx4165",
                event_type="mdc_metadata_conflict",
                code="tx4165",
                dedupe_key="conflict:tx4165:v1",
                defer=False,
            )
        self.assertTrue(r1["success"])
        self.assertTrue(r2["deduped"])
        self.assertEqual(sent_channels, ["bark"])
        with db.get_db() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0]
            self.assertEqual(cnt, 1)

    def test_outbox_backoff_retries_and_exhaustion_records_delivery_failed_without_loop(self):
        from app.notification_delivery import dispatch_notification, process_due_deliveries
        from app.notifier import Notifier

        db.update_settings({
            "notification_channels_json": json.dumps({
                "bark": {"enabled": True, "events": ["review_alerts"]},
            }),
            "bark_key": "bark-key-secret",
        })
        t0 = datetime.now()
        with patch("app.scheduler.request_delivery_wakeup"):
            res = dispatch_notification(
                "任务失败", "详情包含 token=supersecret123",
                event_type="job_failed",
                defer=True,
            )
        self.assertEqual(len(res["delivery_ids"]), 1)
        did = res["delivery_ids"][0]

        with patch.object(Notifier, "deliver_to_channel", return_value={"success": False, "channel": "bark", "error": "网络超时"}):
            # Attempt 1 -> pending +30s
            process_due_deliveries(now=t0 + timedelta(seconds=1))
            with db.get_db() as conn:
                row1 = dict(conn.execute("SELECT * FROM notification_deliveries WHERE id=?", (did,)).fetchone())
            self.assertEqual(row1["status"], "pending")
            self.assertEqual(row1["attempt"], 1)
            self.assertNotIn("supersecret123", row1["content"])

            # Too early (+10s) -> skipped
            skipped = process_due_deliveries(now=t0 + timedelta(seconds=10))
            self.assertEqual(skipped["processed"], 0)

            # Attempt 2 (+35s) -> pending +120s
            process_due_deliveries(now=t0 + timedelta(seconds=35))
            with db.get_db() as conn:
                row2 = dict(conn.execute("SELECT * FROM notification_deliveries WHERE id=?", (did,)).fetchone())
            self.assertEqual(row2["status"], "pending")
            self.assertEqual(row2["attempt"], 2)

            # Attempt 3 (+160s) -> exhausted failed
            process_due_deliveries(now=t0 + timedelta(seconds=160))
            with db.get_db() as conn:
                row3 = dict(conn.execute("SELECT * FROM notification_deliveries WHERE id=?", (did,)).fetchone())
                failed_notices = conn.execute("SELECT * FROM app_notifications WHERE event_type='delivery_failed'").fetchall()
                total_deliveries = conn.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0]
            self.assertEqual(row3["status"], "failed")
            self.assertEqual(row3["attempt"], 3)
            self.assertEqual(len(failed_notices), 1)
            # delivery_failed must NEVER generate its own external delivery row
            self.assertEqual(total_deliveries, 1)

    def test_retry_delivery_api_guards_and_resends(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.notification_delivery import dispatch_notification, process_due_deliveries
        from app.notifier import Notifier
        from app.security import SESSION_COOKIE_NAME, create_control_session

        db.update_settings({
            "notification_channels_json": json.dumps({
                "bark": {"enabled": True, "events": ["review_alerts"]},
            }),
            "bark_key": "bark-key-secret",
        })
        with patch("app.scheduler.request_delivery_wakeup"):
            res = dispatch_notification("告警", "需要重试", event_type="job_failed", defer=True)
        did = res["delivery_ids"][0]

        # Force delivery to failed state
        with db.get_db() as conn:
            conn.execute("UPDATE notification_deliveries SET status='failed', attempt=3, last_error='timeout' WHERE id=?", (did,))
            conn.commit()

        with patch.dict(os.environ, {"CNMUSE_USERNAME": "qa", "CNMUSE_PASSWORD": "local-notification-test-only"}), \
             patch("app.api.start_scheduler"), patch("app.scheduler.request_delivery_wakeup"), TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
            headers = {"Origin": "http://testserver"}

            # Missing id -> 404
            self.assertEqual(client.post("/api/notifications/deliveries/999999/retry", headers=headers).status_code, 404)

            # Failed id -> 200 resets to pending
            ok_resp = client.post(f"/api/notifications/deliveries/{did}/retry", headers=headers)
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(ok_resp.json()["success"])

            # Already pending -> 409
            self.assertEqual(client.post(f"/api/notifications/deliveries/{did}/retry", headers=headers).status_code, 409)

            # Process succeeds -> status='sent', retry returns 409
            with patch.object(Notifier, "deliver_to_channel", return_value={"success": True, "channel": "bark", "message": "ok"}):
                process_due_deliveries(delivery_ids=[did])
            self.assertEqual(client.post(f"/api/notifications/deliveries/{did}/retry", headers=headers).status_code, 409)

            # Snapshot includes delivery badge and no secrets
            snap = client.get("/api/notifications").json()
            self.assertIn("deliveries", snap["items"][0])
            self.assertEqual(snap["items"][0]["deliveries"][0]["status"], "sent")
            self.assertEqual(snap["items"][0]["deliveries"][0]["channel"], "bark")
            self.assertNotIn("bark-key-secret", json.dumps(snap))


class NotificationDeliveryTask4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_batch_actor_sync_suppresses_item_push_and_emits_single_summary(self):
        from app.scraper import MadouScraper

        db.update_settings({
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["sync_digest", "transfer_process"]},
            }),
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
        })
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url, is_subscribed) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 1)"
            )
            conn.commit()

        seen_flags = []

        def fake_fetch(actor_name, max_pages=None, auto_push=None, **kwargs):
            seen_flags.append(kwargs.get("suppress_item_notify"))
            return {
                "success": True,
                "partial": False,
                "discovered_new": 3,
                "pushed_count": 3,
                "unchanged_count": 2,
                "skipped": 0,
                "failed_page_count": 0,
                "failed_detail_count": 0,
            }

        scraper = MadouScraper()
        with patch.object(scraper, "fetch_actor_videos", side_effect=fake_fetch), \
             patch("app.scheduler.request_delivery_wakeup"):
            res = scraper.sync_all_subscribed_actors(max_pages=2)
        self.assertTrue(res["success"])
        self.assertEqual(seen_flags, [True])
        with db.get_db() as conn:
            deliveries = [dict(r) for r in conn.execute("SELECT * FROM notification_deliveries").fetchall()]
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["event_type"], "sync_summary")
        self.assertIn("新入队转存：3 部", deliveries[0]["content"])

    def test_batch_actor_sync_idle_run_stays_silent(self):
        from app.scraper import MadouScraper

        db.update_settings({
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["sync_digest", "review_alerts"]},
            }),
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
        })
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url, is_subscribed) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 1)"
            )
            conn.commit()

        scraper = MadouScraper()
        with patch.object(
            scraper,
            "fetch_actor_videos",
            return_value={
                "success": True,
                "partial": False,
                "discovered_new": 0,
                "pushed_count": 0,
                "unchanged_count": 10,
                "skipped": 0,
                "failed_page_count": 0,
                "failed_detail_count": 0,
            },
        ), patch("app.scheduler.request_delivery_wakeup"):
            scraper.sync_all_subscribed_actors(max_pages=2)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM app_notifications").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0], 0)

    def test_emby_sync_small_batch_sends_individual_and_large_batch_collapses(self):
        from unittest.mock import Mock
        from app.emby_client import EmbyClient

        db.update_settings({
            "emby_enabled": "true",
            "emby_server_url": "http://emby.test:8096",
            "emby_api_key": "emby-key",
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["emby_ready", "sync_digest"]},
            }),
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
        })

        # Small batch: 2 new videos -> 2 individual emby_imported deliveries
        with db.get_db() as conn:
            for code in ("tx901", "tx902"):
                conn.execute(
                    "INSERT INTO videos (code, title, actor_name, detail_url, cover_url) VALUES (?, ?, 'NANA', ?, ?)",
                    (code, f"片名 {code}", f"https://madouqu.com/video/{code}/", f"https://img.example.test/{code}.jpg"),
                )
            conn.commit()

        mock_small = Mock(status_code=200)
        mock_small.json.return_value = {
            "TotalRecordCount": 2,
            "Items": [
                {"Id": "1001", "Name": "TX-901 片名 tx901", "Path": "/media/NANA/TX-901/TX-901.strm"},
                {"Id": "1002", "Name": "TX-902 片名 tx902", "Path": "/media/NANA/TX-902/TX-902.strm"},
            ],
        }
        with patch("app.emby_client.requests.get", return_value=mock_small), \
             patch("app.scheduler.request_delivery_wakeup"):
            self.assertTrue(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            d_small = [dict(r) for r in conn.execute("SELECT * FROM notification_deliveries ORDER BY id").fetchall()]
        self.assertEqual([d["event_type"] for d in d_small], ["emby_imported", "emby_imported"])

        # Large batch: 6 new videos -> 0 new emby_imported deliveries, 1 sync_summary delivery
        with db.get_db() as conn:
            conn.execute("DELETE FROM notification_deliveries")
            for idx in range(1, 7):
                code = f"tx91{idx}"
                conn.execute(
                    "INSERT INTO videos (code, title, actor_name, detail_url) VALUES (?, ?, 'NANA', ?)",
                    (code, f"批量 {code}", f"https://madouqu.com/video/{code}/"),
                )
            conn.commit()

        large_items = [
            {"Id": "1001", "Name": "TX-901 片名 tx901", "Path": "/media/NANA/TX-901/TX-901.strm"},
            {"Id": "1002", "Name": "TX-902 片名 tx902", "Path": "/media/NANA/TX-902/TX-902.strm"},
        ] + [
            {"Id": str(2000 + idx), "Name": f"TX-91{idx} 批量 tx91{idx}", "Path": f"/media/NANA/TX-91{idx}/TX-91{idx}.strm"}
            for idx in range(1, 7)
        ]
        mock_large = Mock(status_code=200)
        mock_large.json.return_value = {"TotalRecordCount": len(large_items), "Items": large_items}
        with patch("app.emby_client.requests.get", return_value=mock_large), \
             patch("app.scheduler.request_delivery_wakeup"):
            self.assertTrue(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            d_large = [dict(r) for r in conn.execute("SELECT * FROM notification_deliveries ORDER BY id").fetchall()]
            in_app_imported = conn.execute("SELECT COUNT(*) FROM app_notifications WHERE event_type='emby_imported'").fetchone()[0]
        self.assertEqual([d["event_type"] for d in d_large], ["sync_summary"])
        self.assertIn("Emby 新入库：6 部", d_large[0]["content"])
        # All 2 + 6 = 8 items remain preserved in in-app app_notifications
        self.assertEqual(in_app_imported, 8)


if __name__ == "__main__":
    unittest.main()
