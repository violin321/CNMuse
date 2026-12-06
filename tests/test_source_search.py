"""Tests for Stage 3 live source search (actors & videos) and single-item import/subscribe."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import database as db


class SourceSearchCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()
        db.update_settings({
            "base_url": "https://madouqu.com",
            "source_url_aliases": "madouqu.com,www.madouqu.com",
            "sync_on_subscribe": "true",
        })

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_code_slug_variants_and_video_search_merges_exact_first_with_batch_tag_lookup(self):
        from app.source_search import code_slug_variants, search_source_videos

        self.assertEqual(code_slug_variants("TX-4165"), ["tx-4165", "tx4165"])
        self.assertEqual(code_slug_variants("tx4165"), ["tx4165", "tx-4165"])
        self.assertEqual(code_slug_variants("丝袜"), [])

        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name, tag_url, wordpress_tag_id, is_subscribed) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 756, 1)"
            )
            conn.execute(
                "INSERT INTO videos (code, title, actor_name, detail_url, cover_url, in_emby, download_status, mdc_status) VALUES ('tx4165', '原味丝袜回收', 'NANA', 'https://madouqu.com/video/tx4165/', 'https://img.madouqu.com/c.webp', 1, 'success', 'success')"
            )
            conn.commit()

        seen_calls = []

        def fake_get(url, params=None, headers=None, proxies=None, timeout=None):
            seen_calls.append((url, dict(params or {})))
            resp = Mock(status_code=200)
            resp.raise_for_status = Mock()
            if url.endswith("/wp-json/wp/v2/posts") and "slug" in (params or {}):
                resp.json.return_value = [
                    {
                        "id": 77085,
                        "slug": "tx4165",
                        "title": {"rendered": "原味丝袜回收"},
                        "link": "https://madouqu.com/video/tx4165/",
                        "date": "2026-06-14T09:36:38",
                        "tags": [756],
                    }
                ]
            elif url.endswith("/wp-json/wp/v2/posts") and "search" in (params or {}):
                resp.json.return_value = [
                    {
                        "id": 77085,
                        "slug": "tx4165",
                        "title": {"rendered": "原味丝袜回收"},
                        "link": "https://madouqu.com/video/tx4165/",
                        "date": "2026-06-14T09:36:38",
                        "tags": [756],
                    },
                    {
                        "id": 88001,
                        "slug": "tx4165-2",
                        "title": {"rendered": "相关作品"},
                        "link": "https://madouqu.com/video/tx4165-2/",
                        "date": "2026-06-15T10:00:00",
                        "tags": [999],
                    },
                ]
            elif url.endswith("/wp-json/wp/v2/tags"):
                resp.json.return_value = [{"id": 999, "name": "新艺人乙", "link": "https://madouqu.com/video/tag/new-b/"}]
            else:
                resp.json.return_value = []
            return resp

        with patch("requests.Session.get", side_effect=fake_get):
            res = search_source_videos("TX-4165", limit=10)

        self.assertTrue(res["success"])
        self.assertEqual([item["code"] for item in res["items"]], ["tx4165", "tx4165-2"])
        self.assertTrue(res["items"][0]["exact_code_match"])
        self.assertTrue(res["items"][0]["in_local"])
        self.assertTrue(res["items"][0]["in_emby"])
        self.assertEqual(res["items"][0]["actors"], ["NANA"])
        self.assertFalse(res["items"][1]["in_local"])
        self.assertEqual(res["items"][1]["actors"], ["新艺人乙"])
        # Exactly 1 batch tag lookup for unknown tag 999
        tag_calls = [c for c in seen_calls if c[0].endswith("/wp-json/wp/v2/tags")]
        self.assertEqual(len(tag_calls), 1)

    def test_search_source_actors_cross_references_local_and_canonical_aliases(self):
        from app.source_search import search_source_actors

        with db.get_db() as conn:
            root_id = conn.execute(
                "INSERT INTO actors (name, tag_url, wordpress_tag_id, is_subscribed, subscription_start_date) VALUES ('NANA', 'https://madouqu.com/video/tag/nana/', 756, 1, '2026-01-01')"
            ).lastrowid
            conn.execute(
                "INSERT INTO actors (name, tag_url, wordpress_tag_id, canonical_actor_id, is_subscribed, subscription_start_date) VALUES ('娜娜别名', 'https://madouqu.com/video/tag/nana-alt/', 757, ?, 1, '2026-01-01')",
                (root_id,),
            )
            conn.commit()

        resp = Mock(status_code=200)
        resp.raise_for_status = Mock()
        resp.json.return_value = [
            {"id": 757, "name": "娜娜别名", "slug": "nana-alt", "count": 12, "link": "https://madouqu.com/video/tag/nana-alt/"},
            {"id": 900, "name": "未收录新人", "slug": "rookie", "count": 5, "link": "https://madouqu.com/video/tag/rookie/"},
        ]
        with patch("requests.Session.get", return_value=resp):
            res = search_source_actors("娜娜", limit=10)

        self.assertTrue(res["success"])
        self.assertEqual(len(res["items"]), 2)
        first, second = res["items"]
        self.assertTrue(first["exists_locally"])
        self.assertTrue(first["is_subscribed"])
        self.assertEqual(first["canonical_name"], "NANA")
        self.assertFalse(second["exists_locally"])
        self.assertFalse(second["is_subscribed"])

    def test_import_and_subscribe_actor_rejects_foreign_url_and_subscribes_valid_actor(self):
        from app.source_search import import_and_subscribe_actor

        with self.assertRaises(ValueError):
            import_and_subscribe_actor(
                name="恶意",
                tag_url="https://evil.example/video/tag/bad/",
                subscribe=True,
            )

        with patch("app.notifier.Notifier.send_subscription_changed") as notify_sub:
            res = import_and_subscribe_actor(
                name="新人丙",
                tag_url="https://madouqu.com/video/tag/rookie-c/",
                wordpress_tag_id=911,
                tag_slug="rookie-c",
                video_count=8,
                subscribe=True,
                start_date="today",
                backfill_history=False,
            )
        self.assertTrue(res["success"])
        self.assertEqual(res["is_subscribed"], 1)
        self.assertTrue(res["job_id"])
        notify_sub.assert_called_once()
        with db.get_db() as conn:
            row = dict(conn.execute("SELECT * FROM actors WHERE name='新人丙'").fetchone())
        self.assertEqual(row["is_subscribed"], 1)
        self.assertEqual(row["wordpress_tag_id"], 911)

    def test_import_source_video_saves_metadata_and_guards_auto_push(self):
        from app.source_parser import PARSER_VERSION
        from app.source_search import import_source_video

        with self.assertRaises(ValueError):
            import_source_video("https://evil.example/video/tx1/", auto_push=False)

        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        verified_detail = {
            "code": "tx7777",
            "title": "单部测试新片",
            "detail_url": "https://madouqu.com/video/tx7777/",
            "actor_name": "未关注艺人",
            "actor_names": ["未关注艺人"],
            "raw_actor_tags": [{"name": "未关注艺人", "url": "https://madouqu.com/video/tag/unsub/", "wordpress_tag_id": 888}],
            "verified_actor_ids": [],
            "studio_names": ["糖心VLOG"],
            "verified_studio_ids": [],
            "category": "糖心VLOG",
            "cover_url": "https://img.madouqu.com/tx7777.webp",
            "publish_time": "2026-12-06",
            "magnet": magnet,
            "source_links": [{"magnet": magnet, "identity": "a" * 40}],
            "source": "madouqu",
            "byte_muse_data": None,
            "media_type": "movie",
            "collection_count": None,
            "parser_version": PARSER_VERSION,
            "identity": {"verified": True, "code": "tx7777"},
            "warnings": [],
            "source_html_sha256": "b" * 64,
        }

        with patch("app.scraper.MadouScraper.fetch_video_detail", return_value=dict(verified_detail)), \
             patch("app.cd2_client.CD2Client.add_offline_task", return_value={"success": True, "task_id": "t1", "dest_folder": "/115/NANA/tx7777"}), \
             patch("app.notifier.Notifier.send_download_accepted") as notify_dl:
            res = import_source_video("https://madouqu.com/video/tx7777/", auto_push=True)

        self.assertTrue(res["success"])
        self.assertTrue(res["created"])
        self.assertTrue(res["pushed"])
        notify_dl.assert_called_once()
        with db.get_db() as conn:
            v = dict(conn.execute("SELECT * FROM videos WHERE code='tx7777'").fetchone())
            a = dict(conn.execute("SELECT * FROM actors WHERE name='未关注艺人'").fetchone())
        self.assertEqual(v["download_status"], "success")
        # Single-video import must NEVER subscribe the actor
        self.assertEqual(a["is_subscribed"], 0)

        # Collection film with auto_push=True must skip push cleanly and save metadata
        coll_detail = dict(verified_detail, code="tx8888", title="合集 3 部", detail_url="https://madouqu.com/video/tx8888/",
                           media_type="collection", collection_count=3, identity={"verified": True, "code": "tx8888"})
        with patch("app.scraper.MadouScraper.fetch_video_detail", return_value=coll_detail):
            coll_res = import_source_video("https://madouqu.com/video/tx8888/", auto_push=True)
        self.assertTrue(coll_res["success"])
        self.assertFalse(coll_res["pushed"])
        self.assertTrue(coll_res["push_skipped_reason"])

    def test_start_date_aliases_support_30d_and_30_days(self):
        from app.source_search import _normalize_start_date

        self.assertEqual(_normalize_start_date("30d"), _normalize_start_date("30_days"))
        self.assertEqual(_normalize_start_date("90d"), _normalize_start_date("90_days"))

    def test_extracts_remote_covers_and_actor_recent_works(self):
        from app.source_search import _extract_cover_from_wp_post, search_source_actors, search_source_videos

        post_html = (
            '<p><img src="https://img.madouqu.com/wp-content/uploads/2026/12/full-cover-300x169.webp" />'
            '<img data-src="https://img.madouqu.com/wp-content/uploads/2026/12/full-cover.webp" /></p>'
        )
        self.assertEqual(
            _extract_cover_from_wp_post({"content": {"rendered": post_html}}),
            "https://img.madouqu.com/wp-content/uploads/2026/12/full-cover.webp",
        )

        def fake_get(url, params=None, headers=None, proxies=None, timeout=None):
            p = params or {}
            resp = Mock(status_code=200)
            resp.raise_for_status = Mock()
            if url.endswith("/wp-json/wp/v2/tags") and "search" in p:
                resp.json.return_value = [
                    {"id": 901, "name": "新人甲", "slug": "rookie-a", "count": 4, "link": "https://madouqu.com/video/tag/rookie-a/"}
                ]
            elif url.endswith("/wp-json/wp/v2/posts") and p.get("tags") == "901":
                resp.json.return_value = [
                    {
                        "id": 1001,
                        "slug": "tx901",
                        "title": {"rendered": "代表作测试"},
                        "link": "https://madouqu.com/video/tx901/",
                        "date": "2026-12-05T10:00:00",
                        "content": {"rendered": post_html},
                    }
                ]
            elif url.endswith("/wp-json/wp/v2/posts") and "search" in p:
                resp.json.return_value = [
                    {
                        "id": 1002,
                        "slug": "tx902",
                        "title": {"rendered": "新片测试"},
                        "link": "https://madouqu.com/video/tx902/",
                        "date": "2026-12-06T10:00:00",
                        "tags": [],
                        "content": {"rendered": post_html},
                    }
                ]
            else:
                resp.json.return_value = []
            return resp

        with patch("requests.Session.get", side_effect=fake_get):
            a_res = search_source_actors("新人甲", limit=5)
            v_res = search_source_videos("新片测试", limit=5)

        self.assertEqual(a_res["items"][0]["cover_url"], "https://img.madouqu.com/wp-content/uploads/2026/12/full-cover.webp")
        self.assertEqual(len(a_res["items"][0]["recent_works"]), 1)
        self.assertEqual(a_res["items"][0]["recent_works"][0]["code"], "tx901")
        self.assertEqual(v_res["items"][0]["cover_url"], "https://img.madouqu.com/wp-content/uploads/2026/12/full-cover.webp")

    def test_actor_search_ignores_polluted_multi_actor_local_video_and_prefers_remote_solo_cover(self):
        from app.source_search import _extract_cover_from_wp_post, search_source_actors

        # Prefer primary domain img.madouqu.com over legacy mirror md.hm1225.cyou
        mirror_html = (
            '<img src="https://md.hm1225.cyou/wp-content/uploads/2026/02/a.webp" />'
            '<img src="https://img.madouqu.com/wp-content/uploads/2026/02/a.webp" />'
        )
        self.assertEqual(
            _extract_cover_from_wp_post({"content": {"rendered": mirror_html}}, prefer_host_suffix="madouqu.com"),
            "https://img.madouqu.com/wp-content/uploads/2026/02/a.webp",
        )

        # Seed a polluted local video belonging to 米菲兔 but linked to 5 actors including 小悠yo
        with db.get_db() as conn:
            vid_id = conn.execute(
                "INSERT INTO videos (code, title, actor_name, detail_url, cover_url, publish_time) VALUES ('tx2116', '别人的片', '米菲兔', 'https://madouqu.com/video/tx2116/', 'https://img.madouqu.com/wrong.webp', '2025-03-29')"
            ).lastrowid
            for idx, name in enumerate(["米菲兔", "演员B", "演员C", "演员D", "小悠yo"]):
                aid = conn.execute(
                    "INSERT INTO actors (name, tag_url, wordpress_tag_id) VALUES (?, ?, ?)",
                    (name, f"https://madouqu.com/video/tag/a{idx}/", 2271 if name == "小悠yo" else 3000 + idx),
                ).lastrowid
                conn.execute("INSERT INTO video_actors (video_id, actor_id) VALUES (?, ?)", (vid_id, aid))
            conn.commit()

        def fake_get(url, params=None, headers=None, proxies=None, timeout=None):
            p = params or {}
            resp = Mock(status_code=200)
            resp.raise_for_status = Mock()
            if url.endswith("/wp-json/wp/v2/tags") and "search" in p:
                resp.json.return_value = [
                    {"id": 2271, "name": "小悠yo", "slug": "xiaoyou-yo", "count": 13, "link": "https://madouqu.com/video/tag/a4/"}
                ]
            elif url.endswith("/wp-json/wp/v2/posts") and p.get("tags") == "2271":
                resp.json.return_value = [
                    {
                        "id": 6153,
                        "slug": "tx6153",
                        "title": {"rendered": "小悠本人新作"},
                        "link": "https://madouqu.com/video/tx6153/",
                        "date": "2026-11-18T10:00:00",
                        "tags": [2271],
                        "content": {"rendered": '<img src="https://img.madouqu.com/real-xiaoyou.webp" />'},
                    }
                ]
            else:
                resp.json.return_value = []
            return resp

        with patch("requests.Session.get", side_effect=fake_get):
            res = search_source_actors("小悠", limit=5)

        self.assertEqual(res["items"][0]["cover_url"], "https://img.madouqu.com/real-xiaoyou.webp")
        self.assertEqual(res["items"][0]["recent_works"][0]["code"], "tx6153")


class SourceSearchApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_search_routes_enforce_auth_ssrf_and_upstream_error_mapping(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.security import SESSION_COOKIE_NAME, create_control_session
        from app.source_search import SourceSearchUpstreamError

        with patch.dict(os.environ, {"CNMUSE_USERNAME": "qa", "CNMUSE_PASSWORD": "local-notification-test-only"}), \
             patch("app.api.start_scheduler"), TestClient(app) as client:
            headers = {"Origin": "http://testserver"}
            # Auth required
            self.assertEqual(client.get("/api/search/actors?q=NANA").status_code, 401)
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())

            # Actors search happy path
            with patch("app.source_search.search_source_actors", return_value={"success": True, "query": "NANA", "items": [], "total": 0}):
                r = client.get("/api/search/actors?q=NANA")
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["success"])

            # Upstream failure -> 502
            with patch("app.source_search.search_source_videos", side_effect=SourceSearchUpstreamError("原站超时")):
                r502 = client.get("/api/search/videos?q=tx4165")
                self.assertEqual(r502.status_code, 502)

            # Foreign URL -> 422
            bad_actor = client.post(
                "/api/search/actors/import-subscribe",
                json={"name": "Bad", "tag_url": "https://evil.example/video/tag/bad/"},
                headers=headers,
            )
            self.assertEqual(bad_actor.status_code, 422)

            bad_video = client.post(
                "/api/search/videos/import",
                json={"detail_url": "https://evil.example/video/tx1/", "auto_push": False},
                headers=headers,
            )
            self.assertEqual(bad_video.status_code, 422)


if __name__ == "__main__":
    unittest.main()
