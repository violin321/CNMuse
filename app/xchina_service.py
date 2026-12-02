"""Manual external metadata and page-sized, durable auxiliary inventory jobs."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

from app import database as db
from app import xchina_health as health
from app import xchina_adapter as v2
from app.cover_cache import read_cached_cover, write_cached_cover, prune_cover_cache
from app.xchina_matching import (
    TitleIndex, title_fingerprint, version_key, public_video,
)
from app.xchina_client import (
    XChinaError, endpoint_url, fetch_page, fetch_avatar, listing_url,
    normalize_code, parse_listing, parse_profile, probe_urls,
)


def _now():
    return datetime.now().isoformat()


def _enqueue(conn, kind, payload, key, *, max_attempts=1):
    existing = conn.execute("SELECT id FROM background_jobs WHERE dedupe_key=? AND status IN ('queued','running')", (key,)).fetchone()
    if existing:
        return {'job_id': existing['id'], 'duplicate': True}
    now = _now()
    row = conn.execute("""INSERT INTO background_jobs(job_type,payload,dedupe_key,max_attempts,created_at,updated_at)
        VALUES(?,?,?,?,?,?)""", (kind, json.dumps(payload, ensure_ascii=False), key, max(1, min(int(max_attempts), 5)), now, now))
    return {'job_id': row.lastrowid, 'duplicate': False}


def _actor(conn, actor_id):
    row = conn.execute('SELECT id,name,xchina_url FROM actors WHERE id=?', (actor_id,)).fetchone()
    if not row:
        raise LookupError('艺人档案不存在')
    if not row['xchina_url']:
        raise ValueError('请先人工确认并关联 xChina 艺人资料链接')
    probe_urls(row['xchina_url'])
    return row


def _active(conn, job_id):
    return bool(conn.execute("SELECT 1 FROM background_jobs WHERE id=? AND status IN ('queued','running')", (job_id,)).fetchone())


def queue_profile_refresh(conn, actor_id: int, *, select_external_avatar: bool = False) -> dict:
    """Enqueue in the caller's transaction, so saving a link and queuing are atomic."""
    actor = _actor(conn, actor_id)
    payload = {'actor_id': actor_id, 'source_url': actor['xchina_url'], 'name': actor['name']}
    key = f"xchina_profile:{actor_id}:" + hashlib.sha256(actor['xchina_url'].encode()).hexdigest()[:16]
    job = _enqueue(conn, 'xchina_profile', payload, key)
    # Save-and-refresh requests a default portrait after a valid image is cached.
    # Keep this intent on the profile (not the worker's payload snapshot), so a
    # deduplicated running job sees it, and a later manual choice can cancel it.
    conn.execute('''INSERT INTO actor_external_profiles(actor_id,source_url,job_id,avatar_auto_select)
        VALUES(?,?,?,?) ON CONFLICT(actor_id) DO UPDATE SET job_id=excluded.job_id,error=NULL,
        avatar_auto_select=CASE WHEN excluded.avatar_auto_select=1 THEN 1
            ELSE actor_external_profiles.avatar_auto_select END''',
        (actor_id, actor['xchina_url'], job['job_id'], int(select_external_avatar)))
    return job


def queue_external(actor_id: int, action: str) -> dict:
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        actor = _actor(conn, actor_id)
        payload = {'actor_id': actor_id, 'source_url': actor['xchina_url'], 'name': actor['name']}
        if action == 'profile':
            job = queue_profile_refresh(conn, actor_id)
        elif action == 'scan':
            scan = conn.execute('SELECT * FROM actor_external_scans WHERE actor_id=? ORDER BY created_at DESC LIMIT 1', (actor_id,)).fetchone()
            if scan and scan['source_url'] == actor['xchina_url'] and scan['status'] in ('queued', 'running') and _active(conn, scan['job_id']):
                return {'success': True, 'job_id': scan['job_id'], 'scan_id': scan['id'], 'duplicate': True}
            scan_id = uuid.uuid4().hex
            payload.update(scan_id=scan_id, page=1)
            job = _enqueue(conn, 'xchina_scan_page', payload, f'xchina_scan:{scan_id}:1')
            conn.execute('''INSERT INTO actor_external_scans(id,actor_id,source_url,job_id,created_at)
                VALUES(?,?,?,?,?)''', (scan_id, actor_id, actor['xchina_url'], job['job_id'], _now()))
            # Keep two attempts AND the richest known-good snapshot. Failed or
            # shrunken source pages must never evict historical review evidence.
            conn.execute('''DELETE FROM actor_external_scans WHERE actor_id=? AND id NOT IN
                (SELECT id FROM actor_external_scans WHERE actor_id=? ORDER BY created_at DESC LIMIT 2)
                AND id<>COALESCE((SELECT s.id FROM actor_external_scans s WHERE s.actor_id=?
                    AND s.source_url=? AND s.status IN ('complete','unverified')
                    ORDER BY (SELECT COUNT(*) FROM actor_external_works w WHERE w.scan_id=s.id) DESC,
                    s.created_at DESC,s.id DESC LIMIT 1),'')''', (actor_id, actor_id, actor_id, actor['xchina_url']))
            job['scan_id'] = scan_id
        else:
            raise ValueError('未知外部资料操作')
    return {'success': True, **job}


def _still_linked(conn, payload):
    return bool(conn.execute('SELECT 1 FROM actors WHERE id=? AND xchina_url=?',
                            (payload['actor_id'], payload['source_url'])).fetchone())


def avatar_directory() -> Path:
    # Resolve against the active DB, including isolated preview/test databases.
    return Path(db.DB_PATH).parent / 'xchina_avatars'


def avatar_path(filename: str) -> Path | None:
    if not re.fullmatch(r'[a-f0-9]{64}\.jpg', filename or ''):
        return None
    return avatar_directory() / filename


def cached_avatar_url(actor_id: int, filename: str) -> str | None:
    path = avatar_path(filename)
    if not path or not path.is_file():
        return None
    return f"/api/actors/{actor_id}/external-avatar?v={filename[:16]}"


def decorate_actor_portraits(conn, actors: list[dict]) -> list[dict]:
    """One batched lookup for every actor surface; never overwrite video covers."""
    if not actors:
        return actors
    ids = [actor['id'] for actor in actors]
    marks = ','.join('?' for _ in ids)
    profiles = {row['actor_id']: row for row in conn.execute(f"""SELECT p.actor_id,
        p.avatar_file, p.avatar_selected FROM actor_external_profiles p
        JOIN actors a ON a.id=p.actor_id AND a.xchina_url=p.source_url
        WHERE p.actor_id IN ({marks})""", ids)}
    for actor in actors:
        profile = profiles.get(actor['id'])
        actor['external_avatar_url'] = cached_avatar_url(actor['id'], profile['avatar_file']) if profile else None
        actor['avatar_selected'] = bool(profile and profile['avatar_selected'])
    return actors


def refresh_profile(payload: dict) -> dict:
    with db.get_db() as conn:
        if not _still_linked(conn, payload):
            return {'skipped': True}
    try:
        profile = health.guarded('metadata', lambda: parse_profile(fetch_page(endpoint_url(), payload['source_url']), payload['source_url']))
        avatar_file, warning = None, None
        if profile['avatar_source_url']:
            try:
                image = fetch_avatar(profile['avatar_source_url'])
                avatar_file = hashlib.sha256(image).hexdigest() + '.jpg'
                write_cached_cover(avatar_path(avatar_file), image)
                prune_cover_cache(avatar_directory(), force=True, max_bytes=64 * 1024 * 1024)
            except XChinaError as exc:
                warning = str(exc)
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not _still_linked(conn, payload):
                return {'skipped': True}
            old_profile = conn.execute('SELECT profile_json FROM actor_external_profiles WHERE actor_id=? AND source_url=?',(payload['actor_id'],payload['source_url'])).fetchone()
            if old_profile:
                previous = json.loads(old_profile[0])
                retained = []
                for field in ('description','tags'):
                    if not profile.get(field) and previous.get(field):
                        profile[field] = previous[field]; retained.append(field)
                if retained: profile['retained_fields'] = retained
            # Evaluate the latest user choice atomically. No image / failed image
            # must not switch away from a usable portrait or create a broken one.
            conn.execute('''UPDATE actor_external_profiles SET profile_json=?,avatar_file=COALESCE(?,avatar_file),
                avatar_selected=CASE WHEN avatar_auto_select=1 AND ? IS NOT NULL THEN 1 ELSE avatar_selected END,
                avatar_auto_select=CASE WHEN ? IS NULL THEN 0 ELSE avatar_auto_select END,
                updated_at=?,error=? WHERE actor_id=? AND source_url=?''',
                (json.dumps(profile, ensure_ascii=False), avatar_file, avatar_file, warning,
                 _now(), warning, payload['actor_id'], payload['source_url']))
        return {'updated': 1, 'review_required': True}
    except XChinaError as exc:
        with db.get_db() as conn:
            conn.execute('UPDATE actor_external_profiles SET error=? WHERE actor_id=? AND source_url=?',
                         (str(exc), payload['actor_id'], payload['source_url']))
        raise



def _auto_confirm_scan_matches(conn, scan_id: str) -> int:
    """Persist only unique, high-confidence title matches for this snapshot.

    Source numbers are deliberately ignored. A title score of 0.80 is enough
    only when exactly one candidate reaches the threshold; ambiguous titles,
    collections, and multi-part variants remain available for manual review.
    """
    scan = conn.execute('SELECT actor_id,source_url FROM actor_external_scans WHERE id=?', (scan_id,)).fetchone()
    if not scan:
        return 0
    actor = conn.execute('SELECT id,name,xchina_url,xchina_aliases FROM actors WHERE id=?', (scan['actor_id'],)).fetchone()
    if not actor or actor['xchina_url'] != scan['source_url']:
        return 0
    index, decisions = _match_context(conn, actor)
    works = conn.execute('SELECT url,title,code FROM actor_external_works WHERE scan_id=? ORDER BY rowid', (scan_id,)).fetchall()
    confirmed_count = 0
    now = _now()
    for row in works:
        work = dict(row)
        rows = decisions.get(work['url'], [])
        valid = [item for item in rows if _valid_decision(item, work, index)]
        if any(item['decision'] == 'confirmed' for item in valid):
            continue
        rejected = {item['video_id'] for item in valid if item['decision'] == 'rejected'}
        candidates = index.high_confidence_candidates(work, rejected)
        if len(candidates) != 1:
            continue
        candidate = candidates[0]
        video = index.videos[candidate['id']]
        versions = version_key(work['title'])
        if video.get('media_type') == 'collection' or '合集' in versions:
            continue
        # Do not let two source rows silently claim the same local item.
        duplicate = conn.execute('''SELECT 1 FROM actor_external_matches
            WHERE actor_id=? AND source_url=? AND video_id=? AND decision='confirmed' AND work_url<>? LIMIT 1''',
            (actor['id'], actor['xchina_url'], video['id'], work['url'])).fetchone()
        if duplicate:
            continue
        conn.execute('''INSERT INTO actor_external_matches
            (actor_id,source_url,work_url,video_id,decision,external_fingerprint,local_fingerprint,local_code,local_media_type,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
            (actor['id'], actor['xchina_url'], work['url'], video['id'], 'confirmed',
             title_fingerprint(work['title']), title_fingerprint(video['title']),
             normalize_code(video['code']) or video['code'], video.get('media_type') or '', now))
        work_id_match = re.fullmatch(r'https://xchina\.co/video/id-([a-zA-Z0-9]{1,48})\.html', work['url'])
        if work_id_match:
            work_id = work_id_match.group(1)
            _enqueue(conn, 'xchina_screenshot', {
                'actor_id': actor['id'], 'work_id': work_id, 'work_url': work['url'],
                'source_url': actor['xchina_url'], 'video_id': video['id'],
            }, f"xchina_screenshot:{actor['id']}:"
               f"{hashlib.sha256(work['url'].encode()).hexdigest()[:16]}", max_attempts=3)
        confirmed_count += 1
    return confirmed_count

def scan_page(payload: dict) -> dict:
    scan_id, page = payload['scan_id'], int(payload['page'])
    with db.get_db() as conn:
        scan = conn.execute('SELECT * FROM actor_external_scans WHERE id=?', (scan_id,)).fetchone()
        if (not scan or not _still_linked(conn, payload) or scan['status'] in ('complete', 'unverified')
                or scan['pages_scanned'] >= page):
            return {'skipped': True}
        latest = conn.execute('SELECT id FROM actor_external_scans WHERE actor_id=? ORDER BY created_at DESC LIMIT 1', (payload['actor_id'],)).fetchone()
        if latest['id'] != scan_id:
            return {'skipped': True}
        conn.execute("UPDATE actor_external_scans SET status='running',error=NULL WHERE id=?", (scan_id,))
    try:
        def read_listing():
            soup = fetch_page(endpoint_url(), payload.get('page_url') or listing_url(payload['source_url'], page))
            name = None
            if v2.is_v2(soup, 'listing'):
                # Numeric person routes cannot be derived from hex model IDs.
                # Verify the authoritative same-ID profile before accepting the redirect.
                name = parse_profile(fetch_page(endpoint_url(), payload['source_url']), payload['source_url'])['name']
            return parse_listing(soup, payload['source_url'], page, name)
        parsed = health.guarded('metadata', read_listing)
        fingerprint = hashlib.sha256('\n'.join(sorted(work['url'] for work in parsed['works'])).encode()).hexdigest()
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            scan = conn.execute('SELECT * FROM actor_external_scans WHERE id=?', (scan_id,)).fetchone()
            latest = conn.execute('SELECT id FROM actor_external_scans WHERE actor_id=? ORDER BY created_at DESC LIMIT 1', (payload['actor_id'],)).fetchone()
            if not scan or not latest or latest['id'] != scan_id or not _still_linked(conn, payload):
                return {'skipped': True}
            if scan['pages_scanned'] != page - 1:
                raise XChinaError('分页进度不连续，请重新执行完整核查')
            if parsed['pagination_confirmed'] and scan['total_pages'] is not None and scan['total_pages'] != parsed['total_pages']:
                raise XChinaError('扫描期间源站分页发生变化，请重新执行完整核查')
            if conn.execute('SELECT 1 FROM actor_external_pages WHERE scan_id=? AND fingerprint=?', (scan_id, fingerprint)).fetchone():
                raise XChinaError('源站返回了重复分页，本次核查未完成')
            for work in parsed['works']:
                if conn.execute('SELECT 1 FROM actor_external_works WHERE scan_id=? AND url=?', (scan_id, work['url'])).fetchone():
                    raise XChinaError('作品跨页重复，源站列表可能变化，请重新核查')
                conn.execute('INSERT INTO actor_external_works(scan_id,url,title,code) VALUES(?,?,?,?)',
                             (scan_id, work['url'], work['title'], work['code']))
            previous = effective_scan(conn, payload['actor_id'], payload['source_url'], exclude=scan_id)
            current_count = conn.execute('SELECT COUNT(*) FROM actor_external_works WHERE scan_id=?',(scan_id,)).fetchone()[0]
            previous_count = conn.execute('SELECT COUNT(*) FROM actor_external_works WHERE scan_id=?',(previous['id'],)).fetchone()[0] if previous else 0
            shrunken = previous_count > current_count and parsed.get('layout') == 'v2'
            auto_confirmed = 0 if shrunken else _auto_confirm_scan_matches(conn, scan_id)
            conn.execute('INSERT INTO actor_external_pages(scan_id,page,fingerprint) VALUES(?,?,?)', (scan_id, page, fingerprint))
            pagination_confirmed = parsed['pagination_confirmed']
            complete = pagination_confirmed and page == parsed['total_pages'] and not shrunken
            next_job = scan['job_id']
            if pagination_confirmed and not complete and not shrunken:
                next_payload = {**payload, 'page': page + 1}
                if parsed.get('next_url'): next_payload['page_url'] = parsed['next_url']
                next_job = _enqueue(conn, 'xchina_scan_page', next_payload, f'xchina_scan:{scan_id}:{page + 1}')['job_id']
            status = 'unverified' if shrunken else 'complete' if complete else 'running' if pagination_confirmed else 'unverified'
            warning = f'新版来源仅返回 {current_count} 部，少于历史 {previous_count} 部；保留历史结果，不据此删除作品或对应关系。' if shrunken else None if pagination_confirmed else '源站未提供分页栏；已保留当前读取的作品，完整性未确认，不代表全部作品。'
            conn.execute('''UPDATE actor_external_scans SET pages_scanned=?,total_pages=?,status=?,job_id=?,finished_at=?,error=?
                WHERE id=?''', (page, parsed['total_pages'] or scan['total_pages'], status, next_job,
                                _now() if complete or not pagination_confirmed else None, warning, scan_id))
        return {'pages_scanned': page, 'listed_count': len(parsed['works']), 'complete': complete,
                'pagination_confirmed': pagination_confirmed, 'auto_confirmed': auto_confirmed}
    except XChinaError as exc:
        with db.get_db() as conn:
            conn.execute("UPDATE actor_external_scans SET status='incomplete',error=?,finished_at=? WHERE id=?", (str(exc), _now(), scan_id))
        raise


class ReviewConflict(ValueError):
    """The association, snapshot, candidate, or a human decision has changed."""


def _match_context(conn, actor):
    from app.actor_identity import group_members, group_video_ids, source_actor_names
    members = group_members(conn,actor['id'])
    video_ids = group_video_ids(conn,actor['id'])
    videos = [dict(row) for row in conn.execute("""SELECT v.id,v.code,v.title,v.media_type,v.in_emby,v.cover_url FROM videos v
        WHERE v.id IN (SELECT value FROM json_each(?))""",(json.dumps(video_ids),))]
    aliases = list(dict.fromkeys([name for member in members
        for name in [*source_actor_names(conn,member['id']),*json.loads(member.get('xchina_aliases') or '[]')]]))
    profile = conn.execute('SELECT profile_json FROM actor_external_profiles WHERE actor_id=? AND source_url=?',
                           (actor['id'], actor['xchina_url'])).fetchone()
    if profile:
        name = json.loads(profile['profile_json']).get('name')
        if name:
            aliases.append(name)
    decisions = {}
    for row in conn.execute('SELECT * FROM actor_external_matches WHERE actor_id=? AND source_url=?',
                            (actor['id'], actor['xchina_url'])):
        decisions.setdefault(row['work_url'], []).append(dict(row))
    return TitleIndex(videos, tuple(aliases)), decisions


def _valid_decision(decision, work, index):
    video = index.videos.get(decision['video_id'])
    # Codes are source metadata only. A title edit, media-type change, or actor
    # relink still invalidates the decision; a changed/unreliable code does not.
    return bool(video
                and decision['external_fingerprint'] == title_fingerprint(work['title'])
                and decision['local_fingerprint'] == title_fingerprint(video['title'])
                and decision['local_media_type'] == (video.get('media_type') or '')
                and version_key(work['title']) == version_key(video['title'], video.get('media_type', '')))


def _review_token(scan, work, video, decision=None):
    # Bind the button to exactly the titles/version and decision the user saw.
    # Source/local numbers are intentionally not part of matching or staleness.
    values = [scan['id'], scan['source_url'], scan['actor_id'], work['url'],
              title_fingerprint(work['title']), video['id'],
              title_fingerprint(video['title']), video.get('media_type'),
              decision['decision'] if decision else '', decision['updated_at'] if decision else '']
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _resolve_work(work, scan, context):
    index, decisions = context
    rows = decisions.get(work['url'], [])
    valid = [row for row in rows if _valid_decision(row, work, index)]
    confirmed = next((row for row in valid if row['decision'] == 'confirmed'), None)
    rejected = [row for row in valid if row['decision'] == 'rejected']
    work.update(candidates=[], rejected_candidates=[], local_video=None,
                review_notice='作品标题或归属已变化，原人工决定不再沿用，请重新核对。' if len(valid) < len(rows) else '')
    if confirmed:
        video = index.videos[confirmed['video_id']]
        work.update(match_status='confirmed', local_video={**public_video(video),
                    'review_token': _review_token(scan, work, video, confirmed)})
    else:
        candidates = index.candidates(work, {row['video_id'] for row in rejected})
        for candidate in candidates:
            candidate['review_token'] = _review_token(scan, work, index.videos[candidate['id']])
        work.update(match_status='title_candidate' if candidates else 'unmatched', candidates=candidates)
        if not candidates:
            work['unmatched_reason'] = '当前艺人片库内未找到足够可靠的标题候选；不代表一定缺片。'
    for row in rejected:
        video = index.videos[row['video_id']]
        work['rejected_candidates'].append({**public_video(video), 'review_token': _review_token(scan, work, video, row)})
    video = work['local_video']
    work.update(local_code=video['code'] if video else None, in_emby=video['in_emby'] if video else False)
    return work


def review_match(actor_id: int, scan_id: str, work_url: str, video_id: int, action: str, review_token: str):
    """Record a correspondence decision and prefetch confirmed-work screenshots.

    The confirmation still never changes media-library or transfer state. The
    screenshot prefetch is a separate durable job committed in the same
    transaction, so a successful confirmation cannot silently lose its cache
    request between the decision write and queue insertion.
    """
    if action not in ('confirm', 'reject', 'undo'):
        raise ValueError('未知核对操作')
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        actor = conn.execute('SELECT id,name,xchina_url,xchina_aliases FROM actors WHERE id=?', (actor_id,)).fetchone()
        if not actor:
            raise LookupError('艺人档案不存在')
        scan = conn.execute('SELECT * FROM actor_external_scans WHERE actor_id=? AND source_url=? ORDER BY created_at DESC LIMIT 1',
                            (actor_id, actor['xchina_url'])).fetchone()
        if not scan or scan['id'] != scan_id:
            raise ReviewConflict('关联或核查快照已更新，请刷新结果后再操作')
        work = conn.execute('SELECT url,title,code FROM actor_external_works WHERE scan_id=? AND url=?', (scan_id, work_url)).fetchone()
        if not work:
            raise ReviewConflict('此作品不在当前核查结果中，请刷新结果')
        work = dict(work)
        context = _match_context(conn, actor)
        index, decisions = context
        video = index.videos.get(video_id)
        if not video:
            raise ReviewConflict('此影片已删除或不属于当前艺人，不能建立对应关系')
        rows = decisions.get(work_url, [])
        valid = [row for row in rows if _valid_decision(row, work, index)]
        current = next((row for row in valid if row['video_id'] == video_id), None)
        desired = {'confirm': 'confirmed', 'reject': 'rejected'}.get(action)
        # Repeating the same action is a no-op. All mutations still require a fresh token.
        if current and current['decision'] == desired:
            return {'success': True, 'duplicate': True, 'action': action}
        if action == 'undo' and not any(row['video_id'] == video_id for row in rows):
            return {'success': True, 'duplicate': True, 'action': action}
        if review_token != _review_token(scan, work, video, current):
            raise ReviewConflict('作品资料或人工决定已变化，请刷新后重新核对')
        if action == 'undo':
            conn.execute('DELETE FROM actor_external_matches WHERE actor_id=? AND source_url=? AND work_url=? AND video_id=?',
                         (actor_id, actor['xchina_url'], work_url, video_id))
        else:
            if current:
                raise ReviewConflict('此候选已有人工决定，请先撤销再重新选择')
            if any(row['decision'] == 'confirmed' for row in valid):
                raise ReviewConflict('此作品已有人工确认，请先撤销原对应关系')
            # Candidate eligibility is computed server-side, never trusted from the client.
            if video_id not in {item['id'] for item in index.candidates(work, {row['video_id'] for row in valid if row['decision'] == 'rejected'})}:
                raise ReviewConflict('此影片已不在当前标题候选中，请刷新结果重新核对')
            # Retire obsolete decisions only for this work, inside the same transaction.
            for row in rows:
                if row not in valid:
                    conn.execute('DELETE FROM actor_external_matches WHERE actor_id=? AND source_url=? AND work_url=? AND video_id=?',
                                 (actor_id, actor['xchina_url'], work_url, row['video_id']))
            conn.execute('''INSERT INTO actor_external_matches
                (actor_id,source_url,work_url,video_id,decision,external_fingerprint,local_fingerprint,local_code,local_media_type,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (actor_id, actor['xchina_url'], work_url, video_id, desired, title_fingerprint(work['title']),
                 title_fingerprint(video['title']), normalize_code(video['code']) or video['code'], video.get('media_type') or '', _now()))
            screenshot_job = None
            if action == 'confirm':
                # actor_external_works URLs are canonicalized by the xChina
                # parser. Keep the prefetch fail-closed if an old row contains
                # an unexpected URL; the correspondence itself remains valid.
                work_id_match = re.fullmatch(
                    r'https://xchina\.co/video/id-([a-zA-Z0-9]{1,48})\.html', work_url
                )
                if work_id_match:
                    work_id = work_id_match.group(1)
                    screenshot_job = _enqueue(
                        conn,
                        'xchina_screenshot',
                        {
                            'actor_id': actor_id,
                            'work_id': work_id,
                            'work_url': work_url,
                            'source_url': actor['xchina_url'],
                            'video_id': video_id,
                        },
                        f"xchina_screenshot:{actor_id}:"
                        f"{hashlib.sha256(work_url.encode()).hexdigest()[:16]}",
                        max_attempts=3,
                    )
    result = {'success': True, 'duplicate': False, 'action': action}
    if action == 'confirm' and screenshot_job:
        result['screenshot_job'] = screenshot_job
    return result


def effective_scan(conn, actor_id, source_url, exclude=''):
    return conn.execute("""SELECT s.* FROM actor_external_scans s
        WHERE s.actor_id=? AND s.source_url=? AND s.id<>? AND s.status IN ('complete','unverified')
        AND EXISTS(SELECT 1 FROM actor_external_works w WHERE w.scan_id=s.id)
        ORDER BY (SELECT COUNT(*) FROM actor_external_works w WHERE w.scan_id=s.id) DESC,
                 s.created_at DESC,s.id DESC LIMIT 1""",(actor_id,source_url,exclude)).fetchone()


def external_state(actor_id: int, page: int = 1, filter_by: str = 'review') -> dict:
    with db.get_db() as conn:
        actor = conn.execute('SELECT id,name,xchina_url,xchina_aliases FROM actors WHERE id=?', (actor_id,)).fetchone()
        if not actor:
            raise LookupError('艺人档案不存在')
        profile = conn.execute('SELECT * FROM actor_external_profiles WHERE actor_id=? AND source_url=?', (actor_id, actor['xchina_url'])).fetchone()
        scan = conn.execute('SELECT * FROM actor_external_scans WHERE actor_id=? AND source_url=? ORDER BY created_at DESC LIMIT 1', (actor_id, actor['xchina_url'])).fetchone()
        profile_result = None
        if profile:
            profile_result = json.loads(profile['profile_json'])
            avatar = cached_avatar_url(actor_id, profile['avatar_file'])
            job = conn.execute('SELECT status,error_message FROM background_jobs WHERE id=?', (profile['job_id'],)).fetchone()
            profile_result.update(source_url=profile['source_url'], updated_at=profile['updated_at'], error=profile['error'], avatar_url=avatar,
                                  avatar_selected=bool(profile['avatar_selected']), avatar_auto_select=bool(profile['avatar_auto_select']),
                                  job_status=job['status'] if job else None)
            if job and job['status'] == 'failed' and not profile_result['error']:
                profile_result['error'] = '资料刷新中断；保留旧资料，请手动重试'
        scan_result, works = None, []
        counts = {'confirmed': 0, 'title_candidate': 0, 'unmatched': 0}
        if scan:
            scan_result = dict(scan)
            if scan['status'] in ('queued', 'running') and not _active(conn, scan['job_id']):
                scan_result.update(status='incomplete', error='核查任务中断，尚未完成；请重新执行完整核查')
            display = effective_scan(conn, actor_id, actor['xchina_url']) or scan
            stale = display['id'] != scan['id']
            context = _match_context(conn, actor)
            for row in conn.execute('SELECT url,title,code FROM actor_external_works WHERE scan_id=? ORDER BY rowid', (display['id'],)):
                work = _resolve_work(dict(row), display, context)
                work['read_only'] = stale
                status = work['match_status']
                counts[status] += 1
                legacy_filter = (filter_by == 'candidate' and status == 'unmatched') or (filter_by == 'unknown' and status in ('title_candidate', 'unmatched'))
                if filter_by == 'all' or (filter_by == 'review' and status in ('title_candidate', 'unmatched')) or filter_by == status or legacy_filter:
                    # Route is authenticated and resolves only the current scan's work.
                    from app.xchina_screenshots import screenshot_reference
                    from urllib.parse import urlsplit
                    match = re.fullmatch(r'/video/id-([a-zA-Z0-9]{1,48})\.html', urlsplit(work['url']).path)
                    if match:
                        work['screenshot'] = screenshot_reference(actor_id, match[1], work['title'], work['url'])
                    works.append(work)
    total = len(works)
    page = min(max(1, page), max(1, (total + 9) // 10))
    counts['review'] = counts['title_candidate'] + counts['unmatched']
    return {'linked': bool(actor['xchina_url']), 'profile': profile_result, 'scan': scan_result,
            'display_scan_id': display['id'] if scan else None,
            'stale': bool(scan and stale), 'last_usable_at': display['finished_at'] if scan else None,
            'counts': counts, 'total': total, 'page': page, 'limit': 10,
            'works': works[(page - 1) * 10:page * 10]}


def select_avatar(actor_id: int, selected: bool):
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        actor = conn.execute('SELECT xchina_url FROM actors WHERE id=?', (actor_id,)).fetchone()
        if not actor:
            raise LookupError('艺人档案不存在')
        profile = conn.execute('SELECT avatar_file FROM actor_external_profiles WHERE actor_id=? AND source_url=?', (actor_id, actor['xchina_url'])).fetchone()
        path = avatar_path(profile['avatar_file']) if profile else None
        if selected and (not path or not path.is_file()):
            raise ValueError('请先刷新资料并成功缓存头像')
        conn.execute('UPDATE actor_external_profiles SET avatar_selected=?,avatar_auto_select=0 WHERE actor_id=?', (int(selected), actor_id))
    return {'success': True, 'avatar_selected': selected, 'avatar_auto_select': False,
            'avatar_url': cached_avatar_url(actor_id, profile['avatar_file']) if profile else None}


def avatar_bytes(actor_id: int) -> bytes | None:
    with db.get_db() as conn:
        row = conn.execute('''SELECT p.avatar_file FROM actor_external_profiles p
            JOIN actors a ON a.id=p.actor_id AND a.xchina_url=p.source_url WHERE p.actor_id=?''', (actor_id,)).fetchone()
    path = avatar_path(row['avatar_file']) if row else None
    return read_cached_cover(path) if path else None
