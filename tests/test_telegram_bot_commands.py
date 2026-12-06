"""Tests for Stage 3 Telegram Bot Long Polling command parser, auth, short tokens, and callbacks."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from app import database as db
from app.settings_validation import validate_settings_update


class TelegramBotCommandsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()
        db.update_settings({
            "telegram_bot_token": "123456:secret-token-xyz",
            "telegram_chat_id": "10001",
            "telegram_allowed_chat_ids": "-10020002, 10003",
            "cnmuse_public_url": "https://cnmuse.example.test",
        })

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_parse_bot_command_handles_slash_chinese_and_direct_codes(self):
        from app.telegram_bot import parse_bot_command

        self.assertEqual(parse_bot_command("/sub NANA"), {"action": "sub", "query": "NANA"})
        self.assertEqual(parse_bot_command("/actor@mybot 玩偶姐姐"), {"action": "sub", "query": "玩偶姐姐"})
        self.assertEqual(parse_bot_command("订阅 NANA"), {"action": "sub", "query": "NANA"})
        self.assertEqual(parse_bot_command("搜演员 小欣奈"), {"action": "sub", "query": "小欣奈"})
        self.assertEqual(parse_bot_command("/search 丝袜"), {"action": "search", "query": "丝袜"})
        self.assertEqual(parse_bot_command("搜片 丝袜"), {"action": "search", "query": "丝袜"})
        self.assertEqual(parse_bot_command("TX-4165"), {"action": "search", "query": "TX-4165"})
        self.assertEqual(parse_bot_command("jdsy-280"), {"action": "search", "query": "jdsy-280"})
        self.assertEqual(parse_bot_command("/status"), {"action": "status", "query": ""})
        self.assertEqual(parse_bot_command("/help"), {"action": "help", "query": ""})
        self.assertIsNone(parse_bot_command("你好啊随便聊聊"))

    def test_settings_validation_and_masking_for_allowed_chat_ids(self):
        current = db.get_all_settings()
        allowed = set(db.DEFAULT_SETTINGS.keys())

        ok = validate_settings_update(
            current,
            {"telegram_bot_commands_enabled": True, "telegram_allowed_chat_ids": "-10020002, 10003"},
            allowed,
            db.SECRET_SETTING_KEYS,
        )
        self.assertEqual(ok["telegram_bot_commands_enabled"], "true")
        self.assertEqual(ok["telegram_allowed_chat_ids"], "-10020002,10003")

        with self.assertRaises(ValueError):
            validate_settings_update(current, {"telegram_allowed_chat_ids": "abc,10001"}, allowed, db.SECRET_SETTING_KEYS)

        public = db.get_public_settings()
        self.assertEqual(public["telegram_allowed_chat_ids"], "")
        self.assertTrue(public["telegram_allowed_chat_ids_configured"])
        self.assertNotIn("-10020002", json.dumps(public))

    def test_unauthorized_chat_id_is_silently_ignored(self):
        from app.telegram_bot import TelegramBotService

        svc = TelegramBotService()
        with patch.object(svc, "_api_post") as api_post, \
             patch("app.source_search.search_source_actors") as search_actors:
            res_msg = svc.handle_update({"message": {"chat": {"id": 999999}, "text": "/sub NANA"}})
            res_cb = svc.handle_update({
                "callback_query": {
                    "id": "cb1",
                    "data": "sub:fake:today",
                    "message": {"chat": {"id": 999999}, "message_id": 10},
                }
            })
        self.assertEqual(res_msg["ignored"], "unauthorized")
        self.assertEqual(res_cb["ignored"], "unauthorized")
        api_post.assert_not_called()
        search_actors.assert_not_called()

    def test_authorized_sub_command_issues_short_tokens_and_handles_callback_and_expiry(self):
        from app.telegram_bot import TelegramBotService

        svc = TelegramBotService(token_ttl_seconds=1800)
        sent = []
        long_actor_name = "超长中文演员名称测试" * 4

        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.search_source_actors", return_value={
                 "success": True,
                 "query": long_actor_name,
                 "total": 1,
                 "items": [{
                     "wordpress_tag_id": 756,
                     "name": long_actor_name,
                     "tag_slug": "long-actor",
                     "tag_url": "https://madouqu.com/video/tag/long-actor/",
                     "video_count": 42,
                     "exists_locally": False,
                     "is_subscribed": False,
                 }],
             }):
            res = svc.handle_update({"message": {"chat": {"id": 10001}, "text": f"/sub {long_actor_name}"}})

        self.assertEqual(res["handled"], "sub")
        self.assertEqual(sent[0][0], "sendMessage")
        markup = sent[0][1]["reply_markup"]["inline_keyboard"]
        all_cb = [btn["callback_data"] for row in markup for btn in row if "callback_data" in btn]
        self.assertTrue(all_cb)
        for cb in all_cb:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)

        today_cb = next(cb for cb in all_cb if cb.endswith(":today"))
        sent.clear()
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.import_and_subscribe_actor", return_value={
                 "success": True, "name": long_actor_name, "is_subscribed": 1,
                 "subscription_start_date": "2026-12-06", "job_id": 55, "backfill_job_id": None,
             }) as import_sub:
            cb_res = svc.handle_update({
                "callback_query": {
                    "id": "cb2",
                    "data": today_cb,
                    "message": {"chat": {"id": 10001}, "message_id": 22},
                }
            })
        self.assertEqual(cb_res["handled"], "callback_sub")
        import_sub.assert_called_once()
        self.assertEqual(import_sub.call_args.kwargs["start_date"], "today")
        self.assertEqual(sent[0][0], "answerCallbackQuery")

        # Expired / forged token must be rejected without calling import
        sent.clear()
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.import_and_subscribe_actor") as import_sub:
            exp_res = svc.handle_update({
                "callback_query": {
                    "id": "cb3",
                    "data": "sub:nonexistenttoken:today",
                    "message": {"chat": {"id": 10001}, "message_id": 23},
                }
            })
        self.assertEqual(exp_res["handled"], "callback_expired")
        import_sub.assert_not_called()

    def test_authorized_direct_code_search_and_video_push_callback(self):
        from app.telegram_bot import TelegramBotService

        svc = TelegramBotService()
        sent = []
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.search_source_videos", return_value={
                 "success": True,
                 "query": "TX-4165",
                 "total": 1,
                 "items": [{
                     "code": "tx4165",
                     "title": "原味丝袜回收",
                     "detail_url": "https://madouqu.com/video/tx4165/",
                     "publish_time": "2026-06-14",
                     "actors": ["NANA"],
                     "exact_code_match": True,
                     "in_local": False,
                     "in_emby": False,
                 }],
             }):
            res = svc.handle_update({"message": {"chat": {"id": -10020002}, "text": "TX-4165"}})

        self.assertEqual(res["handled"], "search")
        markup = sent[0][1]["reply_markup"]["inline_keyboard"]
        push_cb = next(btn["callback_data"] for row in markup for btn in row if btn.get("callback_data", "").endswith(":push"))
        self.assertLessEqual(len(push_cb.encode("utf-8")), 64)

        sent.clear()
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.import_source_video", return_value={
                 "success": True,
                 "video": {"code": "tx4165", "title": "原味丝袜回收"},
                 "created": True,
                 "pushed": True,
                 "push_skipped_reason": "",
             }) as import_vid:
            cb_res = svc.handle_update({
                "callback_query": {
                    "id": "cb4",
                    "data": push_cb,
                    "message": {"chat": {"id": -10020002}, "message_id": 30},
                }
            })
        self.assertEqual(cb_res["handled"], "callback_vid")
        import_vid.assert_called_once_with("https://madouqu.com/video/tx4165/", auto_push=True)

    def test_private_chat_direct_name_searches_actors_then_falls_back_to_videos(self):
        from app.telegram_bot import TelegramBotService, parse_bot_command

        self.assertEqual(parse_bot_command("玩偶姐姐", is_private=True), {"action": "smart", "query": "玩偶姐姐"})
        self.assertIsNone(parse_bot_command("玩偶姐姐", is_private=False))

        svc = TelegramBotService()
        sent = []
        # Case 1: private DM direct actor name matches actor -> actor subscribe card
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.search_source_actors", return_value={
                 "success": True, "query": "玩偶姐姐", "total": 1,
                 "items": [{
                     "wordpress_tag_id": 12, "name": "玩偶姐姐", "tag_slug": "doll",
                     "tag_url": "https://madouqu.com/video/tag/doll/", "video_count": 50,
                     "exists_locally": False, "is_subscribed": False,
                 }],
             }) as search_actors, \
             patch("app.source_search.search_source_videos") as search_videos:
            res = svc.handle_update({"message": {"chat": {"id": 10001, "type": "private"}, "text": "玩偶姐姐"}})

        self.assertEqual(res["handled"], "smart")
        search_actors.assert_called_once_with("玩偶姐姐", limit=5)
        search_videos.assert_not_called()
        self.assertIn("玩偶姐姐", sent[0][1]["text"])
        cb_30 = next(
            btn["callback_data"]
            for row in sent[0][1]["reply_markup"]["inline_keyboard"]
            for btn in row
            if btn.get("callback_data", "").endswith(":30_days")
        )

        # Clicking 30_days sets start_date="30_days" and backfill_history=True
        with patch.object(svc, "_api_post", return_value={"ok": True}), \
             patch("app.source_search.import_and_subscribe_actor", return_value={
                 "success": True, "name": "玩偶姐姐", "is_subscribed": 1,
                 "subscription_start_date": "2026-11-06", "job_id": 77, "backfill_job_id": 78,
             }) as import_sub:
            svc.handle_update({
                "callback_query": {"id": "cb30", "data": cb_30, "message": {"chat": {"id": 10001, "type": "private"}}}
            })
        self.assertEqual(import_sub.call_args.kwargs["start_date"], "30_days")
        self.assertTrue(import_sub.call_args.kwargs["backfill_history"])

        # Case 2: private DM non-actor keyword falls back to video search
        sent.clear()
        with patch.object(svc, "_api_post", side_effect=lambda method, payload: sent.append((method, payload)) or {"ok": True}), \
             patch("app.source_search.search_source_actors", return_value={"success": True, "query": "丝袜", "total": 0, "items": []}), \
             patch("app.source_search.search_source_videos", return_value={
                 "success": True, "query": "丝袜", "total": 1,
                 "items": [{
                     "code": "tx9001", "title": "丝袜测试", "detail_url": "https://madouqu.com/video/tx9001/",
                     "publish_time": "2026-12-06", "actors": ["NANA"], "exact_code_match": False,
                     "in_local": False, "in_emby": False,
                 }],
             }):
            res2 = svc.handle_update({"message": {"chat": {"id": 10001, "type": "private"}, "text": "丝袜"}})
        self.assertEqual(res2["handled"], "smart")
        self.assertIn("丝袜测试", sent[0][1]["text"])

        # Case 3: group chat plain text must still be ignored
        with patch.object(svc, "_api_post") as api_post:
            res3 = svc.handle_update({"message": {"chat": {"id": -10020002, "type": "supergroup"}, "text": "随便聊一句"}})
        self.assertEqual(res3["ignored"], "unrecognized")
        api_post.assert_not_called()

    def test_actor_and_video_photo_cards_send_spoiler_and_recent_works(self):
        from app.telegram_bot import TelegramBotService

        db.update_settings({"telegram_spoiler": "true"})
        svc = TelegramBotService()
        photo_calls = []

        with patch.object(svc, "_load_cover_jpeg", return_value=b"\xff\xd8\xff\xe0fakejpeg"), \
             patch.object(svc, "_api_post_multipart", side_effect=lambda method, form, files: photo_calls.append((method, form, files)) or {"ok": True}), \
             patch("app.source_search.search_source_actors", return_value={
                 "success": True, "query": "玩偶姐姐", "total": 1,
                 "items": [{
                     "wordpress_tag_id": 12, "name": "玩偶姐姐", "tag_slug": "doll",
                     "tag_url": "https://madouqu.com/video/tag/doll/", "video_count": 50,
                     "exists_locally": False, "is_subscribed": False,
                     "cover_url": "https://img.madouqu.com/doll.webp",
                     "recent_works": [{"code": "hkd-01", "title": "森林第一集", "publish_time": "2026-05-12"}],
                 }],
             }):
            res = svc.handle_update({"message": {"chat": {"id": 10001, "type": "private"}, "text": "玩偶姐姐"}})

        self.assertEqual(res["handled"], "smart")
        self.assertEqual(len(photo_calls), 1)
        method, form, files = photo_calls[0]
        self.assertEqual(method, "sendPhoto")
        self.assertEqual(form["has_spoiler"], "true")
        self.assertIn("代表 / 近期作品", form["caption"])
        self.assertIn("森林第一集", form["caption"])
        self.assertIn("原站作品页", form["reply_markup"])
        self.assertIn("photo", files)

    def test_load_cover_jpeg_imports_image_proxy_and_caches_card_variant(self):
        from app.telegram_bot import TelegramBotService

        fake_jpeg = b"\xff\xd8\xff\xe0" + b"0" * 64 + b"\xff\xd9"
        with patch.object(db, "DATA_DIR", self.tmp.name), \
             patch("app.image_proxy.validate_cover_url") as val, \
             patch("app.image_proxy.fetch_cover_as_jpeg", return_value=fake_jpeg) as fetcher, \
             patch("app.image_proxy.resize_cover_as_jpeg", return_value=fake_jpeg) as resizer:
            first = TelegramBotService._load_cover_jpeg("https://img.madouqu.com/wp-content/uploads/2026/12/test.webp")
            second = TelegramBotService._load_cover_jpeg("https://img.madouqu.com/wp-content/uploads/2026/12/test.webp")

        self.assertEqual(first, fake_jpeg)
        self.assertEqual(second, fake_jpeg)
        self.assertEqual(val.call_count, 2)
        fetcher.assert_called_once()
        resizer.assert_called_once()


if __name__ == "__main__":
    unittest.main()
