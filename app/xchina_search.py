"""Interactive, bounded profile search; never joins the transfer job queue."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
from pathlib import Path
import re
from threading import BoundedSemaphore, Lock
from time import monotonic

from app import database as db
from app.cover_cache import read_cached_cover, write_cached_cover, prune_cover_cache
from app.xchina_client import endpoint_url, fetch_avatar, fetch_page, normalize_search_query, parse_search, search_url

CACHE_TTL_SECONDS = 15 * 60
MAX_CACHE_ENTRIES = 128
_cache: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()
_cache_lock = Lock()
_search_slot = Lock()
_avatar_slots = BoundedSemaphore(3)
MAX_AVATAR_CACHE_BYTES = 32 * 1024 * 1024


class SearchBusyError(RuntimeError):
    pass


def _public_result(result: dict) -> dict:
    result = deepcopy(result)
    for candidate in result['candidates']:
        source = candidate.pop('avatar_source_url', None)
        key = hashlib.sha256(source.encode()).hexdigest() if source else None
        candidate['avatar_url'] = f'/api/xchina/search-avatar/{key}.jpg' if key else None
    return result


def search_avatar_bytes(key: str) -> bytes | None:
    """Fetch only images discovered in valid recent results, not arbitrary URLs.

    This is called lazily by a separate authenticated image request. Search text
    never waits for image downloads, and these images never select actor portraits.
    """
    if not re.fullmatch(r'[a-f0-9]{64}', key):
        return None
    directory = Path(db.DB_PATH).parent / 'xchina_search_avatars'
    path = directory / (key + '.jpg')
    data = read_cached_cover(path)
    if data:
        return data
    with _cache_lock:
        now = monotonic()
        source = next((c['avatar_source_url'] for expires, result in _cache.values() if expires > now
                       for c in result['candidates'] if c.get('avatar_source_url')
                       and hashlib.sha256(c['avatar_source_url'].encode()).hexdigest() == key), None)
    if not source:
        return None
    if not _avatar_slots.acquire(timeout=5):
        raise SearchBusyError('候选头像加载繁忙，请稍后重新搜索')
    try:
        data = read_cached_cover(path)  # Another request may have completed while waiting.
        if not data:
            data = fetch_avatar(source)
            write_cached_cover(path, data)
            prune_cover_cache(directory, force=True, max_bytes=MAX_AVATAR_CACHE_BYTES)
        return data
    finally:
        _avatar_slots.release()


def search_profiles(query: str) -> dict:
    query = normalize_search_query(query)
    endpoint = endpoint_url()
    key = (endpoint, query.casefold())
    now = monotonic()
    with _cache_lock:
        for stale in [k for k, (expiry, _) in _cache.items() if expiry <= now]:
            del _cache[stale]
        if key in _cache:
            _cache.move_to_end(key)
            result = deepcopy(_cache[key][1])
            result.update(query=query, cached=True)
            return _public_result(result)
    # Reject overload instead of waiting behind another browser request, holding
    # a DB transaction, or delaying a CD2/publication job. No automatic retries.
    if not _search_slot.acquire(blocking=False):
        raise SearchBusyError('已有资料搜索进行中，请稍后重试；转存任务不受影响')
    try:
        from app.xchina_health import guarded
        result = guarded('metadata', lambda: parse_search(fetch_page(endpoint, search_url(query)), query))
        result['cached'] = False
        with _cache_lock:
            _cache[key] = (monotonic() + CACHE_TTL_SECONDS, deepcopy(result))
            _cache.move_to_end(key)
            while len(_cache) > MAX_CACHE_ENTRIES:
                _cache.popitem(last=False)
        return _public_result(result)
    finally:
        _search_slot.release()
