"""Resolve source observations without inventing actor or studio identities.

Cache entries bind a validated main-work observation to the actual video row.
Attribution is re-resolved against current taxonomy on every cache load; existing
video relationships and cached names are never evidence for source attribution.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from urllib.parse import urlsplit, urlunsplit

from app.actor_identity import resolve_source_actor
from app.source_parser import (PARSER_VERSION, SourceParseError, validate_archive_url,
                               validate_detail_url)
from app.source_identity import normalize_detail_slug

_TERM_WARNINGS = {'unknown_actor_tag', 'unverified_actor_term', 'actor_term_conflict',
                  'unknown_studio_term', 'studio_term_conflict'}


def init_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS source_detail_cache (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        parser_version TEXT NOT NULL, observed_at TEXT NOT NULL,
        detail_url TEXT NOT NULL, detail_json TEXT NOT NULL
    )''')


def _source_policy(conn, base_url=None, aliases=None):
    values = {}
    if base_url is None or aliases is None:
        # Isolated consumers may intentionally provide only taxonomy tables.
        try:
            values = dict(conn.execute("SELECT key,value FROM system_settings WHERE key IN ('base_url','source_url_aliases')"))
        except sqlite3.OperationalError as error:
            if 'no such table' not in str(error):
                raise
    return (str(base_url or values.get('base_url') or 'https://madouqu.com').rstrip('/'),
            aliases if aliases is not None else values.get('source_url_aliases', 'madouqu.com,www.madouqu.com'))


def _archive_url(value, base_url, aliases):
    try:
        parsed = validate_archive_url(value, base_url=base_url, aliases=aliases)
        return parsed['url'] if parsed['page_number'] == 1 else None
    except (SourceParseError, TypeError, ValueError):
        return None


def _positive_id(value):
    return value if type(value) is int and value > 0 else None


def resolve_detail_terms(conn, parsed, *, base_url=None, aliases=None):
    """Only exact known source names with URL/term evidence form relations.

    Unknown main-article tags remain raw observations. A known display label by
    itself cannot turn an unrecognized source tag into a performer relationship.
    """
    base_url, aliases = _source_policy(conn, base_url, aliases)
    result = dict(parsed)
    warnings = [warning for warning in parsed.get('warnings') or [] if warning not in _TERM_WARNINGS]
    known = [dict(row) for row in conn.execute('SELECT id,name,tag_url,wordpress_tag_id FROM actors')]
    by_url = {}
    by_term = {}
    for actor in known:
        url = _archive_url(actor['tag_url'], base_url, aliases)
        if url:
            by_url.setdefault(url, []).append(actor['id'])
        term_id = _positive_id(actor['wordpress_tag_id'])
        if term_id is not None:
            by_term.setdefault(term_id, []).append(actor['id'])
    page_term_ids = {_positive_id(value) for value in parsed.get('wordpress_tag_ids') or []}
    page_term_ids.discard(None)
    actors = []
    seen_actor_ids = set()
    for tag in parsed.get('raw_actor_tags') or []:
        if not isinstance(tag, dict):
            warnings.append('unknown_actor_tag')
            continue
        name = str(tag.get('name') or '').strip()
        url = _archive_url(tag.get('url'), base_url, aliases)
        if not url:
            warnings.append('actor_term_conflict')
            continue
        try:
            named = resolve_source_actor(conn, name=name) if name else None
        except LookupError:
            named = None
        if not named:
            warnings.append('unknown_actor_tag')
            continue
        linked = by_url.get(url, [])
        raw_term_id = tag.get('wordpress_tag_id')
        term_id = _positive_id(raw_term_id)
        identified = by_term.get(term_id, []) if term_id is not None else []
        if (len(linked) > 1 or (linked and linked != [named['id']]) or
                (raw_term_id is not None and (term_id is None or identified != [named['id']]))):
            warnings.append('actor_term_conflict')
            continue
        named_term_id = _positive_id(named.get('wordpress_tag_id'))
        page_confirms = named_term_id is not None and named_term_id in page_term_ids and by_term.get(named_term_id) == [named['id']]
        if not linked and not identified and not page_confirms:
            warnings.append('unverified_actor_term')
            continue
        if named['id'] not in seen_actor_ids:
            seen_actor_ids.add(named['id'])
            actors.append({'id': named['id'], 'name': named['name']})
    studios = []
    studio_ids = []
    raw_studio_names = list(parsed.get('raw_studio_names', parsed.get('studio_names')) or [])
    for slug in parsed.get('category_slugs') or []:
        rows = conn.execute('SELECT id,name FROM studios WHERE slug=?', (slug,)).fetchall()
        if len(rows) == 1:
            if rows[0]['id'] not in studio_ids:
                studio_ids.append(rows[0]['id'])
                studios.append(rows[0]['name'])
        else:
            warnings.append('unknown_studio_term' if not rows else 'studio_term_conflict')
    for name in raw_studio_names:
        rows = conn.execute('SELECT id,name FROM studios WHERE name=?', (name,)).fetchall()
        if len(rows) == 1:
            if rows[0]['id'] not in studio_ids:
                studio_ids.append(rows[0]['id'])
                studios.append(rows[0]['name'])
        else:
            warnings.append('unknown_studio_term' if not rows else 'studio_term_conflict')
    result.update(actor_names=[a['name'] for a in actors], verified_actor_ids=[a['id'] for a in actors],
                  actor_name=actors[0]['name'] if actors else '', studio_names=studios,
                  verified_studio_ids=studio_ids, raw_studio_names=raw_studio_names,
                  category=studios[0] if studios else '', warnings=list(dict.fromkeys(warnings)))
    return result


def _bound_detail(conn, video_id, detail_url, detail):
    """Validate all cached identity fields against the current video row."""
    if not isinstance(detail, dict) or detail.get('parser_version') != PARSER_VERSION:
        return None
    identity = detail.get('identity')
    if not isinstance(identity, dict) or identity.get('verified') is not True or identity.get('main_article_count') != 1:
        return None
    current = conn.execute('SELECT code,detail_url FROM videos WHERE id=?', (video_id,)).fetchone()
    if not current:
        return None
    base_url, aliases = _source_policy(conn)
    expected = validate_detail_url(current['detail_url'], base_url=base_url, aliases=aliases)
    expected_code = str(current['code'] or '').casefold()
    if not expected_code or expected_code != expected['code'].casefold():
        return None
    if (str(detail.get('code') or '').casefold() != expected_code or
            str(identity.get('code') or '').casefold() != expected_code):
        return None
    # All independently observed URLs must match. Empty canonical is allowed
    # only as an explicit parser observation on a recognized scoped template.
    urls = [detail_url, detail.get('detail_url'), identity.get('requested_url'), identity.get('final_url')]
    canonical = identity.get('canonical_url')
    if canonical:
        urls.append(canonical)
    elif (canonical != '' or 'missing_canonical' not in (detail.get('warnings') or []) or
          identity.get('template') not in {'entry', 'legacy-rule'}):
        return None
    for url in urls:
        if not isinstance(url, str) or not url:
            return None
        validated = validate_detail_url(url, base_url=base_url, aliases=aliases)
        if validated['code'].casefold() != expected_code:
            return None
    if detail.get('post_id') != identity.get('post_id'):
        return None
    for key in ('verified_actor_ids', 'verified_studio_ids'):
        values = detail.get(key)
        if not isinstance(values, list) or any(_positive_id(value) is None for value in values) or len(set(values)) != len(values):
            return None
    return expected['url']


def _current_terms(conn, detail):
    resolved = resolve_detail_terms(conn, detail)
    if any(warning in {'actor_term_conflict', 'studio_term_conflict'} for warning in resolved['warnings']):
        return None
    if (resolved['verified_actor_ids'] != detail['verified_actor_ids'] or
            resolved['verified_studio_ids'] != detail['verified_studio_ids']):
        return None
    return resolved


def save_detail_cache(conn, video_id, detail):
    try:
        canonical_url = _bound_detail(conn, video_id, detail.get('detail_url') if isinstance(detail, dict) else None, detail)
        if not canonical_url:
            return
        resolved = _current_terms(conn, detail)
        if resolved is None:
            return
        observed = {key: value for key, value in resolved.items() if key not in {'body_html', 'byte_muse_data'}}
        conn.execute('''INSERT INTO source_detail_cache(video_id,parser_version,observed_at,detail_url,detail_json)
            VALUES(?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET parser_version=excluded.parser_version,
            observed_at=excluded.observed_at,detail_url=excluded.detail_url,detail_json=excluded.detail_json''',
            (video_id, PARSER_VERSION, datetime.now(timezone.utc).isoformat(), canonical_url,
             json.dumps(observed, ensure_ascii=False)))
    except (SourceParseError, ValueError, TypeError, AttributeError, OverflowError):
        return


def load_detail_cache(conn, video_id, detail_url, *, max_age_hours=24):
    row = conn.execute('SELECT * FROM source_detail_cache WHERE video_id=?', (video_id,)).fetchone()
    if not row or row['parser_version'] != PARSER_VERSION:
        return None
    try:
        observed = datetime.fromisoformat(row['observed_at'])
        now = datetime.now(timezone.utc)
        if observed.tzinfo is None or observed > now + timedelta(minutes=1) or now-observed > timedelta(hours=max_age_hours):
            return None
        detail = json.loads(row['detail_json'])
        canonical_url = _bound_detail(conn, video_id, detail_url, detail)
        if not canonical_url:
            return None
        base_url, aliases = _source_policy(conn)
        stored_url = validate_detail_url(row['detail_url'], base_url=base_url, aliases=aliases)
        if stored_url['url'].casefold() != canonical_url.casefold():
            return None
        return _current_terms(conn, detail)
    except (SourceParseError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def transfer_metadata_matches(video, detail):
    """Check the scalar metadata an automatic transfer will send to CD2/NFO.

    ``detail`` must be the current result of ``load_detail_cache``: that lookup
    owns URL host policy, age, video binding and current taxonomy resolution.
    This additional pure check prevents a valid observation from authorizing a
    transfer whose persisted fields still contain different legacy metadata.
    It does not authorize a manual record or compare resource links; existing
    resource reservations remain responsible for the selected link/generation.
    """
    try:
        video = dict(video)
        if not isinstance(detail, dict) or detail.get('parser_version') != PARSER_VERSION:
            return False
        if str(video.get('source') or '').strip().casefold() == 'manual':
            return False
        identity = detail.get('identity')
        if not isinstance(identity, dict) or identity.get('verified') is not True:
            return False
        code = normalize_detail_slug(detail.get('code'))
        if (normalize_detail_slug(video.get('code')) != code or
                normalize_detail_slug(identity.get('code')) != code):
            return False
        # Domain aliases have already passed the cache's configured URL policy.
        # Per-URL origins below check URL grammar only, not host trust. The
        # cache remains the owner of allowed source hosts and aliases.
        for value in (video.get('detail_url'), detail.get('detail_url')):
            if not isinstance(value, str):
                return False
            parsed_url = urlsplit(value)
            if (parsed_url.scheme not in {'http', 'https'} or not parsed_url.hostname or
                    parsed_url.query or parsed_url.fragment):
                return False
            origin = urlunsplit((parsed_url.scheme, parsed_url.netloc, '', '', ''))
            validated = validate_detail_url(value, base_url=origin)
            if normalize_detail_slug(validated['code']) != code:
                return False

        def valid_ids(values, *, nonempty=False):
            return (isinstance(values, list) and (bool(values) or not nonempty) and
                    all(_positive_id(value) is not None for value in values) and
                    len(set(values)) == len(values))

        actor_ids = detail.get('verified_actor_ids')
        actor_names = detail.get('actor_names')
        if (not valid_ids(actor_ids, nonempty=True) or not isinstance(actor_names, list) or
                len(actor_names) != len(actor_ids) or
                any(not isinstance(name, str) or not name.strip() for name in actor_names) or
                detail.get('actor_name') != actor_names[0]):
            return False
        studio_ids = detail.get('verified_studio_ids')
        studio_names = detail.get('studio_names')
        if (not valid_ids(studio_ids) or not isinstance(studio_names, list) or
                len(studio_names) != len(studio_ids) or
                any(not isinstance(name, str) or not name.strip() for name in studio_names)):
            return False
        category = detail.get('category') or ''
        if category != (studio_names[0] if studio_names else ''):
            return False
        # Match the values actually passed by the transfer callers (nullable
        # cover/date/category fields are sent as the empty string).
        for key in ('title', 'actor_name', 'category', 'publish_time', 'cover_url'):
            current_value = video.get(key) or ''
            observed_value = detail.get(key) or ''
            if (not isinstance(current_value, str) or not isinstance(observed_value, str) or
                    current_value != observed_value):
                return False
        return bool(str(detail.get('title') or '').strip())
    except (TypeError, ValueError, AttributeError):
        return False
