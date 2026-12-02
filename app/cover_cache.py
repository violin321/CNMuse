"""Bounded, atomic JPEG cache for allowlisted remote covers."""
from __future__ import annotations

from contextlib import contextmanager

import hashlib
import os
import tempfile
import threading
import time
from pathlib import Path

MAX_CACHE_BYTES = 512 * 1024 * 1024
SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
_SWEEP_LOCK = threading.Lock()
_last_sweep = 0.0
_REQUEST_LOCKS_GUARD = threading.Lock()
_REQUEST_LOCKS: dict[str, list] = {}
VARIANT_VERSION = "v1"
COVER_VARIANTS = {"avatar": 384, "card": 960}


def cache_path(directory: str | Path, url: str) -> Path:
    return Path(directory) / (hashlib.sha256(url.encode("utf-8")).hexdigest() + ".jpg")



def variant_cache_path(directory: str | Path, url: str, size: str = "original") -> Path:
    original = cache_path(directory, url)
    if size == "original":
        return original
    if size not in COVER_VARIANTS:
        raise ValueError("未知封面尺寸")
    return original.with_name(f"{original.stem}.{size}-{VARIANT_VERSION}.jpg")


def invalidate_cover_variants(directory: str | Path, url: str) -> None:
    for size in COVER_VARIANTS:
        variant_cache_path(directory, url, size).unlink(missing_ok=True)


@contextmanager
def cover_request_lock(directory: str | Path, url: str):
    """Coalesce one URL's cold loads/refreshes without retaining idle locks."""
    key = str(cache_path(directory, url).absolute())
    with _REQUEST_LOCKS_GUARD:
        entry = _REQUEST_LOCKS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _REQUEST_LOCKS_GUARD:
            entry[1] -= 1
            if not entry[1]:
                del _REQUEST_LOCKS[key]


def _is_jpeg(data: bytes) -> bool:
    return len(data) >= 4 and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")


def read_cached_cover(path: Path) -> bytes | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    if not _is_jpeg(data):
        # A concurrent writer may replace this path; leave deletion to the
        # replacement write or the scheduled sweep.
        return None
    try:
        os.utime(path, None)  # access recency for capacity-based eviction
    except OSError:
        pass
    return data


def write_cached_cover(path: Path, data: bytes) -> None:
    if not _is_jpeg(data):
        raise ValueError("缓存内容不是有效 JPEG")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".cover-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)  # readers see either old or complete new bytes
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _prune(directory: Path, max_bytes: int) -> int:
    entries: list[tuple[float, Path, int]] = []
    total = 0
    for path in directory.glob("*.jpg"):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if stat.st_size < 4:
            path.unlink(missing_ok=True)
            continue
        total += stat.st_size
        entries.append((stat.st_mtime, path, stat.st_size))
    removed = 0
    for _, path, size in sorted(entries):
        if total <= max_bytes:
            break
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        else:
            total -= size
            removed += 1
    return removed


def prune_cover_cache(directory: str | Path, *, force: bool = False,
                      max_bytes: int = MAX_CACHE_BYTES) -> int:
    """Sweep daily on requests, and immediately after a new cache write."""
    global _last_sweep
    now = time.monotonic()
    if not force and now - _last_sweep < SWEEP_INTERVAL_SECONDS:
        return 0
    with _SWEEP_LOCK:
        now = time.monotonic()
        if not force and now - _last_sweep < SWEEP_INTERVAL_SECONDS:
            return 0
        removed = _prune(Path(directory), max_bytes)
        _last_sweep = now
        return removed
