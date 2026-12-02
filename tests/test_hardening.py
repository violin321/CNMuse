"""Offline hardening regressions; never touches the live DB or external services."""
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch
from pathlib import Path

from app.cover_cache import cache_path, read_cached_cover, write_cached_cover, prune_cover_cache

from fastapi.testclient import TestClient

from app import database as db
from app.api import app
from app.jobs import process_one_background_job, queue_actor_history_transfers
from app.scraper import MadouScraper
from app.source_metadata import save_detail_cache
from app.source_parser import PARSER_VERSION
from app.nfo import build_movie_nfo
from app.security import clear_login_rate_limits


class HardeningTests(unittest.TestCase):
    def setUp(self):
        # API settings writes must never start real timers in an offline fixture.
        scheduler_patch = patch("app.api.start_scheduler")
        scheduler_patch.start()
        self.addCleanup(scheduler_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        clear_login_rate_limits()
        self.env = patch.dict(os.environ, {
            "CNMUSE_USERNAME": "tester", "CNMUSE_PASSWORD": "a-long-test-password",
            "CNMUSE_WEBHOOK_TOKEN": "private-webhook-value",
        })
        self.env.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.env.stop()
        clear_login_rate_limits()
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def login(self, password="a-long-test-password"):
        page = self.client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        return self.client.post("/login", data={
            "username": "tester", "password": password, "csrf_token": csrf,
        }, follow_redirects=False)

    def test_basic_denied_cookie_allowed_and_webhook_bearer_independent(self):
        self.assertEqual(self.client.get("/api/stats", auth=("tester", "a-long-test-password")).status_code, 401)
        self.assertEqual(self.login().status_code, 303)
        self.assertEqual(self.client.get("/api/stats").status_code, 200)
        self.assertEqual(self.client.post("/api/webhook/mdcng", headers={
            "Authorization": "Bearer private-webhook-value",
        }, json={"code": "tx0000", "status": "success"}).status_code, 404)

    def test_rate_limit_and_security_headers(self):
        for _ in range(5):
            response = self.login("wrong-password")
        self.assertIn("error=rate", response.headers["location"])
        self.assertEqual(self.login().headers["location"].startswith("/login?error=rate"), True)
        response = self.client.get("/login")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'self' 'unsafe-eval' https://static.cloudflareinsights.com 'nonce-", csp)
        self.assertNotIn("'unsafe-inline'", csp.split("script-src ", 1)[1].split(";", 1)[0])
        self.assertIn("connect-src 'self';", csp)
        other_csp = self.client.get("/login").headers["Content-Security-Policy"]
        self.assertNotEqual(csp, other_csp)  # never reuse an HTML nonce
        health = self.client.get("/healthz")
        self.assertEqual(health.json()["status"], "ok")
        self.assertNotIn("static.cloudflareinsights.com", health.headers["Content-Security-Policy"])

    def test_settings_invalid_input_never_persists_and_valid_values_update(self):
        self.login()
        invalid = self.client.post("/api/settings", json={"settings": {
            "actor_update_interval_hours": "not-a-number", "request_delay": "2.0",
        }})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(db.get_setting("request_delay"), "1.0")
        self.assertEqual(db.get_setting("actor_update_interval_hours"), "24")
        self.assertEqual(self.client.post("/api/settings", json={"settings": {
            "actor_update_interval_hours": 0,
        }}).status_code, 422)
        self.assertEqual(self.client.post("/api/settings", json={"settings": {
            "request_delay": "2.0", "scheduler_enabled": "false",
        }}).status_code, 200)
        self.assertEqual(db.get_setting("request_delay"), "2")
        self.assertEqual(db.get_setting("scheduler_enabled"), "false")

    def test_optional_public_service_urls_and_emby_interval_are_validated(self):
        self.login()
        response = self.client.post("/api/settings", json={"settings": {
            "cd2_public_url": "https://cd2.example.test/",
            "emby_public_url": "",
            "mdcng_public_url": "https://mdc.example.test/",
            "emby_sync_interval_minutes": 30,
        }})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(db.get_setting("cd2_public_url"), "https://cd2.example.test")
        self.assertEqual(db.get_setting("emby_public_url"), "")
        self.assertEqual(db.get_setting("mdcng_public_url"), "https://mdc.example.test")
        self.assertEqual(db.get_setting("emby_sync_interval_minutes"), "30")
        self.assertEqual(self.client.post("/api/settings", json={"settings": {
            "emby_sync_interval_minutes": 4,
        }}).status_code, 422)
        self.assertEqual(self.client.post("/api/settings", json={"settings": {
            "cd2_public_url": "https://user:secret@example.test",
        }}).status_code, 422)

    def test_cover_cache_atomic_refresh_and_failure_preserves_old_image(self):
        url = "https://madouqu.com/wp-content/uploads/2026/09/cover.png"
        old = b"\xff\xd8old\xff\xd9"
        new = b"\xff\xd8new\xff\xd9"
        self.login()
        with patch("app.api.COVERS_DIR", self.temp.name), patch("app.api.fetch_cover_as_jpeg", return_value=old) as fetch:
            first = self.client.get("/api/image-proxy", params={"url": url})
            self.assertEqual(first.content, old)
            self.assertIn("max-age=86400", first.headers["cache-control"])
            self.assertEqual(self.client.get("/api/image-proxy", params={"url": url}).content, old)
            fetch.assert_called_once_with(url)
            with patch("app.api.fetch_cover_as_jpeg", side_effect=OSError("origin unavailable")):
                response = self.client.post("/api/image-proxy/refresh", json={"url": url})
                self.assertEqual(response.status_code, 502)
                self.assertEqual(cache_path(self.temp.name, url).read_bytes(), old)
            with patch("app.api.fetch_cover_as_jpeg", return_value=new):
                response = self.client.post("/api/image-proxy/refresh", json={"url": url})
                self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.get("/api/image-proxy", params={"url": url}).content, new)
            self.assertFalse(list(Path(self.temp.name).glob(".cover-*.tmp")))

    def test_cache_eviction_and_corrupt_entry_recovery(self):
        a, b = Path(self.temp.name) / "a.jpg", Path(self.temp.name) / "b.jpg"
        write_cached_cover(a, b"\xff\xd8older\xff\xd9")
        write_cached_cover(b, b"\xff\xd8newer\xff\xd9")
        os.utime(a, (1, 1))
        os.utime(b, (2, 2))
        self.assertEqual(prune_cover_cache(self.temp.name, force=True, max_bytes=12), 1)
        self.assertFalse(a.exists())
        self.assertEqual(read_cached_cover(b), b"\xff\xd8newer\xff\xd9")
        b.write_bytes(b"partial")
        self.assertIsNone(read_cached_cover(b))
        write_cached_cover(b, b"\xff\xd8fixed\xff\xd9")
        self.assertEqual(read_cached_cover(b), b"\xff\xd8fixed\xff\xd9")

    def test_actor_cover_uses_publication_date_not_insert_order(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name, tag_url) VALUES ('测试艺人', 'https://madouqu.com/video/tag/test/')")
            conn.execute("INSERT INTO videos (code,title,detail_url,actor_name,cover_url,publish_time) VALUES (?,?,?,?,?,?)",
                         ('newer', '新', 'https://madouqu.com/video/newer/', '测试艺人', 'https://madouqu.com/new.jpg', '2026-09-01'))
            conn.execute("INSERT INTO videos (code,title,detail_url,actor_name,cover_url,publish_time) VALUES (?,?,?,?,?,?)",
                         ('older', '旧', 'https://madouqu.com/video/older/', '测试艺人', 'https://madouqu.com/old.jpg', '2023-09-01'))
        self.login()
        response = self.client.get('/api/actors', params={'q': '测试艺人'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['actors'][0]['cover_url'], 'https://madouqu.com/new.jpg')

    def test_page_setting_applies_to_all_ui_sync_actions(self):
        self.login()
        self.assertEqual(self.client.post('/api/settings', json={'settings': {'max_pages_per_actor': 0}}).status_code, 422)
        self.assertEqual(self.client.post('/api/settings', json={'settings': {'max_pages_per_actor': 51}}).status_code, 422)
        self.assertEqual(self.client.post('/api/settings', json={'settings': {'max_pages_per_actor': 2.5}}).status_code, 422)
        db.set_setting('max_pages_per_actor', '7')
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name, tag_url) VALUES ('测试艺人', 'https://madouqu.com/video/tag/test/')")
        single = self.client.post('/api/actors/测试艺人/sync').json()
        with db.get_db() as conn:
            payload = conn.execute("SELECT payload FROM background_jobs WHERE id=?", (single['job_id'],)).fetchone()[0]
        self.assertIn('"max_pages": 7', payload)
        subscribed = self.client.post('/api/actors/sync-subscribed').json()
        with db.get_db() as conn:
            payload = conn.execute("SELECT payload FROM background_jobs WHERE id=?", (subscribed['job_id'],)).fetchone()[0]
        self.assertIn('"max_pages": 7', payload)
        self.assertEqual(self.client.post('/api/actors/测试艺人/sync?max_pages=51').status_code, 422)

    def test_mdc_part_suffix_setting_requires_supported_placeholder(self):
        self.login()
        valid = self.client.post(
            '/api/settings', json={'settings': {'mdcng_part_suffix_template': '-cd{part}'}},
        )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(db.get_setting('mdcng_part_suffix_template'), '-cd{part}')
        self.assertEqual(
            self.client.post('/api/settings', json={'settings': {'mdcng_part_suffix_template': '-cd'}}).status_code,
            422,
        )
        self.assertEqual(
            self.client.post('/api/settings', json={'settings': {'mdcng_part_suffix_template': '../{part}'}}).status_code,
            422,
        )

    @staticmethod
    def history_page(actor_tag, number, total, *, final=False):
        pager = '' if final else f'<ul class="page-numbers"><a href="{actor_tag}page/{total}/">{total}</a></ul>'
        page_url = actor_tag if number == 1 else f'{actor_tag}page/{number}/'
        card = f'<h2 class="entry-title"><a href="https://madouqu.com/video/tx{number:04d}/">作品{number}</a></h2>'
        return f'<html><head><link rel="canonical" href="{page_url}"></head><body class="archive tag"><main id="main">{card}{pager}</main></body></html>'

    @staticmethod
    def history_detail(url, actor_hint="", supplement_magnet=True):
        code = url.rstrip('/').rsplit('/', 1)[-1]
        with db.get_db() as conn:
            actor = conn.execute('SELECT id,tag_url,wordpress_tag_id FROM actors WHERE name=?', (actor_hint,)).fetchone()
        return {
            'code': code, 'title': f'测试作品 {code}', 'detail_url': url, 'actor_name': actor_hint,
            'actor_names': [actor_hint] if actor else [],
            'parser_version': PARSER_VERSION,
            'identity': {'verified': True, 'code': code, 'requested_url': url,
                         'final_url': url, 'canonical_url': url, 'main_article_count': 1},
            'verified_actor_ids': [actor['id']] if actor else [],
            'verified_studio_ids': [],
            'studio_names': [], 'category_slugs': [],
            'raw_actor_tags': [{'name': actor_hint, 'url': actor['tag_url'],
                                'wordpress_tag_id': actor['wordpress_tag_id']}] if actor else [],
            'cover_url': '', 'publish_time': '2024-01-01', 'category': '',
            'magnet': 'magnet:?xt=urn:btih:' + code, 'source': 'madouqu', 'byte_muse_data': None,
        }

    @staticmethod
    def cache_history_evidence(conn, video_id, actor_id):
        """Explicitly model a fresh source confirmation for queue-policy tests."""
        video = dict(conn.execute('SELECT * FROM videos WHERE id=?', (video_id,)).fetchone())
        actor = conn.execute('SELECT name,tag_url,wordpress_tag_id FROM actors WHERE id=?', (actor_id,)).fetchone()
        video.update(parser_version=PARSER_VERSION,
                     identity={'verified': True, 'code': video['code'],
                               'requested_url': video['detail_url'], 'final_url': video['detail_url'],
                               'canonical_url': video['detail_url'], 'main_article_count': 1},
                     verified_actor_ids=[actor_id], verified_studio_ids=[],
                     raw_actor_tags=[{'name': actor['name'], 'url': actor['tag_url'],
                                      'wordpress_tag_id': actor['wordpress_tag_id']}])
        save_detail_cache(conn, video_id, video)

    def test_subscribe_backfills_every_page_without_cd2_and_reports_completion(self):
        self.login()
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute('INSERT INTO actors (name,tag_url,video_count) VALUES (?,?,?)', ('测试艺人', tag, 3))
        response = self.client.post('/api/actors/测试艺人/subscribe', json={
            'subscribed': True, 'start_date': 'all', 'backfill_history': True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()['backfill_job_id'])
        with db.get_db() as conn:
            jobs = conn.execute('SELECT job_type FROM background_jobs ORDER BY id').fetchall()
        self.assertEqual([j[0] for j in jobs], ['backfill_actor', 'sync_actor'])
        pages = [self.history_page(tag, i, 3, final=i == 3) for i in range(1, 4)]
        pages[1] = pages[1].replace('作品2', '预告作品2')  # history import never silently omits blacklisted metadata
        with patch.object(MadouScraper, '_get', side_effect=pages) as get_page, \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail) as detail, \
             patch('app.scraper.CD2Client', side_effect=AssertionError('历史补录不能连接 CD2')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertEqual(job['result']['pages_scanned'], 3)
        self.assertEqual(job['result']['last_page'], 3)
        self.assertEqual(job['result']['listed_count'], 3)
        self.assertTrue(job['result']['history_complete'])
        self.assertEqual(job['result']['transfer_queued'], 3)
        self.assertEqual(get_page.call_count, 3)
        self.assertTrue(all(call.kwargs['supplement_magnet'] is False for call in detail.call_args_list))
        actor = self.client.get('/api/actors', params={'q': '测试艺人'}).json()['actors'][0]
        self.assertEqual(actor['history_status'], 'success')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 3)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='push_video'").fetchone()[0], 3)

    def test_full_history_reconcile_existing_records_and_recheck_before_submission(self):
        """Old completed imports can be queued without rescanning or duplicating CD2."""
        self.login()
        db.set_setting('sync_on_subscribe', 'false')
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url,is_subscribed,subscription_start_date,history_complete) VALUES (?,?,1,'all',1)",
                         ('测试艺人', 'https://madouqu.com/video/tag/test/',))
            actor_id = conn.execute("SELECT id FROM actors WHERE name='测试艺人'").fetchone()[0]
            for code, media, magnet, emby in (
                ('tx1001', 'movie', 'magnet:?xt=urn:btih:1001', 0),
                ('tx1002', 'collection', 'magnet:?xt=urn:btih:1002', 0),
                ('tx1003', 'movie', '', 0),
                ('tx1004', 'movie', 'magnet:?xt=urn:btih:1004', 1),
                ('tx1005', 'movie', 'magnet:?xt=urn:btih:1005', 0),
            ):
                conn.execute("INSERT INTO videos (code,title,detail_url,actor_name,publish_time,magnet,media_type,in_emby) VALUES (?,?,?,?,?,?,?,?)",
                             (code, code, 'https://madouqu.com/video/'+code+'/', '测试艺人', '2024-01-01', magnet, media, emby))
                video_id = conn.execute('SELECT id FROM videos WHERE code=?', (code,)).fetchone()[0]
                conn.execute('INSERT INTO video_actors (video_id,actor_id) VALUES (?,?)', (video_id, actor_id))
                self.cache_history_evidence(conn, video_id, actor_id)
            conn.execute("INSERT INTO download_tasks (video_code,magnet,status) VALUES ('tx1005','magnet:?xt=urn:btih:1005','failed')")
        result = queue_actor_history_transfers('测试艺人')
        self.assertEqual(result['transfer_queued'], 1)
        self.assertEqual(queue_actor_history_transfers('测试艺人')['transfer_skipped'], 1)
        with db.get_db() as conn:
            jobs = conn.execute("SELECT payload FROM background_jobs WHERE job_type='push_video'").fetchall()
        self.assertEqual(len(jobs), 1)
        # A cancellation between queue creation and execution cannot reach CD2.
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET is_subscribed=0 WHERE name='测试艺人'")
        with patch('app.api.push_video_download', side_effect=AssertionError('取消关注后不得提交')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertTrue(job['result']['skipped'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_tasks WHERE video_code='tx1001'").fetchone()[0], 0)

    def test_completed_history_resubscribe_queues_old_missing_transfers_without_rescan(self):
        self.login()
        db.set_setting('sync_on_subscribe', 'false')
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url,is_subscribed,subscription_start_date,history_complete) VALUES (?,?,1,'all',1)",
                         ('旧订阅', 'https://madouqu.com/video/tag/old/'))
            aid = conn.execute("SELECT id FROM actors WHERE name='旧订阅'").fetchone()[0]
            conn.execute("INSERT INTO videos (code,title,detail_url,actor_name,magnet,publish_time) VALUES (?,?,?,?,?,?)",
                         ('txold', '旧片', 'https://madouqu.com/video/txold/', '旧订阅', 'magnet:?xt=urn:btih:old', '2024-01-01'))
            vid = conn.execute("SELECT id FROM videos WHERE code='txold'").fetchone()[0]
            conn.execute('INSERT INTO video_actors (video_id,actor_id) VALUES (?,?)', (vid, aid))
            self.cache_history_evidence(conn, vid, aid)
        resp = self.client.post('/api/actors/旧订阅/subscribe', json={
            'subscribed': True, 'start_date': 'all', 'backfill_history': True,
        })
        self.assertEqual(resp.status_code, 200)
        with patch.object(MadouScraper, '_get', side_effect=AssertionError('已完整补录不得重复扫描')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertEqual(job['result']['transfer_queued'], 1)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='push_video'").fetchone()[0], 1)

    def test_history_queue_requires_fresh_source_attribution_beyond_legacy_relation(self):
        with db.get_db() as conn:
            aid = conn.execute("""INSERT INTO actors(name,tag_url,is_subscribed,subscription_start_date,history_complete)
                VALUES('旧关联','https://madouqu.com/video/tag/legacy/',1,'all',1)""").lastrowid
            vid = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,publish_time)
                VALUES('legacy','旧关联影片','https://madouqu.com/video/legacy/',
                       'magnet:?xt=urn:btih:legacy','2024-01-01')""").lastrowid
            conn.execute('INSERT INTO video_actors(video_id,actor_id) VALUES(?,?)', (vid, aid))
        result = queue_actor_history_transfers('旧关联')
        self.assertEqual(result['transfer_queued'], 0)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='push_video'").fetchone()[0], 0)

    def test_history_queue_respects_subscription_date_and_transfer_switch(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url,is_subscribed,subscription_start_date,history_complete) VALUES (?,?,1,'2026-09-01',1)",
                         ('范围艺人', 'https://madouqu.com/video/tag/range/',))
            aid = conn.execute("SELECT id FROM actors WHERE name='范围艺人'").fetchone()[0]
            for code, published in [('txold', '2024-01-01'), ('txnew', '2026-09-02'), ('txunknown', '')]:
                conn.execute("INSERT INTO videos (code,title,detail_url,actor_name,magnet,publish_time) VALUES (?,?,?,?,?,?)",
                             (code, code, 'https://madouqu.com/video/'+code+'/', '范围艺人', 'magnet:?xt=urn:btih:'+code, published))
                vid = conn.execute('SELECT id FROM videos WHERE code=?', (code,)).fetchone()[0]
                conn.execute('INSERT INTO video_actors (video_id,actor_id) VALUES (?,?)', (vid, aid))
                self.cache_history_evidence(conn, vid, aid)
        db.set_setting('auto_push_download', 'false')
        self.assertEqual(queue_actor_history_transfers('范围艺人')['transfer_queued'], 0)
        db.set_setting('auto_push_download', 'true')
        self.assertEqual(queue_actor_history_transfers('范围艺人')['transfer_queued'], 1)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT payload FROM background_jobs WHERE job_type='push_video'").fetchone()[0].count('txnew'), 1)

    def test_history_backfill_page_failure_never_claims_complete_and_is_retryable(self):
        self.login()
        db.set_setting('sync_on_subscribe', 'false')
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute('INSERT INTO actors (name,tag_url,video_count) VALUES (?,?,?)', ('测试艺人', tag, 2))
        response = self.client.post('/api/actors/测试艺人/subscribe', json={
            'subscribed': True, 'start_date': 'today', 'backfill_history': True,
        })
        job_id = response.json()['backfill_job_id']
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), None]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('历史补录不能连接 CD2')):
            job = process_one_background_job()
        self.assertFalse(job['success'])
        actor = self.client.get('/api/actors', params={'q': '测试艺人'}).json()['actors'][0]
        self.assertEqual(actor['history_status'], 'failed')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)
        # Retry the isolated metadata job; partial imports are idempotently updated.
        retry = self.client.post(f'/api/jobs/{job_id}/retry')
        self.assertEqual(retry.status_code, 200)
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), self.history_page(tag, 2, 2, final=True)]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('历史补录不能连接 CD2')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertTrue(job['result']['history_complete'])
        actor = self.client.get('/api/actors', params={'q': '测试艺人'}).json()['actors'][0]
        self.assertEqual(actor['history_status'], 'success')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 2)

    def test_automatic_sync_respects_current_transfer_policy(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name,tag_url,subscription_start_date,is_subscribed) VALUES (?,?,?,1)",
                ('测试艺人', tag, 'all'),
            )
        db.set_setting('auto_push_download', 'false')
        with patch.object(MadouScraper, '_get', return_value=self.history_page(tag, 1, 1, final=True)), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client.add_offline_task', side_effect=AssertionError('自动转存开关关闭时不得推送')):
            result = MadouScraper().fetch_actor_videos('测试艺人', max_pages=5, auto_push=None)
        self.assertTrue(result['success'])
        self.assertEqual(result['pushed_count'], 0)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)

    def test_daily_sync_partial_failure_is_visible_and_not_marked_as_synced(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name,tag_url,video_count,is_subscribed) VALUES (?,?,?,1)",
                ('测试艺人', tag, 2),
            )
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), None]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail):
            result = MadouScraper().fetch_actor_videos('测试艺人', max_pages=5, auto_push=False)
        self.assertFalse(result['success'])
        self.assertTrue(result['partial'])
        self.assertEqual(result['failed_page_count'], 1)
        self.assertEqual(result['failed_detail_count'], 0)
        self.assertEqual(result['new_count'], 1)
        with db.get_db() as conn:
            actor = conn.execute("SELECT last_synced_at FROM actors WHERE name = '测试艺人'").fetchone()
            self.assertIsNone(actor['last_synced_at'])

    def test_subscribed_sync_propagates_partial_actor_failure(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name,tag_url,video_count,is_subscribed) VALUES (?,?,?,1)",
                ('测试艺人', tag, 2),
            )
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), None]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail):
            result = MadouScraper().sync_all_subscribed_actors(max_pages=5)
        self.assertFalse(result['success'])
        self.assertTrue(result['partial'])
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['failed_page_count'], 1)

    def test_partial_sync_job_keeps_bounded_result_for_manual_retry(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO actors (name,tag_url,video_count,is_subscribed) VALUES (?,?,?,1)",
                ('测试艺人', tag, 2),
            )
        job = db.enqueue_background_job('sync_actor', {'name': '测试艺人', 'max_pages': 5}, 'sync_actor:测试艺人')
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), None]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail):
            result = process_one_background_job()
        self.assertFalse(result['success'])
        self.assertTrue(result['partial'])
        self.assertEqual(result['result']['failed_page_count'], 1)
        with db.get_db() as conn:
            row = conn.execute("SELECT status, result, error_message FROM background_jobs WHERE id = ?", (job['id'],)).fetchone()
        self.assertEqual(row['status'], 'failed')
        self.assertIn('部分作品', row['error_message'])
        self.assertIn('failed_page_count', row['result'])

    def test_undated_historical_work_is_never_auto_transferred_after_follow(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url,subscription_start_date,is_subscribed) VALUES (?,?,?,1)",
                         ('测试艺人', tag, '2026-09-18'))
        info = self.history_detail('https://madouqu.com/video/tx0001/', '测试艺人')
        info['publish_time'] = ''
        with patch.object(MadouScraper, '_get', return_value=self.history_page(tag, 1, 1, final=True)), \
             patch.object(MadouScraper, 'fetch_video_detail', return_value=info), \
             patch('app.scraper.CD2Client.add_offline_task', side_effect=AssertionError('未知发布日期不可自动转存')):
            result = MadouScraper().fetch_actor_videos('测试艺人', max_pages=5, auto_push=True)
        self.assertEqual(result['total_found'], 1)
        self.assertEqual(result['pushed_count'], 0)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)

    def test_history_backfill_count_discrepancy_is_not_reported_complete(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute('INSERT INTO actors (name,tag_url,video_count) VALUES (?,?,?)', ('测试艺人', tag, 5))
        with patch.object(MadouScraper, '_get', return_value=self.history_page(tag, 1, 1, final=True)), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('历史补录不能连接 CD2')):
            with self.assertRaisesRegex(RuntimeError, '未确认完整'):
                MadouScraper().fetch_actor_videos('测试艺人', backfill_history=True)

    def test_periodic_reconcile_finds_beyond_daily_cap_and_respects_subscription_date(self):
        self.assertEqual(self.client.post('/api/actors/reconcile-subscribed').status_code, 401)
        self.login()
        tag = 'https://madouqu.com/video/tag/test/'
        db.set_setting('max_pages_per_actor', '1')
        with db.get_db() as conn:
            conn.execute("""INSERT INTO actors
                (name,tag_url,is_subscribed,subscription_start_date,history_complete,history_last_page)
                VALUES (?, ?, 1, '2026-09-01', 1, 2)""", ('测试艺人', tag))
        response = self.client.post('/api/actors/reconcile-subscribed')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post('/api/actors/reconcile-subscribed').json()['job_id'], response.json()['job_id'])
        dispatch = process_one_background_job()
        self.assertEqual(dispatch['result']['queued_actors'], 1)
        pages = [self.history_page(tag, i, 3, final=i == 3) for i in range(1, 4)]

        def detail(url, actor_hint='', supplement_magnet=True):
            result = self.history_detail(url, actor_hint, supplement_magnet)
            result['publish_time'] = '2026-08-30' if result['code'] == 'tx0002' else '2026-09-02'
            return result

        with patch.object(MadouScraper, '_get', side_effect=pages) as get_page, \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('全量对账不能直接连接 CD2')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertEqual(job['result']['pages_scanned'], 3)
        self.assertEqual(job['result']['transfer_queued'], 2)
        self.assertTrue(job['result']['reconciled'])
        self.assertEqual(get_page.call_count, 3)
        with db.get_db() as conn:
            actor = conn.execute('SELECT last_reconciled_at,history_complete FROM actors WHERE name=?', ('测试艺人',)).fetchone()
            codes = [r['payload'] for r in conn.execute("SELECT payload FROM background_jobs WHERE job_type='push_video' ORDER BY id").fetchall()]
        self.assertTrue(actor['last_reconciled_at'])
        self.assertEqual(actor['history_complete'], 1)
        self.assertIn('tx0003', ''.join(codes))
        self.assertNotIn('tx0002', ''.join(codes))
        exposed = self.client.get('/api/actors', params={'q': '测试艺人'}).json()['actors'][0]
        self.assertEqual(exposed['reconcile_status'], 'success')
        self.assertEqual(exposed['last_reconciled_at'], actor['last_reconciled_at'])

    def test_subscribe_defaults_to_full_history_and_reconcile_interval_validates(self):
        self.login()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url) VALUES ('测试艺人','https://madouqu.com/video/tag/test/')")
        response = self.client.post('/api/actors/测试艺人/subscribe', json={
            'subscribed': True, 'start_date': '2026-09-01',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()['backfill_job_id'])
        self.assertEqual(self.client.post('/api/settings', json={
            'settings': {'subscription_reconcile_interval_hours': 0},
        }).status_code, 422)
        self.assertEqual(self.client.post('/api/settings', json={
            'settings': {'subscription_reconcile_interval_hours': 24},
        }).status_code, 200)

    def test_failed_reconcile_keeps_old_completion_and_does_not_queue_transfers(self):
        self.login()
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute("""INSERT INTO actors
                (name,tag_url,is_subscribed,subscription_start_date,history_complete,last_reconciled_at)
                VALUES (?, ?, 1, 'all', 1, '2026-09-01T12:00:00')""", ('测试艺人', tag))
        self.client.post('/api/actors/reconcile-subscribed')
        process_one_background_job()  # dispatcher
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), None]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('对账不能直接连接 CD2')):
            failed = process_one_background_job()
        self.assertFalse(failed['success'])
        with db.get_db() as conn:
            actor = conn.execute('SELECT history_complete,last_reconciled_at FROM actors WHERE name=?', ('测试艺人',)).fetchone()
            self.assertEqual(actor['history_complete'], 1)
            self.assertEqual(actor['last_reconciled_at'], '2026-09-01T12:00:00')
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='push_video'").fetchone()[0], 0)
        # A subsequent schedule can retry the failed read-only scan safely.
        self.client.post('/api/actors/reconcile-subscribed')
        process_one_background_job()
        with patch.object(MadouScraper, '_get', side_effect=[self.history_page(tag, 1, 2), self.history_page(tag, 2, 2, final=True)]), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=self.history_detail), \
             patch('app.scraper.CD2Client', side_effect=AssertionError('对账不能直接连接 CD2')):
            retried = process_one_background_job()
        self.assertTrue(retried['success'])
        self.assertEqual(retried['result']['transfer_queued'], 2)

    def test_unsubscribed_actor_is_skipped_by_queued_full_reconcile(self):
        self.login()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url,is_subscribed) VALUES ('测试艺人','https://madouqu.com/video/tag/test/',1)")
        self.client.post('/api/actors/reconcile-subscribed')
        process_one_background_job()  # actor job is now queued
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET is_subscribed=0 WHERE name='测试艺人'")
        with patch.object(MadouScraper, '_get', side_effect=AssertionError('取消关注后不能抓取')):
            job = process_one_background_job()
        self.assertTrue(job['success'])
        self.assertTrue(job['result']['skipped'])

    def test_daily_sync_rechecks_subscription_date_before_external_transfer(self):
        tag = 'https://madouqu.com/video/tag/test/'
        with db.get_db() as conn:
            conn.execute("""INSERT INTO actors (name,tag_url,is_subscribed,subscription_start_date)
                VALUES (?, ?, 1, 'all')""", ('测试艺人', tag))

        def detail(url, actor_hint='', supplement_magnet=True):
            # The user narrows the range while a long-running scan is active.
            with db.get_db() as conn:
                conn.execute("UPDATE actors SET subscription_start_date='2026-09-10' WHERE name='测试艺人'")
            result = self.history_detail(url, actor_hint, supplement_magnet)
            result['publish_time'] = '2026-09-01'
            return result

        with patch.object(MadouScraper, '_get', return_value=self.history_page(tag, 1, 1, final=True)), \
             patch.object(MadouScraper, 'fetch_video_detail', side_effect=detail), \
             patch('app.scraper.CD2Client.add_offline_task', side_effect=AssertionError('范围外不可转存')):
            result = MadouScraper().fetch_actor_videos('测试艺人', max_pages=1)
        self.assertEqual(result['pushed_count'], 0)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)

    def test_nfo_special_characters_and_exact_delete(self):
        xml = build_movie_nfo(title="A&B <C>", code="tx9999", actor="猫 & 狗")
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext("title"), "A&B <C>")
        self.assertEqual(root.findtext("actor/name"), "猫 & 狗")
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (name,tag_url) VALUES ('猫','https://example.test/cat')")
            conn.execute("INSERT INTO actors (name,tag_url) VALUES ('猫猫','https://example.test/cats')")
            for code, actor in (("tx9998", "猫"), ("tx9999", "猫猫")):
                conn.execute("INSERT INTO videos (code,title,detail_url,actor_name) VALUES (?,?,?,?)",
                             (code, actor, f"https://example.test/{code}", actor))
        self.login()
        response = self.client.delete("/api/actors/猫")
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            remaining = conn.execute("SELECT code FROM videos").fetchall()
        self.assertEqual([row["code"] for row in remaining], ["tx9999"])

    def test_pagination_rejects_invalid_bounds(self):
        self.login()
        for url in ("/api/actors?page=0", "/api/videos?limit=100000",
                    "/api/tasks?page=-1", "/api/logs?limit=999999",
                    "/api/videos?date_range=invalid"):
            self.assertEqual(self.client.get(url).status_code, 422, url)

    def test_durable_queue_deduplicates_and_never_retries_uncertain_external_write(self):
        first = db.enqueue_background_job("organize_video", {"code": "tx9999"}, "organize_video:tx9999")
        second = db.enqueue_background_job("organize_video", {"code": "tx9999"}, "organize_video:tx9999")
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["id"], second["id"])
        claimed = db.claim_background_job()
        self.assertEqual(claimed["id"], first["id"])
        # Even a just-claimed job may already have changed CD2; no time cutoff.
        self.assertEqual(db.recover_stale_background_jobs(), 1)
        with db.get_db() as conn:
            row = conn.execute("SELECT status, error_message FROM background_jobs WHERE id=?", (first["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("核查", row["error_message"])
        self.assertIsNone(db.claim_background_job())
        self.login()
        retry = self.client.post(f"/api/jobs/{first['id']}/retry")
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(db.claim_background_job()["id"], first["id"])

    def test_job_error_and_result_never_persist_upstream_secret(self):
        self.login()
        job = db.enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET max_attempts=3 WHERE id=?", (job["id"],))
        with patch("app.jobs.execute_background_job", side_effect=RuntimeError("token=private-upstream-token")):
            result = process_one_background_job()
        self.assertFalse(result["success"])
        with db.get_db() as conn:
            row = conn.execute("SELECT status, error_message, max_attempts FROM background_jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["max_attempts"], 3)  # Legacy setting still must not cause automatic retry
        self.assertNotIn("private-upstream-token", row["error_message"])
        next_job = db.enqueue_background_job("refresh_all_actors")
        with patch("app.jobs.execute_background_job", return_value={"success": False, "message": "secret=upstream"}):
            self.assertFalse(process_one_background_job()["success"])
        with db.get_db() as conn:
            row = conn.execute("SELECT error_message FROM background_jobs WHERE id=?", (next_job["id"],)).fetchone()
        self.assertNotIn("secret=upstream", row["error_message"])
        successful = db.enqueue_background_job("refresh_all_actors")
        with patch("app.jobs.execute_background_job", return_value={"success": True, "total": 3, "message": "secret=upstream"}):
            self.assertTrue(process_one_background_job()["success"])
        with db.get_db() as conn:
            result = conn.execute("SELECT result FROM background_jobs WHERE id=?", (successful["id"],)).fetchone()[0]
        self.assertIn('"total": 3', result)
        self.assertNotIn("secret=upstream", result)

    def test_failed_job_cannot_retry_while_same_key_active(self):
        failed = db.enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
        db.claim_background_job()
        db.recover_stale_background_jobs()
        db.enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
        self.login()
        self.assertEqual(self.client.post(f"/api/jobs/{failed['id']}/retry").status_code, 409)

    def test_jobs_endpoint_is_session_only(self):
        self.assertEqual(self.client.get("/api/jobs").status_code, 401)
        self.login()
        self.assertEqual(self.client.get("/api/jobs").status_code, 200)

    def test_single_job_status_survives_latest_list_limit_and_hides_paths(self):
        first = db.enqueue_background_job(
            "resolve_collection_parts", {"code": "tx101", "candidate_paths": ["/private/path.mp4"]}
        )
        later = db.enqueue_background_job("emby_refresh")
        for _ in range(22):
            db.enqueue_background_job("emby_refresh")
        self.assertNotIn(first["id"], [job["id"] for job in db.list_background_jobs(20)])
        self.assertEqual(self.client.get(f"/api/jobs/{first['id']}").status_code, 401)
        self.login()
        res = self.client.get(f"/api/jobs/{later['id']}")
        self.assertEqual(res.status_code, 200)
        self.assertGreaterEqual(res.json()["earlier_active_count"], 1)
        self.assertGreaterEqual(res.json()["queue_seconds"], 0)
        self.assertIsNone(res.json()["run_seconds"])
        tracked = self.client.get(f"/api/jobs/{first['id']}")
        self.assertEqual(tracked.json()["status"], "queued")
        self.assertEqual(tracked.json()["payload"], {"code": "tx101"})
        self.assertNotIn("/private/path.mp4", tracked.text)
        self.assertEqual(self.client.get("/api/jobs/99999").status_code, 404)
        db.claim_background_job()
        db.finish_background_job(first["id"], True, result={"completed": True})
        finished = self.client.get(f"/api/jobs/{first['id']}").json()
        self.assertEqual(finished["status"], "success")
        self.assertGreaterEqual(finished["run_seconds"], 0)

    def test_lifespan_rejects_second_worker_without_touching_jobs(self):
        pending = db.enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
        with TestClient(app):
            with self.assertRaisesRegex(RuntimeError, "另一 CNMuse 实例"):
                with TestClient(app):
                    pass
            with db.get_db() as conn:
                status = conn.execute("SELECT status FROM background_jobs WHERE id=?", (pending["id"],)).fetchone()[0]
            self.assertEqual(status, "queued")

    def test_queue_execution_with_mocked_dispatch(self):
        job = db.enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
        with patch("app.jobs.execute_background_job", return_value={"success": True, "total": 1}) as execute:
            result = process_one_background_job()
        self.assertEqual(result["id"], job["id"])
        execute.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM background_jobs WHERE id=?", (job["id"],)).fetchone()[0], "success")


if __name__ == "__main__":
    unittest.main()
