"""Multi-actor video ownership regressions; all data is isolated and offline."""
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.api import app
from app.scraper import MadouScraper
from app.source_parser import PARSER_VERSION
from app.security import clear_login_rate_limits


class MultiActorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "multi-actor.db")
        db.init_db()
        clear_login_rate_limits()
        self.env = patch.dict(os.environ, {
            "CNMUSE_USERNAME": "tester",
            "CNMUSE_PASSWORD": "a-long-test-password",
        })
        self.env.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.env.stop()
        clear_login_rate_limits()
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def login(self):
        page = self.client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        response = self.client.post("/login", data={
            "username": "tester",
            "password": "a-long-test-password",
            "csrf_token": csrf,
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)

    def add_actor(self, name, subscribed=0):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url, is_subscribed) VALUES (?, ?, ?)",
                (name, f"https://madouqu.com/video/tag/{name}/", subscribed),
            )

    def add_video(self, code="tx0001", status="pending", primary="甲", others=("乙",)):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, magnet, download_status)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (code, "测试影片", f"https://madouqu.com/video/{code}/", primary,
                 "magnet:?xt=urn:btih:sample", status),
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code = ?", (code,)).fetchone()["id"]
            for name in (primary, *others):
                self.add_actor_if_missing(conn, name)
            db.sync_video_actor_links(conn, video_id, (primary, *others), primary_actor=primary)

    @staticmethod
    def add_actor_if_missing(conn, name):
        conn.execute(
            "INSERT OR IGNORE INTO actors (name, tag_url) VALUES (?, ?)",
            (name, f"https://madouqu.com/video/tag/{name}/"),
        )

    def test_legacy_actor_name_migrates_idempotently(self):
        self.add_actor("甲")
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, download_status)
                   VALUES ('legacy', '旧数据', 'https://madouqu.com/video/legacy/', '甲', 'pending')"""
            )
        db.init_db()
        db.init_db()
        with db.get_db() as conn:
            links = conn.execute(
                """SELECT a.name, va.is_primary
                   FROM video_actors va JOIN actors a ON a.id = va.actor_id
                   JOIN videos v ON v.id = va.video_id
                   WHERE v.code = 'legacy'"""
            ).fetchall()
        self.assertEqual([row["name"] for row in links], ["甲"])
        self.assertEqual(links[0]["is_primary"], 1)

    def test_scraper_persists_all_detail_actors(self):
        self.add_actor("甲")
        self.add_actor("乙")
        with db.get_db() as conn:
            actor_ids = [conn.execute('SELECT id FROM actors WHERE name=?', (name,)).fetchone()[0]
                         for name in ("甲", "乙")]
        archive = '<html><head><link rel="canonical" href="https://madouqu.com/video/tag/甲/"></head><body class="archive tag"><main id="main"><h2 class="entry-title"><a href="https://madouqu.com/video/tx1234/">测试影片</a></h2></main></body></html>'
        detail = {
            "code": "tx1234",
            "title": "测试影片",
            "detail_url": "https://madouqu.com/video/tx1234/",
            "actor_name": "甲",
            "actor_names": ["甲", "乙"],
            "parser_version": PARSER_VERSION,
            "identity": {"verified": True, "code": "tx1234",
                         "requested_url": "https://madouqu.com/video/tx1234/",
                         "final_url": "https://madouqu.com/video/tx1234/",
                         "canonical_url": "https://madouqu.com/video/tx1234/", "main_article_count": 1},
            "verified_actor_ids": actor_ids,
            "verified_studio_ids": [],
            "raw_actor_tags": [{"name": name, "url": f"https://madouqu.com/video/tag/{name}/"}
                               for name in ("甲", "乙")],
            "cover_url": "",
            "publish_time": "2026-09-18",
            "category": "国产",
            "magnet": "magnet:?xt=urn:btih:1234",
            "source": "madouqu",
            "byte_muse_data": None,
        }
        with patch.object(MadouScraper, "_get", side_effect=[archive, "<html></html>"]), \
             patch.object(MadouScraper, "fetch_video_detail", return_value=detail):
            result = MadouScraper().fetch_actor_videos("甲", max_pages=1, auto_push=False)
        self.assertEqual(result["new_count"], 1)
        with db.get_db() as conn:
            names = [row["name"] for row in conn.execute(
                """SELECT a.name FROM video_actors va JOIN actors a ON a.id = va.actor_id
                   JOIN videos v ON v.id = va.video_id WHERE v.code = 'tx1234'
                   ORDER BY va.is_primary DESC, a.name"""
            ).fetchall()]
        self.assertEqual(names, ["甲", "乙"])

    def test_filter_and_actor_counts_include_secondary_actor(self):
        self.add_video()
        self.login()
        response = self.client.get("/api/videos", params={"actor": "乙"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["videos"][0]["actor_names"], ["甲", "乙"])

        actors = self.client.get("/api/videos/actors")
        self.assertEqual(actors.status_code, 200)
        counts = {row["actor_name"]: row["count"] for row in actors.json()["actors"]}
        self.assertEqual(counts["甲"], 1)
        self.assertEqual(counts["乙"], 1)

    def test_deleting_actor_keeps_shared_video_and_repairs_primary(self):
        self.add_video(status="pending")
        self.login()
        response = self.client.delete("/api/actors/甲")
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            video = conn.execute("SELECT actor_name FROM videos WHERE code = 'tx0001'").fetchone()
            links = conn.execute(
                """SELECT a.name, va.is_primary FROM video_actors va JOIN actors a ON a.id = va.actor_id
                   JOIN videos v ON v.id = va.video_id WHERE v.code = 'tx0001'"""
            ).fetchall()
        self.assertIsNotNone(video)
        self.assertEqual(video["actor_name"], "乙")
        self.assertEqual([(row["name"], row["is_primary"]) for row in links], [("乙", 1)])

    def test_deleting_last_actor_removes_pending_video(self):
        self.add_video(others=())
        self.login()
        response = self.client.delete("/api/actors/甲")
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM videos WHERE code = 'tx0001'").fetchone())

    def test_removing_actor_from_library_does_not_remove_shared_video(self):
        self.add_video(status="pending")
        self.login()
        response = self.client.delete("/api/videos/by-actor/甲")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted_count"], 0)
        with db.get_db() as conn:
            video = conn.execute("SELECT actor_name FROM videos WHERE code = 'tx0001'").fetchone()
            names = [row["name"] for row in conn.execute(
                """SELECT a.name FROM video_actors va JOIN actors a ON a.id = va.actor_id
                   JOIN videos v ON v.id = va.video_id WHERE v.code = 'tx0001'"""
            ).fetchall()]
        self.assertEqual(video["actor_name"], "乙")
        self.assertEqual(names, ["乙"])

    def test_single_video_delete_cascades_actor_links(self):
        self.add_video()
        self.login()
        response = self.client.delete("/api/videos/tx0001")
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM video_actors").fetchone())


if __name__ == "__main__":
    unittest.main()
