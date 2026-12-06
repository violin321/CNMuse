"""Tests for Stage 2 subscription auto-transfer guardrails across scraper and history backfill."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import database as db
from app.settings_validation import validate_settings_update


class SubscriptionGuardrailsTask1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_parse_keyword_blacklist_handles_commas_newlines_and_duplicates(self):
        from app.subscription_guardrails import parse_keyword_blacklist

        self.assertEqual(
            parse_keyword_blacklist("预告，花絮\nVR, 预告,  "),
            ["预告", "花絮", "VR"],
        )

    def test_evaluate_auto_transfer_guardrails_priority_and_distinct_actor_count(self):
        from app.subscription_guardrails import evaluate_auto_transfer_guardrails, format_guardrail_summary

        # Case-insensitive blacklist beats max_actors
        res_bl = evaluate_auto_transfer_guardrails(
            title="最新 VR 特别版",
            verified_actor_ids=[1, 2, 3, 4],
            keyword_blacklist="预告，花絮\nVR",
            max_actors_per_video=3,
            pushed_so_far=0,
            max_push_per_run=10,
        )
        self.assertFalse(res_bl["allowed"])
        self.assertEqual(res_bl["reason"], "keyword_blacklist")

        # Duplicate actor IDs count distinct actors only ([1, 1, 2] -> 2 <= 2 allowed)
        res_dup_ok = evaluate_auto_transfer_guardrails(
            title="正常单人作品",
            verified_actor_ids=[1, 1, 2],
            keyword_blacklist="预告",
            max_actors_per_video=2,
            pushed_so_far=0,
            max_push_per_run=10,
        )
        self.assertTrue(res_dup_ok["allowed"])

        # Exceeding max_actors_per_video -> blocked with max_actors
        res_actors = evaluate_auto_transfer_guardrails(
            title="圣诞群像特辑",
            verified_actor_ids=[1, 2, 3, 4],
            keyword_blacklist="预告",
            max_actors_per_video=3,
            pushed_so_far=0,
            max_push_per_run=10,
        )
        self.assertFalse(res_actors["allowed"])
        self.assertEqual(res_actors["reason"], "max_actors")

        # Exceeding max_push_per_run -> blocked with max_push_per_run
        res_cap = evaluate_auto_transfer_guardrails(
            title="正常作品",
            verified_actor_ids=[1],
            keyword_blacklist="",
            max_actors_per_video=3,
            pushed_so_far=10,
            max_push_per_run=10,
        )
        self.assertFalse(res_cap["allowed"])
        self.assertEqual(res_cap["reason"], "max_push_per_run")

        # 0 means unlimited
        res_zero = evaluate_auto_transfer_guardrails(
            title="正常作品",
            verified_actor_ids=[1, 2, 3, 4, 5],
            keyword_blacklist="",
            max_actors_per_video=0,
            pushed_so_far=50,
            max_push_per_run=0,
        )
        self.assertTrue(res_zero["allowed"])
        self.assertIn("人数超限 1", format_guardrail_summary({"max_actors": 1, "max_push_per_run": 3}))

    def test_settings_validation_bounds_for_subscription_guardrails(self):
        current = db.get_all_settings()
        allowed = set(db.DEFAULT_SETTINGS.keys())

        merged = validate_settings_update(
            current,
            {"subscription_max_actors_per_video": 3, "subscription_max_push_per_run": 10},
            allowed,
            db.SECRET_SETTING_KEYS,
        )
        self.assertEqual(merged["subscription_max_actors_per_video"], "3")
        self.assertEqual(merged["subscription_max_push_per_run"], "10")

        for bad_updates in (
            {"subscription_max_actors_per_video": -1},
            {"subscription_max_actors_per_video": 21},
            {"subscription_max_actors_per_video": "3.5"},
            {"subscription_max_push_per_run": -1},
            {"subscription_max_push_per_run": 201},
        ):
            with self.assertRaises(ValueError):
                validate_settings_update(current, bad_updates, allowed, db.SECRET_SETTING_KEYS)


class SubscriptionGuardrailsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_sync_all_subscribed_actors_shares_push_budget_and_reports_summary(self):
        from app.scraper import MadouScraper

        db.update_settings({
            "subscription_max_push_per_run": "2",
            "notification_channels_json": json.dumps({
                "telegram": {"enabled": True, "events": ["sync_digest"]},
            }),
            "telegram_bot_token": "123:tok",
            "telegram_chat_id": "999",
        })
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name, tag_url, is_subscribed) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 1)")
            conn.execute("INSERT INTO actors (name, tag_url, is_subscribed) VALUES ('玩偶姐姐', 'https://madouqu.com/video/tag/doll/', 1)")
            conn.commit()

        budgets_seen = []

        def fake_fetch(actor_name, max_pages=None, auto_push=None, **kwargs):
            budget = kwargs.get("push_budget_remaining")
            budgets_seen.append((actor_name, budget))
            if actor_name == "NANA":
                return {
                    "success": True, "partial": False, "discovered_new": 2, "pushed_count": 2,
                    "unchanged_count": 0, "skipped": 0, "failed_page_count": 0, "failed_detail_count": 0,
                    "guardrail_skipped": {"max_actors": 1, "max_push_per_run": 0, "keyword_blacklist": 0},
                }
            return {
                "success": True, "partial": False, "discovered_new": 2, "pushed_count": 0,
                "unchanged_count": 0, "skipped": 0, "failed_page_count": 0, "failed_detail_count": 0,
                "guardrail_skipped": {"max_actors": 0, "max_push_per_run": 2, "keyword_blacklist": 0},
            }

        scraper = MadouScraper()
        with patch.object(scraper, "fetch_actor_videos", side_effect=fake_fetch), \
             patch("app.scheduler.request_delivery_wakeup"):
            res = scraper.sync_all_subscribed_actors(max_pages=2)
        self.assertTrue(res["success"])
        self.assertEqual(budgets_seen, [("NANA", 2), ("玩偶姐姐", 0)])
        with db.get_db() as conn:
            d = dict(conn.execute("SELECT * FROM notification_deliveries ORDER BY id DESC LIMIT 1").fetchone())
        self.assertEqual(d["event_type"], "sync_summary")
        self.assertIn("防爆仓跳过：3 部", d["content"])
        self.assertIn("人数超限 1", d["content"])
        self.assertIn("达单轮上限 2", d["content"])

    def test_history_transfer_guardrails_exclude_blacklist_duplicate_and_cap_new_jobs(self):
        from app.jobs import _history_transfer_eligible, queue_actor_history_transfers

        db.update_settings({
            "auto_push_download": "true",
            "keyword_blacklist": "预告,花絮",
            "subscription_max_actors_per_video": "3",
            "subscription_max_push_per_run": "2",
        })
        actor_map = {}
        with db.get_db() as conn:
            a1 = conn.execute(
                "INSERT INTO actors (name, tag_url, is_subscribed, subscription_start_date, history_complete) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 1, 'all', 1)"
            ).lastrowid
            a2 = conn.execute("INSERT INTO actors (name, tag_url) VALUES ('演员2', 'https://madouqu.com/video/tag/a2/')").lastrowid
            a3 = conn.execute("INSERT INTO actors (name, tag_url) VALUES ('演员3', 'https://madouqu.com/video/tag/a3/')").lastrowid
            a4 = conn.execute("INSERT INTO actors (name, tag_url) VALUES ('演员4', 'https://madouqu.com/video/tag/a4/')").lastrowid

            def add_film(code, title, actor_ids, mdc_status="none", publish_time="2026-12-01"):
                magnet = f"magnet:?xt=urn:btih:{code.encode().hex().ljust(40, '0')[:40]}"
                url = f"https://madouqu.com/video/{code}/"
                vid = conn.execute(
                    "INSERT INTO videos (code, title, actor_name, detail_url, magnet, publish_time, mdc_status, in_emby) VALUES (?, ?, 'NANA', ?, ?, ?, ?, 0)",
                    (code, title, url, magnet, publish_time, mdc_status),
                ).lastrowid
                actor_map[vid] = actor_ids
                for idx, aid in enumerate(actor_ids):
                    conn.execute("INSERT INTO video_actors (video_id, actor_id, is_primary) VALUES (?, ?, ?)", (vid, aid, 1 if idx == 0 else 0))

            add_film("dup1", "正常但重复", [a1], mdc_status="duplicate_covered")
            add_film("bl1", "拍摄花絮合集", [a1])
            add_film("grp1", "四人圣诞拼盘", [a1, a2, a3, a4])
            add_film("ok1", "作品一", [a1], publish_time="2026-12-05")
            add_film("ok2", "作品二", [a1], publish_time="2026-12-04")
            add_film("ok3", "作品三", [a1], publish_time="2026-12-03")
            add_film("ok4", "作品四", [a1], publish_time="2026-12-02")
            conn.commit()

        fake_load = lambda conn, vid, url: {"verified_actor_ids": actor_map.get(vid, [])}
        with patch("app.source_metadata.load_detail_cache", side_effect=fake_load), \
             patch("app.source_metadata.transfer_metadata_matches", return_value=True):
            with db.get_db() as conn:
                eligible = _history_transfer_eligible(conn, "NANA")
            self.assertEqual(eligible, ["ok1", "ok2", "ok3", "ok4"])

            # Pre-queue ok1 as an already-queued duplicate job -> does not consume new cap of 2
            db.enqueue_background_job("push_video", {"code": "ok1", "history_actor": "NANA"}, dedupe_key="push_video:ok1")
            queued_res = queue_actor_history_transfers("NANA")
            self.assertEqual(queued_res["transfer_queued"], 2)
            self.assertEqual(queued_res["transfer_skipped"], 1)
            self.assertEqual(queued_res["guardrail_skipped"]["max_push_per_run"], 1)


if __name__ == "__main__":
    unittest.main()
