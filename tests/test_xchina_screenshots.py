"""Lazy screenshot retrieval never changes a film's state or proxies arbitrary URLs."""
import io
import json
import os
import re
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from PIL import Image

from app import database as db
from app.api import app, list_videos
from app.security import clear_login_rate_limits
from app.xchina_client import XChinaError, fetch_page
from app.jobs import execute_background_job
from app.xchina_screenshots import (_screenshot_source, confirmed_video_screenshots,
                                     screenshot_bytes, work_url)
from app.xchina_service import external_state, review_match
import test_xchina_review


def page(src='https://img.xchina.download/screenshot/work.webp'):
    return BeautifulSoup(f'''<div class="tab-nav" data-tab="tab_1">截屏</div>
        <div class="tab-content" id="tab_1"><div class="screenshot-container">
        <img src="https://img.xchina.download/cover/work.webp"><img src="{src}"></div></div>''', 'html.parser')


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        # HTTP/auth tests run jobs explicitly. A lifespan worker would race the
        # fixture, consume mocked jobs and outlive its temporary database.
        scheduler = patch('app.api.start_scheduler')
        scheduler.start()
        self.addCleanup(scheduler.stop)
        self.fixture = test_xchina_review.ReviewTests('test_same_actor_only_and_shared_films_are_eligible')
        self.fixture.setUp()

    def tearDown(self):
        self.fixture.tearDown()

    def library(self):
        return list_videos(actor=None, studio_id=None, q=None, has_magnet=None, status=None,
                           pipeline_status='all', subscription_stage='all', media_type='all',
                           emby_status='all', sort_by='code_asc', date_range='all', page=1, limit=30)['videos']

    def test_manual_confirmation_only_appears_in_film_library_until_undo(self):
        self.fixture.scan()
        pending = external_state(1, filter_by='all')['works'][0]
        self.assertTrue(pending['screenshot']['image_url'].endswith('/work.jpg'))
        self.assertFalse(any(v['external_screenshots'] for v in self.library()))
        review_match(**self.fixture.payload())
        videos = {v['id']: v for v in self.library()}
        self.assertEqual(len(videos[1]['external_screenshots']), 1)
        self.assertEqual(videos[1]['external_screenshots'][0]['source_url'], work_url('work'))
        self.assertFalse(videos[2]['external_screenshots'])
        self.assertFalse(videos[3]['external_screenshots'])
        review_match(**self.fixture.payload(action='undo'))
        self.assertFalse(any(v['external_screenshots'] for v in self.library()))

    def test_changed_title_or_unlinked_actor_removes_film_entry(self):
        self.fixture.scan(); review_match(**self.fixture.payload())
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title='不相同' WHERE id=1")
        self.assertFalse(any(v['external_screenshots'] for v in self.library()))
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title=? WHERE id=1", ('城市图书馆之旅',))
            conn.execute("UPDATE actors SET xchina_url=NULL WHERE id=1")
        self.assertFalse(any(v['external_screenshots'] for v in self.library()))

    def test_scheduled_cache_queues_only_confirmed_matches(self):
        self.fixture.scan()
        review_match(**self.fixture.payload())
        result = execute_background_job('cache_xchina_screenshots', {'batch_size': 12})
        self.assertTrue(result['success'])
        self.assertEqual(result['queued'], 0)
        self.assertGreaterEqual(result['skipped'], 1)
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT job_type, status, dedupe_key FROM background_jobs WHERE job_type='xchina_screenshot'"
            ).fetchone()
        self.assertEqual(row['job_type'], 'xchina_screenshot')
        self.assertEqual(row['status'], 'queued')
        self.assertTrue(row['dedupe_key'].startswith('xchina_screenshot:1:'))

    def test_on_demand_cache_and_current_scan_scope(self):
        self.assertIsNone(screenshot_bytes(1, 'work'))
        self.fixture.scan()
        buffer = io.BytesIO()
        Image.new('RGB', (150, 90), 'teal').save(buffer, format='WEBP')
        class Reply:
            status_code = 200
            headers = {'Content-Type': 'image/webp'}
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def iter_content(self, _): yield buffer.getvalue()
        with patch('app.xchina_screenshots.fetch_page', return_value=page()) as fetch, \
             patch('app.xchina_screenshots.requests.get', return_value=Reply()) as get:
            first = screenshot_bytes(1, 'work')
            self.assertTrue(first.startswith(b'\xff\xd8'))
            self.assertEqual(screenshot_bytes(1, 'work'), first)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(get.call_count, 1)
        with self.assertRaises(ValueError): screenshot_bytes(1, '../admin')
        self.assertIsNone(screenshot_bytes(2, 'work'))
        with db.get_db() as conn: conn.execute("UPDATE actors SET xchina_url=NULL WHERE id=1")
        self.assertIsNone(screenshot_bytes(1, 'work'))  # Cached bytes must not bypass authorization.

    def test_untrusted_image_hosts_and_cover_are_rejected(self):
        for src in ('https://evil.test/screenshot/work.webp',
                    'https://img.xchina.download/cover/work.webp',
                    'https://img.xchina.download/screenshot/other.webp',
                    'https://img.xchina.download/screenshot/work.webp?token=bad'):
            with self.assertRaises(XChinaError): _screenshot_source(page(src), 'work')

    def test_lazy_source_and_non_webp_mime_are_still_validated_by_decode(self):
        self.fixture.scan()
        lazy = BeautifulSoup(
            '<div class="tab-nav" data-tab="tab_1">截屏</div>'
            '<div class="tab-content" id="tab_1"><div class="screenshot-container">'
            '<img src="/placeholder.gif" data-src="https://img.xchina.download/screenshot/work.webp">'
            '<img data-src="https://img.xchina.download/screenshot/work.webp"></div></div>',
            'html.parser',
        )
        self.assertEqual(_screenshot_source(lazy, 'work'),
                         'https://img.xchina.download/screenshot/work.webp')
        encoded = io.BytesIO()
        Image.new('RGB', (120, 80), 'teal').save(encoded, format='WEBP')

        class Reply:
            status_code = 200
            headers = {'Content-Type': 'image/jpeg'}
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def iter_content(self, _): yield encoded.getvalue()

        with patch('app.xchina_screenshots.fetch_page', return_value=lazy), \
             patch('app.xchina_screenshots.requests.get', return_value=Reply()):
            self.assertTrue(screenshot_bytes(1, 'work').startswith(b'\xff\xd8'))

    def test_authenticated_route_and_video_page(self):
        self.fixture.scan()
        with patch.dict(os.environ, {'CNMUSE_USERNAME':'tester','CNMUSE_PASSWORD':'test-long-password'}):
            clear_login_rate_limits()
            with TestClient(app) as client:
                uri='/api/actors/1/external-screenshot/work.jpg'
                self.assertEqual(client.get(uri).status_code,401)
                token=re.search(r'name="csrf_token" value="([^"]+)"',client.get('/login').text).group(1)
                client.post('/login',data={'username':'tester','password':'test-long-password','csrf_token':token,'next':'/'})
                self.assertEqual(client.get('/api/videos?q=tx1001').status_code,200)
                self.assertEqual(client.get('/api/actors/1/external-screenshot/unknown.jpg').status_code,404)
                self.assertEqual(client.get('/api/actors/1/external-screenshot/..bad.jpg').status_code,422)

    def test_authenticated_http_returns_jpeg_and_stale_source_is_denied(self):
        self.fixture.scan()
        encoded = io.BytesIO()
        Image.new('RGB', (150, 90), 'teal').save(encoded, format='WEBP')
        class Reply:
            status_code = 200
            headers = {'Content-Type': 'image/webp'}
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def iter_content(self, _): yield encoded.getvalue()
        with patch.dict(os.environ, {'CNMUSE_USERNAME':'tester','CNMUSE_PASSWORD':'test-long-password'}):
            clear_login_rate_limits()
            with TestClient(app) as client:
                uri = '/api/actors/1/external-screenshot/work.jpg'
                with patch('app.xchina_screenshots.fetch_page', return_value=page()) as fetch, \
                     patch('app.xchina_screenshots.requests.get', return_value=Reply()) as get:
                    self.assertEqual(client.get(uri).status_code, 401)
                    self.assertEqual(fetch.call_count, 0)
                    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get('/login').text).group(1)
                    login = client.post('/login', data={'username':'tester','password':'test-long-password',
                                                        'csrf_token':token,'next':'/'})
                    self.assertEqual(login.status_code, 200)
                    result = client.get(uri)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.headers['content-type'], 'image/jpeg')
                    self.assertIn('private', result.headers['cache-control'])
                    with Image.open(io.BytesIO(result.content)) as image:
                        self.assertEqual(image.size, (150, 90))
                    self.assertEqual(client.get(uri).content, result.content)
                    self.assertEqual(fetch.call_count, 1)
                    self.assertEqual(get.call_count, 1)
                    with db.get_db() as conn:
                        conn.execute('UPDATE actors SET xchina_url=NULL WHERE id=1')
                    self.assertEqual(client.get(uri).status_code, 404)
                    self.assertEqual(fetch.call_count, 1)

    def test_image_failure_and_cache_cap_are_fail_closed(self):
        self.fixture.scan()
        class Reply:
            def __init__(self, status, mime, data):
                self.status_code, self.headers, self.data = status, {'Content-Type': mime}, data
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def iter_content(self, _): yield self.data
        with patch('app.xchina_screenshots.fetch_page', return_value=page()):
            for index, reply in enumerate((Reply(302, 'image/webp', b''), Reply(200, 'text/html', b'<h1>blocked</h1>'),
                          Reply(200, 'image/webp', b'not an image'))):
                with patch('app.xchina_health._now',return_value=1_900_000_000+index*86401), patch('app.xchina_screenshots.requests.get', return_value=reply):
                    with self.assertRaises(XChinaError): screenshot_bytes(1, 'work')
            with patch('app.xchina_health._now',return_value=1_900_000_000+3*86401), patch('app.xchina_screenshots.MAX_IMAGE_BYTES', 8), \
                 patch('app.xchina_screenshots.requests.get', return_value=Reply(200, 'image/webp', b'0123456789')):
                with self.assertRaises(XChinaError): screenshot_bytes(1, 'work')
            encoded = io.BytesIO()
            Image.new('RGB', (120, 80), 'teal').save(encoded, format='WEBP')
            directory = os.path.join(os.path.dirname(db.DB_PATH), 'xchina_screenshots')
            os.makedirs(directory, exist_ok=True)
            old = os.path.join(directory, 'old.jpg')
            with open(old, 'wb') as output: output.write(b'\xff\xd8' + b'x'*1000 + b'\xff\xd9')
            os.utime(old, (1, 1))
            jpeg = io.BytesIO()
            Image.new('RGB', (120, 80), 'teal').save(jpeg, format='JPEG', quality=85)
            cap = len(jpeg.getvalue()) + 10
            with patch('app.xchina_health._now',return_value=1_900_000_000+4*86401), patch('app.xchina_screenshots.MAX_CACHE_BYTES', cap), \
                 patch('app.xchina_screenshots.requests.get', return_value=Reply(200, 'image/webp', encoded.getvalue())):
                self.assertTrue(screenshot_bytes(1, 'work').startswith(b'\xff\xd8'))
            self.assertFalse(os.path.exists(old))
            self.assertLessEqual(sum(os.path.getsize(os.path.join(directory, name)) for name in os.listdir(directory)), cap)

    def test_video_detail_fetch_is_allowlisted_and_redirect_checked(self):
        html='<title>作品</title><div class="tab-nav" data-tab="tab_1">截屏</div>'
        solution={'status':'ok','solution':{'url':work_url('work'),'status':200,'response':html}}
        class FlareReply:
            status_code=200
            def __enter__(self): return self
            def __exit__(self,*_): pass
            def iter_content(self,chunk_size): yield json.dumps(solution).encode()
        with patch('app.xchina_client.requests.post',return_value=FlareReply()) as post:
            fetch_page('http://127.0.0.1:8191/v1',work_url('work'))
            post.assert_called_once()
            with self.assertRaises(ValueError): fetch_page('http://127.0.0.1:8191/v1','https://evil.test/video/id-work.html')


if __name__ == '__main__': unittest.main()
