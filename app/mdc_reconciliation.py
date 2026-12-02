"""Conservative reconciliation of stale waiting states against MDC's task history.

Reads the external database only; never submits, cleans up, or promotes a film to
success. Fresh negative evidence may expose a failure or identity conflict. Final
success still requires CNMuse's NFO verification and Emby reconciliation.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath

from app import database as db

_WAITING = {'pending', 'ready_for_mdc', 'verification_pending', 'fallback_cleaned'}
# Keep part suffixes: JDSY-280-2 is not automatically the same film as JDSY-280.
_CODE = re.compile(r'(?i)(?<![a-z0-9])([a-z]{1,12})-?(\d{1,8})(-\d{1,3})?(?![a-z0-9-])')


def _codes(value):
    return {m[1].lower() + m[2] + (m[3] or '') for m in _CODE.finditer(str(value or ''))}


def _time(value):
    try:
        return datetime.fromisoformat(str(value)).astimezone().timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _snapshot(conn):
    videos = [dict(r) for r in conn.execute('SELECT * FROM videos')]
    # SQLite's same connection provides a short, consistent read/write snapshot.
    gate = conn.execute('SELECT owner_code FROM mdc_publish_gate WHERE id=1').fetchone()
    active = {str(gate[0]).lower()} if gate and gate[0] else set()
    newest = {}
    for r in conn.execute('SELECT video_code,created_at,updated_at,status FROM download_tasks'):
        code = str(r['video_code'] or '').lower()
        newest[code] = max(newest.get(code, 0), _time(r['created_at']) or 0, _time(r['updated_at']) or 0)
        if r['status'] in {'pending', 'queued', 'running'}:
            active.add(code)
    ids = {v['id']: str(v['code']).lower() for v in videos}
    for r in conn.execute("SELECT payload FROM background_jobs WHERE status IN ('queued','running')"):
        try:
            payload = json.loads(r[0])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        active.add(str(payload.get('code') or payload.get('video_code') or '').lower())
        active.add(ids.get(payload.get('video_id'), ''))
    return videos, active, newest


def _aliases(videos):
    owners = defaultdict(set)
    aliases = {}
    for v in videos:
        code = str(v['code']).lower()
        aliases[code] = _codes(code) | _codes(v.get('mdc_parser_code'))
        for alias in aliases[code]:
            owners[alias].add(code)
    return aliases, owners


def _proposals(videos, active, newest, tasks):
    now = datetime.now().astimezone().timestamp()
    aliases, owners = _aliases(videos)
    resources = defaultdict(set)
    # Use the established canonical infohash parser without creating a client.
    from app.cd2_client import CD2Client
    for v in videos:
        key = CD2Client.magnet_identity(v.get('magnet') or '')
        if key:
            resources[key].add(v['id'])
    indexed = defaultdict(list)
    for task in tasks:
        path = PurePosixPath(str(task.get('source_path') or ''))
        source_codes = _codes(path.name) | _codes(path.parent.name)
        matched = set().union(*(owners[c] for c in source_codes)) if source_codes else set()
        if len(matched) == 1:
            indexed[next(iter(matched))].append(task)
    proposals = []
    for video in videos:
        code = str(video['code']).lower()
        if (video['mdc_status'] not in _WAITING or video['in_emby'] or
                video['media_type'] == 'collection' or code in active or
                any(len(owners[a]) != 1 for a in aliases[code])):
            continue
        key = CD2Client.magnet_identity(video.get('magnet') or '')
        if key and len(resources[key]) > 1:
            continue
        matches = indexed[code]
        if not matches:
            continue
        # Unknown ordering/timestamps is not grounds for overwriting local state.
        if any(_time(t.get('started_at') or t.get('created_at')) is None for t in matches):
            continue
        task = max(matches, key=lambda t: (_time(t.get('started_at') or t.get('created_at')), t['id']))
        if task['status'] not in {-1, 2}:
            continue
        started = _time(task.get('started_at') or task.get('created_at'))
        ended = _time(task.get('end_at'))
        updated = _time(video.get('updated_at'))
        # Historical outputs are audit evidence, not current publication proof.
        if ended is not None and not 0 <= now - ended <= 7 * 86400:
            continue
        if updated is None or ended is None or ended < started:
            continue
        if started < max(updated, newest.get(code, 0)):
            continue
        state = None
        reason = None
        if task['status'] == -1:
            state, reason = 'failed', 'MDC-NG 已返回刮削失败；未自动重刮或清理'
        elif task.get('number') and (found := _codes(task['number'])) and not found.issubset(aliases[code]):
            state, reason = 'metadata_conflict', 'MDC-NG 输出番号与本片不一致；需核查归属'
        if state:
            proposals.append({'code': code, 'from': video['mdc_status'], 'to': state,
                              'task_id': task['id'], 'reason': reason})
    return proposals


def reconcile_mdc_states(*, dry_run=False):
    """Expose fresh terminal failures, with protected and newer work untouched."""
    result = {'mdc_reconciled': 0, 'changes': [], 'available': False}
    path = os.getenv('CNMUSE_MDC_TASK_DB', '').strip()
    if not path or not Path(path).is_file():
        return result
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as external:
            external.row_factory = sqlite3.Row
            # Do not hold a CNMuse write transaction during external I/O.
            tasks = [dict(r) for r in external.execute(
                'SELECT id,number,status,source_path,created_at,started_at,end_at FROM task')]
    except (sqlite3.Error, OSError):
        return result
    result['available'] = True
    with db.get_db() as conn:
        conn.execute('BEGIN')
        snapshot = _snapshot(conn)
    # History matching is deliberately outside the local write transaction.
    changes = _proposals(*snapshot, tasks)
    result['changes'] = changes
    if changes and not dry_run:
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            # A callback, manual edit, submission or gate/job transition during
            # analysis invalidates the snapshot. Defer to the next sync safely.
            if _snapshot(conn) != snapshot:
                result['changes'] = []
                result['deferred'] = True
                return result
            for change in changes:
                conn.execute('UPDATE videos SET mdc_status=?,updated_at=? WHERE lower(code)=?',
                             (change['to'], datetime.now().isoformat(), change['code']))
            result['mdc_reconciled'] = len(changes)
    if not dry_run:
        for change in changes:
            db.log_event('WARNING', f"[{change['code']}] 状态对账：{change['reason']}（任务 {change['task_id']}）", 'mdcng')
    return result
