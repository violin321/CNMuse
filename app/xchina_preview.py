"""Read declared WebVTT previews and compose six native-size, timed frames."""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from urllib.parse import urljoin

from PIL import Image, ImageDraw, UnidentifiedImageError

from app.xchina_client import XChinaError

MAX_VTT_BYTES = 1024 * 1024
MAX_CUES = 20000
FRAME_COUNT = 6
CELL = (240, 135)
GAP = 8
LABEL_HEIGHT = 22


@dataclass(frozen=True)
class Frame:
    start: int  # integer milliseconds, never rounded floating point timestamps
    end: int
    source: str
    box: tuple[int, int, int, int]


def _invalid():
    return XChinaError('播放器预览索引或画面范围无法确认，未生成预览')


def _checked_url(url: str, work_id: str, *, index: bool) -> str:
    name = r'thumbs\.vtt' if index else r'sprite_[0-9]{3,6}\.webp'
    if not re.fullmatch(r'https://r2\.xchina\.download/thumbs/' + re.escape(work_id) + '/' + name, url):
        raise _invalid()
    return url


def preview_source(soup, work_id: str) -> str | None:
    """Only use a URL explicitly declared by this work's player, never guess."""
    players = soup.select('#video-player')
    if not players:
        return None
    if len(players) != 1:
        raise _invalid()
    value = str(players[0].get('data-vtt') or '').strip()
    return _checked_url(value, work_id, index=True) if value else None


def _milliseconds(value: str) -> int:
    match = re.fullmatch(r'(?:(\d{2}):)?([0-5]\d):([0-5]\d)\.(\d{3})', value)
    if not match:
        raise _invalid()
    hours, minutes, seconds, millis = match.groups()
    result = ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)
    if result > 48 * 3600 * 1000:
        raise _invalid()
    return result


def parse_frames(text: str, index_url: str, work_id: str) -> list[Frame]:
    _checked_url(index_url, work_id, index=True)
    if len(text.encode('utf-8')) > MAX_VTT_BYTES:
        raise _invalid()
    blocks = re.split(r'\n[ \t]*\n', text.lstrip('\ufeff').replace('\r\n', '\n').strip())
    if not blocks or not re.fullmatch(r'WEBVTT(?:[ \t][^\n]*)?', blocks[0]):
        raise _invalid()
    frames = []
    for block in blocks[1:]:
        lines = block.strip().splitlines()
        if not lines or re.match(r'^(?:NOTE(?:[ \t]|$)|STYLE$|REGION$)', lines[0]):
            continue
        if '-->' not in lines[0]:
            lines = lines[1:]  # optional WebVTT cue identifier
        if len(lines) != 2 or len(frames) >= MAX_CUES:
            raise _invalid()
        timing = re.fullmatch(r'(\S+)[ \t]+-->[ \t]+(\S+)(?:[ \t]+[^\n]*)?', lines[0])
        image = re.fullmatch(r'([^\s#]+)#xywh=(\d{1,6}),(\d{1,6}),(\d{1,4}),(\d{1,4})', lines[1])
        if not timing or not image:
            raise _invalid()
        start, end = (_milliseconds(value) for value in timing.groups())
        if end <= start or (frames and start < frames[-1].end):
            raise _invalid()
        source, x, y, width, height = image.groups()
        # Accept the site's bare sprite name or its exact absolute HTTPS URL.
        # Do not silently normalize traversal, escapes, queries or protocol-relative paths.
        if not (re.fullmatch(r'sprite_[0-9]{3,6}\.webp', source)
                or source.startswith('https://')):
            raise _invalid()
        source = _checked_url(urljoin(index_url, source), work_id, index=False)
        x, y, width, height = map(int, (x, y, width, height))
        if not (1 <= width <= 2048 and 1 <= height <= 2048):
            raise _invalid()
        frames.append(Frame(start, end, source, (x, y, x + width, y + height)))
    if len(frames) < FRAME_COUNT:
        raise _invalid()
    return frames


def select_frames(frames: list[Frame]) -> list[Frame]:
    """Choose the midpoint of each sixth across the entire indexed duration."""
    if len(frames) < FRAME_COUNT:
        raise _invalid()
    duration = frames[-1].end
    selected = []
    cursor = 0
    for i in range(FRAME_COUNT):
        target = duration * (2 * i + 1) // (2 * FRAME_COUNT)
        while cursor < len(frames) and frames[cursor].end <= target:
            cursor += 1
        if cursor == len(frames) or frames[cursor].start > target:
            raise _invalid()
        selected.append(frames[cursor])
    if len(set(selected)) != FRAME_COUNT:
        raise _invalid()
    return selected


def compose_preview(frames: list[Frame], load_sprite) -> bytes:
    """Decode one sprite at a time, preserve crop detail, and draw a 3x2 grid."""
    if len(frames) != FRAME_COUNT:
        raise _invalid()
    width = CELL[0] * 3 + GAP * 4
    height = (CELL[1] + LABEL_HEIGHT) * 2 + GAP * 3
    canvas = Image.new('RGB', (width, height), '#f1f3f5')
    draw = ImageDraw.Draw(canvas)
    try:
        for source in dict.fromkeys(frame.source for frame in frames):
            with Image.open(io.BytesIO(load_sprite(source))) as sprite:
                if sprite.width * sprite.height > 30_000_000:
                    raise _invalid()
                sprite.load()
                for i, frame in enumerate(frames):
                    if frame.source != source:
                        continue
                    x, y, right, bottom = frame.box
                    if not (0 <= x < right <= sprite.width and 0 <= y < bottom <= sprite.height):
                        raise _invalid()
                    tile = sprite.crop(frame.box).convert('RGB')
                    tile.thumbnail(CELL)  # never enlarge or blur the source cell
                    left = GAP + (i % 3) * (CELL[0] + GAP)
                    top = GAP + (i // 3) * (CELL[1] + LABEL_HEIGHT + GAP)
                    draw.rectangle((left, top, left + CELL[0] - 1, top + CELL[1] - 1), fill='#141820')
                    canvas.paste(tile, (left + (CELL[0] - tile.width) // 2, top + (CELL[1] - tile.height) // 2))
                    stamp = frame.start // 1000
                    label = f'{stamp // 60:02d}:{stamp % 60:02d}'
                    draw.text((left + 6, top + CELL[1] + 4), label, fill='#263445')
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise _invalid() from exc
    output = io.BytesIO()
    canvas.save(output, format='JPEG', quality=95, subsampling=0)
    return output.getvalue()
