"""Authenticated xChina screenshots for manual comparison and confirmed matches.

The external review page still loads screenshots on demand. A confirmed match
may also enqueue an idempotent prefetch so the film-library card is ready before
its first preview; no user URL is proxied.
"""
from __future__ import annotations

import io
import re
from collections import defaultdict
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, UnidentifiedImageError

from app import database as db
from app.cover_cache import (cache_path, cover_request_lock, prune_cover_cache,
                             read_cached_cover, write_cached_cover)
from app.xchina_client import XChinaError, endpoint_url, fetch_page
from app.xchina_matching import TitleIndex
from app.xchina_service import _valid_decision, effective_scan

WORK_ID = re.compile(r'[a-zA-Z0-9]{1,48}\Z')
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_CACHE_BYTES = 96 * 1024 * 1024
MAX_SPRITE_CACHE_BYTES = 96 * 1024 * 1024
_slots = BoundedSemaphore(2)


def work_url(work_id: str) -> str:
    if not WORK_ID.fullmatch(work_id):
        raise ValueError('作品标识无效')
    return f'https://xchina.co/video/id-{work_id}.html'


def _current_work(conn, actor_id: int, work_id: str) -> dict | None:
    url = work_url(work_id)
    actor = conn.execute('SELECT name,xchina_url FROM actors WHERE id=?',(actor_id,)).fetchone()
    if not actor or not actor['xchina_url']: return None
    scan = effective_scan(conn,actor_id,actor['xchina_url'])
    if not scan:
        scan = conn.execute('SELECT * FROM actor_external_scans WHERE actor_id=? AND source_url=? ORDER BY created_at DESC,id DESC LIMIT 1',(actor_id,actor['xchina_url'])).fetchone()
    if not scan: return None
    row = conn.execute('SELECT url,title,code,? AS actor_name FROM actor_external_works WHERE scan_id=? AND url=?',(actor['name'],scan['id'],url)).fetchone()
    return dict(row) if row else None


def screenshot_reference(actor_id: int, work_id: str, title: str, source_url: str, actor_name: str = '') -> dict:
    return {'title': title, 'source_url': source_url, 'actor_name': actor_name,
            'image_url': f'/api/actors/{actor_id}/external-screenshot/{work_id}.jpg'}


def confirmed_video_screenshots(conn, video_ids: list[int]) -> dict[int, list[dict]]:
    """Only live, valid human decisions appear on film-library cards."""
    if not video_ids:
        return {}
    slots = ','.join('?' for _ in video_ids)
    rows = conn.execute(f'''SELECT m.*,w.title AS work_title,w.code AS work_code,
        v.code AS video_code,v.title AS video_title,v.media_type AS video_media_type,
        a.name AS actor_name
        FROM actor_external_matches m
        JOIN actors a ON a.id=m.actor_id AND a.xchina_url=m.source_url
        JOIN videos v ON v.id=m.video_id
        JOIN actor_external_scans s ON s.actor_id=a.id AND s.source_url=a.xchina_url
            AND s.id=COALESCE((SELECT s2.id FROM actor_external_scans s2 WHERE s2.actor_id=a.id AND s2.source_url=a.xchina_url AND s2.status IN ('complete','unverified') AND EXISTS(SELECT 1 FROM actor_external_works w2 WHERE w2.scan_id=s2.id)
                      ORDER BY (SELECT COUNT(*) FROM actor_external_works w3 WHERE w3.scan_id=s2.id) DESC,s2.created_at DESC,s2.id DESC LIMIT 1),
                      (SELECT id FROM actor_external_scans WHERE actor_id=a.id AND source_url=a.xchina_url ORDER BY created_at DESC,id DESC LIMIT 1))
        JOIN actor_external_works w ON w.scan_id=s.id AND w.url=m.work_url
        WHERE m.decision='confirmed' AND m.video_id IN ({slots})
          AND (v.actor_name=a.name OR EXISTS (
              SELECT 1 FROM video_actors va WHERE va.video_id=v.id AND va.actor_id=a.id))
        ORDER BY m.updated_at DESC''', video_ids).fetchall()
    found = defaultdict(list)
    for row in rows:
        decision = dict(row)
        video = {'id': row['video_id'], 'code': row['video_code'], 'title': row['video_title'],
                 'media_type': row['video_media_type']}
        work = {'title': row['work_title'], 'code': row['work_code']}
        if not _valid_decision(decision, work, TitleIndex([video], ())):
            continue
        url = row['work_url']
        match = re.fullmatch(r'https://xchina\.co/video/id-([a-zA-Z0-9]{1,48})\.html', url)
        if match:
            found[row['video_id']].append(screenshot_reference(row['actor_id'], match[1],
                row['work_title'], url, row['actor_name']))
    return dict(found)


def cached_video_screenshot_ids(conn) -> list[int]:
    """Live confirmed links with a complete local JPEG; never fetch or touch LRU."""
    candidates = [row[0] for row in conn.execute(
        "SELECT DISTINCT video_id FROM actor_external_matches "
        "WHERE decision='confirmed' AND video_id IS NOT NULL")]
    directory = Path(db.DB_PATH).parent / 'xchina_screenshots'
    available: dict[str, bool] = {}
    found: set[int] = set()
    # Bound SQL variables while reusing the same authorization/fingerprint rules
    # as the library cards. A sprite or a successful job alone is not a cache hit.
    for start in range(0, len(candidates), 400):
        refs = confirmed_video_screenshots(conn, candidates[start:start + 400])
        for video_id, items in refs.items():
            for item in items:
                url = item['source_url']
                if url not in available:
                    available[url] = False
                    try:
                        with cache_path(directory, url).open('rb') as stream:
                            data = stream.read(MAX_IMAGE_BYTES + 1)
                        if (4 <= len(data) <= MAX_IMAGE_BYTES
                                and data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9')):
                            with Image.open(io.BytesIO(data)) as image:
                                if image.format == 'JPEG':
                                    image.load()
                                    available[url] = True
                    except (OSError, ValueError, Image.DecompressionBombError):
                        pass  # Missing, pruned, unreadable or corrupt files aren't cached.
                if available[url]:
                    found.add(video_id)
                    break
    return sorted(found)


def _image_candidates(img) -> list[str]:
    """Read the site's lazy-image variants without trusting arbitrary URLs."""
    values: list[str] = []
    for attr in ('src', 'data-src', 'data-original', 'data-lazy-src', 'data-original-src'):
        value = str(img.get(attr) or '').strip()
        if value:
            values.append(value)
    for attr in ('srcset', 'data-srcset'):
        raw = str(img.get(attr) or '').strip()
        if raw:
            # A srcset descriptor is ``url 2x``; only the URL token matters.
            values.extend(part.strip().split()[0] for part in raw.split(',') if part.strip())
    return values


def _screenshot_source(soup, work_id: str) -> str:
    tabs = [tab for tab in soup.select('.tab-nav') if tab.get_text(' ', strip=True) == '截屏']
    if len(tabs) != 1:
        from app.xchina_adapter import is_v2
        if is_v2(soup, 'video') and soup.select_one('main h1'):
            raise XChinaError('此作品缺少可用预览及截图，已跳过；7 天后复核，不影响其他作品', code='not_provided')
        raise XChinaError('外站未提供可识别的截屏标签')
    tab_id = tabs[0].get('data-tab', '')
    if not re.fullmatch(r'[a-zA-Z0-9_\-]{1,100}', tab_id):
        raise XChinaError('外站截屏结构无法识别')
    panel = soup.find(id=tab_id)
    if not panel or 'tab-content' not in panel.get('class', []):
        raise XChinaError('外站截屏结构无法识别')
    expected = {
        ('img.xchina.download', f'/screenshot/{work_id}.webp'),
        ('upload.xchina.io', f'/video-screenshot/{work_id}_screenshot.jpg'),
    }
    valid: list[str] = []
    for img in panel.select('.screenshot-container img'):
        for raw in _image_candidates(img):
            url = urljoin('https://img.xchina.download/', raw)
            parsed = urlsplit(url)
            if (parsed.scheme == 'https' and (parsed.netloc, parsed.path) in expected and not parsed.query and not parsed.fragment):
                valid.append(url)
    # The page may render the same lazy image into both src and data-src.
    # Deduplicate that representation but reject a genuinely ambiguous source.
    valid = list(dict.fromkeys(valid))
    if len(valid) != 1:
        raise XChinaError('截屏来源不符合预期，未下载')
    return valid[0]


def _download_image(source: str, *, preserve_size: bool = False) -> bytes:
    try:
        with requests.get(source, headers={'Referer': 'https://xchina.co/', 'User-Agent': 'CNMuse'},
                          timeout=(5, 15), allow_redirects=False, stream=True) as response:
            status = int(response.status_code or 0)
            if status in {408, 425, 429} or status >= 500:
                raise XChinaError(f'截屏源站暂时不可用（HTTP {status}），稍后自动重试', retryable=True)
            if status != 200:
                raise XChinaError(f'截屏源站拒绝或不存在（HTTP {status}），请到原站查看')
            mime = response.headers.get('Content-Type', '').split(';')[0].lower()
            # The CDN has returned image/jpeg and application/octet-stream for
            # the same .webp resource in the past. The allowlisted host/path
            # and Pillow decode are the source-of-truth; MIME is only an early
            # rejection for obvious HTML/JSON challenge responses.
            if mime and not (mime.startswith('image/') or mime == 'application/octet-stream'):
                raise XChinaError(f'截屏响应不是图片（{mime}），请到原站查看')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    raise XChinaError('截屏超过大小限制，未缓存')
                chunks.append(chunk)
        with Image.open(io.BytesIO(b''.join(chunks))) as image:
            if image.width * image.height > 30_000_000:
                raise XChinaError('截屏像素超限，未缓存')
            image.load()
            if not preserve_size:
                image.thumbnail((2000, 2000))
            output = io.BytesIO()
            image.convert('RGB').save(output, format='JPEG', quality=95 if preserve_size else 85,
                                      subsampling=0 if preserve_size else 2)
            return output.getvalue()
    except XChinaError:
        raise
    except requests.RequestException as exc:
        raise XChinaError('截屏网络请求超时或中断，稍后自动重试', retryable=True) from exc
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise XChinaError('截屏内容不是有效图片，请到原站查看') from exc


def _download_vtt(source: str) -> str:
    from app.xchina_preview import MAX_VTT_BYTES
    try:
        with requests.get(source, headers={'Referer': 'https://xchina.co/', 'User-Agent': 'CNMuse'},
                          timeout=(5, 15), allow_redirects=False, stream=True) as response:
            status = int(response.status_code or 0)
            if status in {408, 425, 429} or status >= 500:
                raise XChinaError(f'预览索引暂时不可用（HTTP {status}）', retryable=True)
            if status != 200:
                raise XChinaError('预览索引不存在或发生跳转，未读取')
            mime = response.headers.get('Content-Type', '').split(';')[0].lower()
            if mime and mime not in {'text/vtt', 'text/plain', 'application/octet-stream'}:
                raise XChinaError('预览索引响应格式无法确认')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_VTT_BYTES:
                    raise XChinaError('预览索引超过大小限制')
                chunks.append(chunk)
        return b''.join(chunks).decode('utf-8-sig')
    except requests.RequestException as exc:
        raise XChinaError('预览索引网络请求超时或中断', retryable=True) from exc
    except UnicodeError as exc:
        raise XChinaError('预览索引编码无法确认') from exc


def _player_preview(source: str, work_id: str) -> bytes:
    from app import xchina_health as health
    from app.xchina_preview import compose_preview, parse_frames, select_frames
    frames = select_frames(parse_frames(_download_vtt(source), source, work_id))
    directory = Path(db.DB_PATH).parent / 'xchina_preview_sprites'

    def load_sprite(url):
        path = cache_path(directory, url)
        cached = read_cached_cover(path)
        if cached:
            try:
                with Image.open(io.BytesIO(cached)) as image:
                    if image.width * image.height > 30_000_000:
                        raise ValueError('cached sprite too large')
                    image.verify()
                return cached
            except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
                pass  # Replace damaged cache with a bounded, validated request.
        health.reserve_preview_download(work_id)
        data = _download_image(url, preserve_size=True)
        write_cached_cover(path, data)
        prune_cover_cache(directory, force=True, max_bytes=MAX_SPRITE_CACHE_BYTES)
        return data

    return compose_preview(frames, load_sprite)


def screenshot_bytes(actor_id: int, work_id: str, *, probe: bool = False) -> bytes | None:
    with db.get_db() as conn:
        work = _current_work(conn, actor_id, work_id)
    if not work:
        return None
    directory = Path(db.DB_PATH).parent / 'xchina_screenshots'
    path = cache_path(directory, work['url'])
    cached = read_cached_cover(path)
    if cached:
        return cached
    if not _slots.acquire(timeout=5):
        raise XChinaError('截屏加载繁忙，请稍后重试', retryable=True, code='busy')
    try:
        with cover_request_lock(directory, work['url']):
            cached = read_cached_cover(path)
            if cached:
                return cached
            from app import xchina_health as health
            def fetch_image():
                token = health.begin_work(work_id, probe=probe)
                try:
                    soup = fetch_page(endpoint_url(), work['url'])
                    from app.xchina_preview import preview_source
                    vtt = preview_source(soup, work_id)
                    if vtt:
                        image = _player_preview(vtt, work_id)
                    else:
                        source = _screenshot_source(soup, work_id)
                        health.reserve_download(work_id)
                        image = _download_image(source)
                    write_cached_cover(path, image)
                    prune_cover_cache(directory, force=True, max_bytes=MAX_CACHE_BYTES)
                except XChinaError as exc:
                    health.end_work(work_id, token, exc)
                    raise
                except Exception:
                    health.end_work(work_id, token, XChinaError('本地截图处理失败', code='busy'))
                    raise
                health.end_work(work_id, token)
                return image
            return health.guarded('screenshots', fetch_image)
    finally:
        _slots.release()
