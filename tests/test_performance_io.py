"""Isolated incremental-log and display-image regression tests (no remote I/O)."""
import io
import os
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from app import database as db
from app.api import app, image_proxy
from app.cover_cache import cache_path, variant_cache_path, write_cached_cover, _REQUEST_LOCKS
from app.image_proxy import resize_cover_as_jpeg
from app.security import clear_login_rate_limits


def jpeg(size=(1600, 1000), color='red'):
    out = io.BytesIO()
    Image.new('RGB', size, color).save(out, 'JPEG')
    return out.getvalue()


class PerformanceIOTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_db = db.DB_PATH
        db.DB_PATH = str(Path(self.temp.name) / 'test.db')
        db.init_db()
        clear_login_rate_limits()
        self.env = patch.dict(os.environ, {'CNMUSE_USERNAME': 'tester', 'CNMUSE_PASSWORD': 'test-password-long-enough'})
        self.env.start()
        self.cache = patch('app.api.COVERS_DIR', self.temp.name)
        self.cache.start()
        self.client = TestClient(app)
        page = self.client.get('/login')
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        self.assertEqual(self.client.post('/login', data={
            'username': 'tester', 'password': 'test-password-long-enough', 'csrf_token': csrf,
        }, follow_redirects=False).status_code, 303)
        self.url = 'https://madouqu.com/wp-content/uploads/test-cover.jpg'

    def tearDown(self):
        self.client.close()
        self.cache.stop()
        self.env.stop()
        clear_login_rate_limits()
        db.DB_PATH = self.original_db
        self.temp.cleanup()

    def add_logs(self, messages):
        with db.get_db() as conn:
            conn.executemany('INSERT INTO system_logs(level,module,message) VALUES (?,?,?)', messages)

    def test_log_array_backcompat_and_empty_increment(self):
        self.add_logs([('INFO', 'jobs', 'first'), ('ERROR', 'jobs', 'second')])
        response = self.client.get('/api/logs')
        self.assertIsInstance(response.json(), list)
        self.assertEqual([r['message'] for r in response.json()], ['second', 'first'])
        first, last = response.headers['x-log-first-id'], response.headers['x-log-last-id']
        delta = self.client.get('/api/logs', params={'after_id': last})
        self.assertEqual(delta.json(), [])
        self.assertEqual(delta.content, b"[]")
        self.assertEqual(delta.headers['x-log-first-id'], first)
        self.assertEqual(delta.headers['x-log-last-id'], last)
        self.assertEqual(delta.headers['cache-control'], 'no-store')

    def test_log_filtered_cursor_uses_global_horizon(self):
        self.add_logs([('INFO', 'jobs', 'keep one'), ('INFO', 'jobs', 'SSH legacy'), ('ERROR', 'api', 'other')])
        full = self.client.get('/api/logs', params={'level': 'INFO', 'module': 'jobs', 'q': 'keep'})
        self.assertEqual(len(full.json()), 1)
        self.assertGreater(int(full.headers['x-log-last-id']), full.json()[0]['id'])
        cursor = full.headers['x-log-last-id']
        self.add_logs([('INFO', 'jobs', 'keep next'), ('INFO', 'jobs', 'docker hidden')])
        delta = self.client.get('/api/logs', params={'after_id': cursor, 'module': 'jobs', 'q': 'keep'})
        self.assertEqual([r['message'] for r in delta.json()], ['keep next'])
        legacy = self.client.get('/api/logs', params={'after_id': cursor, 'include_legacy': 'true'})
        self.assertEqual(len(legacy.json()), 2)

    def test_log_retention_clear_and_id_rollback(self):
        self.add_logs([('INFO', 'jobs', str(i)) for i in range(310)])
        full = self.client.get('/api/logs', params={'limit': 300})
        self.assertEqual(len(full.json()), 300)
        last = int(full.headers['x-log-last-id'])
        with db.get_db() as conn:
            conn.execute('DELETE FROM system_logs WHERE id < ?', (last,))
        response = self.client.get('/api/logs', params={'after_id': last})
        self.assertEqual(response.json(), [])
        self.assertEqual(int(response.headers['x-log-first-id']), last)
        self.client.delete('/api/logs')
        empty = self.client.get('/api/logs', params={'after_id': last})
        self.assertEqual(empty.json(), [])
        self.assertEqual(empty.headers['x-log-last-id'], '0')
        self.assertEqual(empty.headers['x-log-reset'], 'true')
        with db.get_db() as conn:
            conn.execute("INSERT INTO system_logs(id,level,module,message) VALUES(1,'INFO','jobs','restored')")
        restored = self.client.get('/api/logs', params={'after_id': last})
        self.assertEqual(restored.headers['x-log-reset'], 'true')
        self.assertEqual(restored.json()[0]['id'], 1)

    def test_log_burst_returns_latest_bounded_slice_and_rejects_bad_cursor(self):
        self.add_logs([('INFO', 'jobs', str(i)) for i in range(450)])
        response = self.client.get('/api/logs', params={'after_id': 1, 'limit': 300})
        self.assertEqual(len(response.json()), 300)
        self.assertEqual(response.json()[0]['id'], int(response.headers['x-log-last-id']))
        self.assertEqual(response.json()[-1]['id'], response.json()[0]['id'] - 299)
        self.assertEqual(self.client.get('/api/logs?after_id=-1').status_code, 422)

    def test_cover_variants_are_cached_and_original_is_unchanged(self):
        original = jpeg((2400, 1600))
        with patch('app.api.fetch_cover_as_jpeg', return_value=original) as fetch:
            for size, expected in [('avatar', (384, 256)), ('card', (960, 640))]:
                first = self.client.get('/api/image-proxy', params={'url': self.url, 'size': size})
                self.assertEqual(first.status_code, 200)
                self.assertEqual(Image.open(io.BytesIO(first.content)).size, expected)
                again = self.client.get('/api/image-proxy', params={'url': self.url, 'size': size})
                self.assertEqual(first.content, again.content)
                self.assertTrue(variant_cache_path(self.temp.name, self.url, size).exists())
            self.assertEqual(self.client.get('/api/image-proxy', params={'url': self.url}).content, original)
            fetch.assert_called_once_with(self.url)

    def test_small_portrait_and_exif_orientation(self):
        small = resize_cover_as_jpeg(jpeg((100, 200)), 'avatar')
        self.assertEqual(Image.open(io.BytesIO(small)).size, (100, 200))
        im = Image.new('RGB', (1600, 1000))
        exif = im.getexif()
        exif[274] = 6
        output = io.BytesIO()
        im.save(output, 'JPEG', exif=exif)
        rotated = resize_cover_as_jpeg(output.getvalue(), 'avatar')
        self.assertEqual(Image.open(io.BytesIO(rotated)).size, (240, 384))

    def test_refresh_failure_keeps_all_sizes_success_invalidates_variants(self):
        with patch('app.api.fetch_cover_as_jpeg', return_value=jpeg(color='red')):
            old = self.client.get('/api/image-proxy', params={'url': self.url, 'size': 'avatar'}).content
            self.client.get('/api/image-proxy', params={'url': self.url, 'size': 'card'})
        with patch('app.api.fetch_cover_as_jpeg', side_effect=OSError('unavailable')):
            self.assertEqual(self.client.post('/api/image-proxy/refresh', json={'url': self.url}).status_code, 502)
        self.assertEqual(variant_cache_path(self.temp.name, self.url, 'avatar').read_bytes(), old)
        self.assertTrue(variant_cache_path(self.temp.name, self.url, 'card').exists())
        with patch('app.api.fetch_cover_as_jpeg', return_value=jpeg(color='blue')):
            self.assertEqual(self.client.post('/api/image-proxy/refresh', json={'url': self.url}).status_code, 200)
        for size in ('card', 'avatar'):
            self.assertFalse(variant_cache_path(self.temp.name, self.url, size).exists())
        with patch('app.api.fetch_cover_as_jpeg', side_effect=AssertionError('must reuse original')):
            new = self.client.get('/api/image-proxy', params={'url': self.url, 'size': 'avatar'}).content
        self.assertNotEqual(old, new)

    def test_image_sizes_stay_bounded_and_cache_cannot_bypass_allowlist_or_login(self):
        for size in ('4000', '../escape', 'unknown'):
            self.assertEqual(self.client.get('/api/image-proxy', params={'url': self.url, 'size': size}).status_code, 422)
        url = 'https://127.0.0.1/private.jpg'
        write_cached_cover(variant_cache_path(self.temp.name, url, 'avatar'), jpeg())
        self.assertEqual(self.client.get('/api/image-proxy', params={'url': url, 'size': 'avatar'}).status_code, 400)
        self.client.cookies.clear()
        self.assertEqual(self.client.get('/api/image-proxy', params={'url': self.url, 'size': 'avatar'}).status_code, 401)

    def test_concurrent_cold_sizes_share_one_fetch_and_locks_are_released(self):
        start = threading.Barrier(6)
        original = jpeg()
        def request(size):
            start.wait(timeout=4)
            return image_proxy(self.url, size).body
        with patch('app.api.fetch_cover_as_jpeg', return_value=original) as fetch, ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(request, ['original', 'avatar', 'card'] * 2))
            fetch.assert_called_once_with(self.url)
        self.assertEqual(results[:3], results[3:])
        self.assertEqual(_REQUEST_LOCKS, {})

    def test_unrelated_covers_fetch_concurrently(self):
        both = threading.Barrier(2)
        original = jpeg()
        def fetch(_):
            both.wait(timeout=4)  # A global lock would fail this test.
            return original
        with patch('app.api.fetch_cover_as_jpeg', side_effect=fetch), ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda url: image_proxy(url, 'avatar'), [self.url, self.url + '?second']))
        self.assertEqual(_REQUEST_LOCKS, {})
