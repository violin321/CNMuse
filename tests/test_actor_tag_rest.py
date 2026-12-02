import os
import tempfile
import unittest
from unittest.mock import patch

import requests

from app import database as db
from app.scraper import MadouScraper
from app.api import list_actors


class FakeResponse:
    def __init__(self, payload, *, total, pages, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {
            "X-WP-Total": str(total),
            "X-WP-TotalPages": str(pages),
        }

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class ActorTagRestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        db.set_setting("request_delay", "0")

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def test_complete_rest_pagination_imports_tag_missing_from_html_index(self):
        pages = {
            1: FakeResponse([
                {
                    "id": 1,
                    "count": 7,
                    "name": "已展示艺人",
                    "link": "https://madouqu.com/video/tag/shown/",
                    "slug": "shown",
                }
            ], total=2, pages=2),
            2: FakeResponse([
                {
                    "id": 2356,
                    "count": 2,
                    "name": "半瓶奶盖",
                    "link": "https://madouqu.com/video/tag/%e5%8d%8a%e7%93%b6%e5%a5%b6%e7%9b%96/",
                    "slug": "%e5%8d%8a%e7%93%b6%e5%a5%b6%e7%9b%96",
                }
            ], total=2, pages=2),
        }

        scraper = MadouScraper()

        def fake_get(_url, *, params, **_kwargs):
            return pages[params["page"]]

        featured_html = (
            '<div class="tagslist"><li><a class=name '
            'href=https://madouqu.com/video/tag/shown/>已展示艺人</a>'
            '<small>&times;7</small></li></div>'
        )
        with patch.object(scraper.session, "get", side_effect=fake_get), \
             patch.object(scraper, "_get", return_value=featured_html):
            result = scraper.fetch_all_actors()

        self.assertTrue(result["success"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["source"], "wordpress_rest")
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["total"], 2)
        with db.get_db() as conn:
            actor = conn.execute(
                """SELECT name, tag_url, video_count, wordpress_tag_id, tag_slug,
                          is_featured, discovered_at
                   FROM actors WHERE name = '半瓶奶盖'"""
            ).fetchone()
            featured = conn.execute(
                "SELECT is_featured FROM actors WHERE name = '已展示艺人'"
            ).fetchone()
        self.assertIsNotNone(actor)
        self.assertEqual(actor["video_count"], 2)
        self.assertEqual(actor["wordpress_tag_id"], 2356)
        self.assertTrue(actor["tag_slug"])
        self.assertEqual(actor["is_featured"], 0)
        self.assertIsNone(actor["discovered_at"])
        self.assertEqual(featured["is_featured"], 1)
        self.assertEqual(result["featured_total"], 1)
        self.assertIn("/video/tag/", actor["tag_url"])

    def test_rest_refresh_preserves_subscription_and_latest_video_fields(self):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO actors
                   (name, tag_url, video_count, latest_video_title,
                    latest_video_url, is_subscribed, created_at, updated_at)
                   VALUES ('半瓶奶盖', 'https://old.example/tag', 1, '旧片',
                           'https://old.example/video', 1, 'now', 'now')"""
            )
            conn.commit()

        scraper = MadouScraper()
        response = FakeResponse([
            {
                "id": 2356,
                "count": 2,
                "name": "半瓶奶盖",
                "link": "https://madouqu.com/video/tag/%e5%8d%8a%e7%93%b6%e5%a5%b6%e7%9b%96/",
                "slug": "%e5%8d%8a%e7%93%b6%e5%a5%b6%e7%9b%96",
            }
        ], total=1, pages=1)
        with patch.object(scraper.session, "get", return_value=response), \
             patch.object(scraper, "_get", return_value=(
                 '<li><a class=name href=https://madouqu.com/video/tag/half/>半瓶奶盖</a>'
                 '<small>&times;2</small></li>'
             )):
            result = scraper.fetch_all_actors()

        self.assertEqual(result["updated"], 1)
        with db.get_db() as conn:
            actor = conn.execute("SELECT * FROM actors WHERE name = '半瓶奶盖'").fetchone()
        self.assertEqual(actor["is_subscribed"], 1)
        self.assertEqual(actor["latest_video_title"], "旧片")
        self.assertEqual(actor["latest_video_url"], "https://old.example/video")
        self.assertEqual(actor["video_count"], 2)


    def test_first_rest_upgrade_of_legacy_curated_subset_is_a_baseline_import(self):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO actors
                   (name, tag_url, video_count, created_at, updated_at)
                   VALUES ('旧精选艺人', 'https://madouqu.com/video/tag/legacy/', 8,
                           '2026-01-01', '2026-01-01')"""
            )

        scraper = MadouScraper()
        response = FakeResponse([
            {
                "id": 1, "count": 8, "name": "旧精选艺人",
                "link": "https://madouqu.com/video/tag/legacy/", "slug": "legacy",
            },
            {
                "id": 9, "count": 1, "name": "首次全量补入",
                "link": "https://madouqu.com/video/tag/baseline/", "slug": "baseline",
            },
        ], total=2, pages=1)
        with patch.object(scraper.session, "get", return_value=response), \
             patch.object(scraper, "_get", return_value=(
                 '<li><a class=name href=https://madouqu.com/video/tag/legacy/>旧精选艺人</a>'
                 '<small>&times;8</small></li>'
             )):
            result = scraper.fetch_all_actors()

        self.assertEqual(result["new"], 1)
        with db.get_db() as conn:
            discovered = conn.execute(
                "SELECT name, discovered_at FROM actors ORDER BY name"
            ).fetchall()
        self.assertTrue(all(row["discovered_at"] is None for row in discovered))
        listed = list_actors(
            q=None, subscribed_only=False, segment="new",
            sort="count_desc", page=1, limit=50,
        )
        self.assertEqual(listed["total"], 0)

    def test_later_rest_tag_is_recorded_as_new_without_reclassifying_baseline(self):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO actors
                   (name, tag_url, video_count, wordpress_tag_id, created_at, updated_at)
                   VALUES ('基准艺人', 'https://madouqu.com/video/tag/base/', 8, 1, '2026-01-01', '2026-01-01')"""
            )

        scraper = MadouScraper()
        response = FakeResponse([
            {
                "id": 1, "count": 8, "name": "基准艺人",
                "link": "https://madouqu.com/video/tag/base/", "slug": "base",
            },
            {
                "id": 9, "count": 1, "name": "后续新增",
                "link": "https://madouqu.com/video/tag/new/", "slug": "new",
            },
        ], total=2, pages=1)
        with patch.object(scraper.session, "get", return_value=response), \
             patch.object(scraper, "_get", return_value=(
                 '<li><a class=name href=https://madouqu.com/video/tag/base/>基准艺人</a>'
                 '<small>&times;8</small></li>'
             )):
            result = scraper.fetch_all_actors()

        self.assertEqual(result["new"], 1)
        self.assertEqual(result["new_names"], ["后续新增"])
        with db.get_db() as conn:
            baseline = conn.execute(
                "SELECT discovered_at FROM actors WHERE name='基准艺人'"
            ).fetchone()
            new_actor = conn.execute(
                "SELECT discovered_at, is_featured FROM actors WHERE name='后续新增'"
            ).fetchone()
        self.assertIsNone(baseline["discovered_at"])
        self.assertTrue(new_actor["discovered_at"])
        self.assertEqual(new_actor["is_featured"], 0)

        listed = list_actors(
            q=None, subscribed_only=False, segment="new",
            sort="count_desc", page=1, limit=50,
        )
        self.assertEqual([item["name"] for item in listed["actors"]], ["后续新增"])
        self.assertEqual(listed["facets"]["new"], 1)

    def test_html_index_is_explicit_incomplete_fallback(self):
        scraper = MadouScraper()
        html = (
            '<div class="tagslist"><li><a class=name '
            'href=https://madouqu.com/video/tag/fallback/>回退演员</a>'
            '<small>&times;3</small></li></div>'
        )
        with patch.object(scraper.session, "get", side_effect=requests.ConnectionError("offline")), \
             patch.object(scraper, "_get", return_value=html):
            result = scraper.fetch_all_actors()

        self.assertTrue(result["success"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["source"], "html_fallback")
        self.assertEqual(result["total"], 1)


if __name__ == "__main__":
    unittest.main()
