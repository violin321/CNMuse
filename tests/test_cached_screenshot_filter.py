"""The library cache filter is offline, live-authorized and paginated server-side."""
import io
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from app import database as db
from app.api import app, list_videos
from app.cover_cache import cache_path
from app.security import clear_login_rate_limits
from app.xchina_screenshots import cached_video_screenshot_ids, work_url
from app.xchina_service import external_state, review_match
import test_xchina_review


class CachedScreenshotFilterTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_xchina_review.ReviewTests('test_same_actor_only_and_shared_films_are_eligible')
        self.fixture.setUp()
        self.fixture.scan()
        review_match(**self.fixture.payload())

    def tearDown(self):
        self.fixture.tearDown()

    def library(self, **overrides):
        params = dict(actor=None, studio_id=None, q=None, has_magnet=None, status=None,
                      pipeline_status='all', subscription_stage='all', media_type='all',
                      emby_status='all', sort_by='code_asc', date_range='all', page=1, limit=30,
                      screenshot_cache='cached')
        params.update(overrides)
        return list_videos(**params)

    def cache(self, work='work', directory='xchina_screenshots', data=None):
        if data is None:
            out = io.BytesIO()
            Image.new('RGB', (96, 64), 'teal').save(out, format='JPEG')
            data = out.getvalue()
        path = cache_path(Path(db.DB_PATH).parent / directory, work_url(work))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_confirmation_and_successful_job_without_file_do_not_count(self):
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET status='success',result=? WHERE job_type='xchina_screenshot'",
                         ('{"success":true,"cached":true}',))
        self.assertEqual(self.library()['total'], 0)
        self.assertEqual(len(self.library(screenshot_cache='all')['videos']), 3)

    def test_only_complete_local_screenshot_counts_not_cover_sprite_or_corruption(self):
        self.cache(directory='covers')
        self.cache(directory='xchina_preview_sprites')
        self.assertEqual(self.library()['total'], 0)
        for data in (b'', b'not an image', b'\xff\xd8broken\xff\xd9'):
            with self.subTest(data=data):
                self.cache(data=data)
                self.assertEqual(self.library()['total'], 0)
        self.cache()
        result = self.library()
        self.assertEqual(result['total'], 1)
        self.assertEqual([v['id'] for v in result['videos']], [1])
        self.assertEqual(result['screenshot_cache'], 'cached')

    def test_filter_is_offline_read_only_and_does_not_refresh_cache_recency(self):
        path = self.cache()
        os.utime(path, (1234567890, 1234567890))
        before = self.fixture.business_snapshot()
        with patch('app.xchina_screenshots.fetch_page', side_effect=AssertionError('network')), \
             patch('app.xchina_screenshots.requests.get', side_effect=AssertionError('network')):
            self.assertEqual(self.library()['total'], 1)
        self.assertEqual(path.stat().st_mtime, 1234567890)
        self.assertEqual(before, self.fixture.business_snapshot())
        path.unlink()
        self.assertEqual(self.library()['total'], 0)  # No stale positive memoization.

    def test_revoked_or_changed_confirmation_hides_even_existing_cache(self):
        self.cache()
        self.assertEqual(self.library()['total'], 1)
        review_match(**self.fixture.payload(action='undo'))
        self.assertEqual(self.library()['total'], 0)
        review_match(**self.fixture.payload())
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title='Changed identity' WHERE id=1")
        self.assertEqual(self.library()['total'], 0)

    def test_changed_source_and_actor_membership_invalidate_cached_links(self):
        self.cache()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='other' WHERE id=1")
        self.assertEqual(self.library()['total'], 0)
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='测试艺人' WHERE id=1")
            conn.execute("UPDATE actors SET xchina_url=NULL WHERE id=1")
        self.assertEqual(self.library()['total'], 0)

    def test_count_and_paging_apply_after_cache_filter_including_empty_pages(self):
        self.cache()
        with db.get_db() as conn:
            scan_id = conn.execute('SELECT scan_id FROM actor_external_works LIMIT 1').fetchone()[0]
            conn.execute('INSERT INTO actor_external_works(scan_id,url,title,code) VALUES(?,?,?,?)',
                         (scan_id, work_url('second'), test_xchina_review.TITLE, None))
        works = external_state(1, filter_by='all')['works']
        second = next(w for w in works if w['url'] == work_url('second'))
        review_match(**self.fixture.payload(work=second, video_id=3))
        self.cache('second')
        for page, expected in ((1, [1]), (2, [3]), (3, [])):
            result = self.library(page=page, limit=1)
            self.assertEqual(result['total'], 2)
            self.assertEqual([v['id'] for v in result['videos']], expected)
            self.assertEqual(result['page'], page)

    def test_filter_composes_with_actor_studio_search_and_emby(self):
        self.cache()
        with db.get_db() as conn:
            db.sync_video_studio_links(conn, 1, ['Test studio'])
            studio_id = conn.execute('SELECT id FROM studios LIMIT 1').fetchone()[0]
        self.assertEqual(self.library(actor='测试艺人', studio_id=studio_id, q='tx1001')['total'], 1)
        for filters in (dict(actor='另一艺人'), dict(studio_id=studio_id + 1),
                        dict(q='tx1002'), dict(emby_status='in_emby')):
            with self.subTest(filters=filters):
                self.assertEqual(self.library(**filters)['total'], 0)

    def test_default_library_does_not_scan_cache(self):
        with patch('app.xchina_screenshots.cached_video_screenshot_ids', side_effect=AssertionError('unneeded scan')):
            self.assertEqual(self.library(screenshot_cache='all')['total'], 3)

    def test_authenticated_http_parameter_and_invalid_values(self):
        self.cache()
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'tester', 'CNMUSE_PASSWORD': 'test-long-password'}):
            clear_login_rate_limits()
            client = TestClient(app)
            self.assertIn(client.get('/api/videos?screenshot_cache=cached', follow_redirects=False).status_code, (401, 303))
            token = re.search(r'name="csrf_token" value="([^"]+)"', client.get('/login').text).group(1)
            reply = client.post('/login', data={'username': 'tester', 'password': 'test-long-password',
                                               'csrf_token': token, 'next': '/'})
            self.assertEqual(reply.status_code, 200)
            reply = client.get('/api/videos?screenshot_cache=cached&limit=1')
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.json()['total'], 1)
            self.assertEqual(client.get('/api/videos?screenshot_cache=bogus').status_code, 422)
