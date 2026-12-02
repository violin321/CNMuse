"""Synthetic, non-explicit fixtures exercise the real preview/cache path offline."""
import io
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw

from app import database as db
from app import xchina_health as health
from app.cover_cache import cache_path
from app.xchina_client import XChinaError
from app.xchina_preview import (CELL, GAP, LABEL_HEIGHT, MAX_VTT_BYTES,
                               compose_preview, parse_frames, preview_source,
                               select_frames)
from app.xchina_screenshots import screenshot_bytes, work_url
from test_xchina_health import isolated, seed

INDEX = 'https://r2.xchina.download/thumbs/work/thumbs.vtt'
SPRITE = 'https://r2.xchina.download/thumbs/work/sprite_001.webp'
COLORS = ['#e63946', '#f6c945', '#31a66a', '#3288d5', '#9357ce', '#ce7040']


def player(url=INDEX):
    return BeautifulSoup(f'<main><h1>普通测试片段</h1>'
                         f'<div id="video-player" data-vtt="{url}"></div></main>', 'html.parser')


def timestamp(ms):
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}'


def index(*, count=60, separate=False):
    blocks = ['WEBVTT']
    for i in range(count):
        group = min(i * 6 // count, 5)
        source = f'sprite_{group + 1:03d}.webp' if separate else 'sprite_001.webp'
        x = 0 if separate else group * CELL[0]
        blocks.append(f'{timestamp(i * 2000)} --> {timestamp((i + 1) * 2000)}\n'
                      f'{source}#xywh={x},0,{CELL[0]},{CELL[1]}')
    return '\n\n'.join(blocks) + '\n'


def image_bytes(*, color=None):
    image = Image.new('RGB', CELL if color else (CELL[0] * 6, CELL[1]), color or 'white')
    draw = ImageDraw.Draw(image)
    if not color:
        for i, shade in enumerate(COLORS):
            draw.rectangle((i * CELL[0], 0, (i + 1) * CELL[0] - 1, CELL[1] - 1), fill=shade)
    # A crisp black/white edge proves the path never adds a blur filter.
    for i in range(1 if color else 6):
        left = i * CELL[0]
        draw.rectangle((left + 80, 35, left + 109, 95), fill='black')
        draw.rectangle((left + 110, 35, left + 139, 95), fill='white')
    out = io.BytesIO()
    image.save(out, format='WEBP', lossless=True)
    return out.getvalue()


class Reply:
    def __init__(self, data, mime, status=200):
        self.data, self.headers, self.status_code = data, {'Content-Type': mime}, status
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def iter_content(self, _): yield self.data


def test_declared_player_only_and_exact_work_directory():
    assert preview_source(player(), 'work') == INDEX
    assert preview_source(BeautifulSoup('<img src="cover.jpg">', 'html.parser'), 'work') is None
    for url in (INDEX.replace('work', 'other'), INDEX.replace('https:', 'http:'),
                INDEX.replace('r2.xchina.download', 'evil.test'), INDEX + '?', INDEX + '?token=x',
                INDEX + '#x', INDEX.replace('thumbs.vtt', 'thumbsXvtt'),
                INDEX.replace('/thumbs/', '/\nthumbs/')):
        with pytest.raises(XChinaError): preview_source(player(url), 'work')
    soup = player(); soup.main.append(BeautifulSoup('<div id="video-player"></div>', 'html.parser'))
    with pytest.raises(XChinaError): preview_source(soup, 'work')


def test_selection_spans_the_full_index_and_uses_sixth_midpoints():
    frames = select_frames(parse_frames(index(), INDEX, 'work'))
    assert [f.start for f in frames] == [10000, 30000, 50000, 70000, 90000, 110000]
    assert len(frames) == 6
    assert select_frames(parse_frames(index().replace('\n', '\r\n'), INDEX, 'work')) == frames


@pytest.mark.parametrize('reference', [
    '../sprite_001.webp', '//evil.test/sprite_001.webp',
    'https://r2.xchina.download/thumbs/other/sprite_001.webp',
    'https://evil.test/thumbs/work/sprite_001.webp',
    'sprite_001.webp?x=1', 'sprite_001.webp#another',
    '/thumbs/work/sprite_001.webp', 'sprite_%30%30%31.webp',
])
def test_rejects_untrusted_or_normalized_sprite_reference(reference):
    text = index().replace('sprite_001.webp', reference)
    with pytest.raises(XChinaError): parse_frames(text, INDEX, 'work')


def test_rejects_html_bad_timing_oversized_index_and_missing_sampling_intervals():
    bad = [index().replace('WEBVTT', '<html>'), index(count=5),
           index().replace('00:00:02.000', '00:00:99.000'),
           index().replace('00:00:00.000 --> 00:00:02.000', '00:00:02.000 --> 00:00:00.000'),
           'WEBVTT\n\n' + 'x' * MAX_VTT_BYTES]
    for text in bad:
        with pytest.raises(XChinaError): parse_frames(text, INDEX, 'work')
    frames = parse_frames(index(), INDEX, 'work')
    with pytest.raises(XChinaError): select_frames([f for f in frames if f.start != 10000])


def test_actual_composer_builds_six_distinct_unblurred_cells_and_deduplicates():
    frames = select_frames(parse_frames(index(), INDEX, 'work'))
    calls = []
    def load(url):
        calls.append(url); return image_bytes()
    data = compose_preview(frames, load)
    assert calls == [SPRITE]
    with Image.open(io.BytesIO(data)) as result:
        assert result.size == (CELL[0] * 3 + GAP * 4, (CELL[1] + LABEL_HEIGHT) * 2 + GAP * 3)
        for i, shade in enumerate(COLORS):
            left = GAP + i % 3 * (CELL[0] + GAP)
            top = GAP + i // 3 * (CELL[1] + LABEL_HEIGHT + GAP)
            expected = Image.new('RGB', (1, 1), shade).getpixel((0, 0))
            assert max(abs(a - b) for a, b in zip(result.getpixel((left + 30, top + 20)), expected)) < 12
            assert max(result.getpixel((left + 109, top + 60))) < 20
            assert min(result.getpixel((left + 110, top + 60))) > 230


def test_rejects_out_of_bounds_crop_and_non_image_before_producing_contact_sheet():
    text = index().replace('#xywh=0,0,240,135', '#xywh=9999,0,240,135')
    frames = select_frames(parse_frames(text, INDEX, 'work'))
    with pytest.raises(XChinaError): compose_preview(frames, lambda _: image_bytes())
    with pytest.raises(XChinaError): compose_preview(select_frames(parse_frames(index(), INDEX, 'work')), lambda _: b'not an image')


def test_end_to_end_preview_uses_real_decode_and_preserves_cached_authorization(isolated):
    root, _ = isolated; seed()
    def get(url, **options):
        assert options['allow_redirects'] is False
        return Reply(index().encode(), 'text/vtt') if url == INDEX else Reply(image_bytes(), 'image/webp')
    with patch('app.xchina_screenshots.fetch_page', return_value=player()) as fetch, \
         patch('app.xchina_screenshots.requests.get', side_effect=get) as download:
        result = screenshot_bytes(1, 'work')
        assert screenshot_bytes(1, 'work') == result
        assert fetch.call_count == 1 and download.call_count == 2
        assert cache_path(root / 'xchina_preview_sprites', SPRITE).is_file()
        with db.get_db() as conn:
            assert conn.execute('SELECT COUNT(*) FROM xchina_preview_download_attempts').fetchone()[0] == 1
            assert conn.execute('SELECT COUNT(*) FROM xchina_download_attempts').fetchone()[0] == 0
            conn.execute('UPDATE actors SET xchina_url=NULL WHERE id=1')
        assert screenshot_bytes(1, 'work') is None
        with Image.open(io.BytesIO(result)) as image: assert image.width > image.height


def test_six_resources_have_a_shared_durable_budget_and_partial_cache_is_reused(isolated):
    _, clock = isolated; seed()
    failed = [False]
    sprites = []
    def get(url, **_):
        if url == INDEX: return Reply(index(separate=True).encode(), 'text/vtt')
        sprites.append(url)
        if url.endswith('sprite_003.webp') and not failed[0]:
            failed[0] = True
            return Reply(b'', 'image/webp', 523)
        return Reply(image_bytes(color='teal'), 'image/webp')
    with patch('app.xchina_screenshots.fetch_page', return_value=player()), \
         patch('app.xchina_screenshots.requests.get', side_effect=get):
        with pytest.raises(XChinaError): screenshot_bytes(1, 'work')
        assert len(sprites) == 3
        db.init_db(); clock[0] += 301
        # Three successful new sprites use up the remaining budget. The seventh
        # request (the sixth distinct sprite) is never made until quota resets.
        with pytest.raises(XChinaError) as blocked: screenshot_bytes(1, 'work')
        assert blocked.value.code == 'cooldown'
        assert len(sprites) == 6
        assert sprites.count(SPRITE) == 1
        assert not health.work_eligible('work')
        clock[0] += health.WINDOW + 1
        assert screenshot_bytes(1, 'work').startswith(b'\xff\xd8')
        assert len(sprites) == 7  # only the final uncached sprite, not all six again


def test_preview_quota_reservation_is_atomic_and_survives_restart(isolated):
    def reserve(_):
        try: health.reserve_preview_download('work'); return 1
        except XChinaError: return 0
    with ThreadPoolExecutor(max_workers=10) as pool:
        assert sum(pool.map(reserve, range(12))) == 6
    db.init_db()
    with pytest.raises(XChinaError): health.reserve_preview_download('work')
    assert health.status()['policy']['preview_images_per_work'] == 6


@pytest.mark.parametrize('reply', [Reply(b'<html>blocked</html>', 'text/html'),
                                  Reply(b'', 'text/vtt', 302), Reply(b'bad', 'text/vtt'),
                                  Reply(b'x' * (MAX_VTT_BYTES + 1), 'text/vtt')])
def test_bad_index_never_downloads_a_sprite(isolated, reply):
    seed()
    with patch('app.xchina_screenshots.fetch_page', return_value=player()), \
         patch('app.xchina_screenshots.requests.get', return_value=reply) as get:
        with pytest.raises(XChinaError): screenshot_bytes(1, 'work')
        assert get.call_count == 1
        with db.get_db() as conn:
            assert conn.execute('SELECT COUNT(*) FROM xchina_preview_download_attempts').fetchone()[0] == 0
