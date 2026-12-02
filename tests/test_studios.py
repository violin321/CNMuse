import os
import tempfile
import unittest
from unittest.mock import patch

import requests

from app import database as db
from app.api import get_stats, list_studios, list_videos
from app.scraper import MadouScraper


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


class StudioTaxonomyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        db.set_setting("request_delay", "0")
        db.set_setting("byte_muse_enabled", "false")

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def test_complete_category_rest_sync_preserves_hierarchy(self):
        pages = {
            1: FakeResponse([
                {
                    "id": 112,
                    "count": 0,
                    "name": "国产传媒",
                    "link": "https://madouqu.com/gccm/",
                    "slug": "gccm",
                    "parent": 0,
                }
            ], total=2, pages=2),
            2: FakeResponse([
                {
                    "id": 720,
                    "count": 4391,
                    "name": "糖心VLOG",
                    "link": "https://madouqu.com/gccm/tx/",
                    "slug": "tx",
                    "parent": 112,
                }
            ], total=2, pages=2),
        }
        scraper = MadouScraper()

        def fake_get(_url, *, params, **_kwargs):
            return pages[params["page"]]

        with patch.object(scraper.session, "get", side_effect=fake_get):
            result = scraper.fetch_all_studios()

        self.assertTrue(result["success"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["pages"], 2)
        with db.get_db() as conn:
            studio = conn.execute(
                """SELECT name, slug, wordpress_category_id,
                          wordpress_parent_id, source_video_count, discovered_at
                   FROM studios WHERE name = '糖心VLOG'"""
            ).fetchone()
        self.assertEqual(studio["slug"], "tx")
        self.assertEqual(studio["wordpress_category_id"], 720)
        self.assertEqual(studio["wordpress_parent_id"], 112)
        self.assertEqual(studio["source_video_count"], 4391)
        self.assertIsNone(studio["discovered_at"])

    def test_legacy_category_is_migrated_and_filterable(self):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, publish_time, category, in_emby)
                   VALUES ('tx4885', '测试影片', 'https://madouqu.com/video/tx4885/',
                           '白虎喵', '2026-09-16', '糖心VLOG', 0)"""
            )
        db.init_db()

        studios = list_studios(q=None, include_empty=False, limit=200)["studios"]
        self.assertEqual(len(studios), 1)
        self.assertEqual(studios[0]["name"], "糖心VLOG")
        self.assertEqual(studios[0]["library_video_count"], 1)

        result = list_videos(
            actor=None,
            studio_id=studios[0]["id"],
            q=None,
            has_magnet=None,
            status=None,
            pipeline_status="all",
            media_type="all",
            emby_status="all",
            sort_by="publish_time_desc",
            date_range="all",
            page=1,
            limit=30,
        )
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["videos"][0]["primary_studio"]["name"], "糖心VLOG")

        stats = get_stats()
        self.assertEqual(stats["library_studios"], 1)
        self.assertEqual(stats["top_studio_name"], "糖心VLOG")
        self.assertEqual(stats["top_studio_video_count"], 1)

    def test_detail_page_extracts_leaf_studio(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO studios(name,slug) VALUES('糖心VLOG','tx')")
        html = """
        <html><head><meta property="og:image" content="https://img.test/cover.jpg">
          <link rel="canonical" href="https://madouqu.com/video/tx9999/"></head>
        <body class="single postid-9999"><article class="entry post-9999"><header class="entry-header">
          <h1 class="entry-title">测试作品</h1>
          <time datetime="2026-09-20"></time>
          <span class="meta-category">
            <a href="https://madouqu.com/gccm/tx/"><i class="dot"></i>糖心VLOG</a>
          </span>
          <a href="https://madouqu.com/video/tag/tester/">测试演员</a>
        </header><div class="entry-content"><a href="magnet:?xt=urn:btih:ABC"></a></div>
        </article></body></html>
        """
        scraper = MadouScraper()
        with patch.object(scraper, "_get", return_value=html):
            detail = scraper.fetch_video_detail(
                "https://madouqu.com/video/tx9999/", supplement_magnet=False
            )
        self.assertEqual(detail["category"], "糖心VLOG")
        self.assertEqual(detail["studio_names"], ["糖心VLOG"])


if __name__ == "__main__":
    unittest.main()
