#!/usr/bin/env python3
"""Offline, explicitly selected source-attribution repair.

This command never fetches pages or starts the application. First deploy the
parser fix and use a maintenance window with no source ingestion/publication.
Only existing fresh ``source_detail_cache`` observations are accepted. Legacy
relations have no provenance: an unselected invocation is an audit, never an
instruction to remove relations.

Examples (the database path is always explicit):
  python -m scripts.source_history_repair --db snapshot.db inspect
  python -m scripts.source_history_repair --db snapshot.db plan --video-id 12 > plan.json
  python -m scripts.source_history_repair --db snapshot.db apply --plan plan.json --video-id 12
The last command is still a dry-run. ``--apply`` is required for a write. Back up
the database before the operator runs it; no production execution is automatic.
Only actor/studio relations, their compatibility fields, and a repair audit are
written. Resources, subscriptions, identity groups, jobs and media are untouched.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.source_metadata import load_detail_cache
from app.source_parser import PARSER_VERSION

TOOL_VERSION = 'source-history-repair-1'
PLAN_TTL = timedelta(hours=1)
TAXONOMY_BLOCKERS = {'unknown_actor_tag', 'unverified_actor_term', 'actor_term_conflict',
                     'unknown_studio_term', 'studio_term_conflict'}
GLOBAL_JOBS = {'scan_actor', 'sync_actor', 'sync_subscriptions', 'backfill_actor',
               'reconcile_actor', 'reconcile_subscriptions', 'refresh_all_actors',
               'organize_all', 'emby_sync'}
RELATED_TABLES = ('download_tasks', 'video_source_links', 'video_resource_batches',
                  'video_resource_members', 'collection_candidates', 'collection_review_snapshots',
                  'video_resource_replacements', 'retained_resource_candidates',
                  'source_page_checks', 'source_page_check_history', 'source_change_decisions',
                  'supplement_batches', 'supplement_publications', 'video_attribution_claims')


class RepairError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def _ids(values):
    if values is None:
        return []
    if not isinstance(values, (list, tuple)) or any(type(value) is not int or value <= 0 for value in values):
        raise RepairError('invalid_selected_video_ids')
    if len(set(values)) != len(values):
        raise RepairError('duplicate_selected_video_ids')
    return sorted(values)


def connect_database(path, *, write=False):
    """Open an existing database; never initialize/migrate the application."""
    uri = Path(path).expanduser().resolve().as_uri() + ('?mode=rw' if write else '?mode=ro')
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    if not write:
        conn.execute('PRAGMA query_only=ON')
    return conn


def _exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _rows(conn, table, where='', params=()):
    # Table and predicate names only come from the fixed identifiers in this file.
    if not _exists(conn, table):
        return []
    values = [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"' + (f' WHERE {where}' if where else ''), params)]
    return sorted(values, key=_json)


def _related(conn, table, video):
    if not _exists(conn, table):
        return []
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    pairs = [(key, video['id'] if key == 'video_id' else video['code'])
             for key in ('video_id', 'video_code', 'assigned_code', 'source_code', 'target_code') if key in columns]
    if not pairs:
        return []
    return _rows(conn, table, ' OR '.join(f'"{key}"=?' for key, _ in pairs), [value for _, value in pairs])


def _snapshot(conn, video_id):
    row = conn.execute('SELECT * FROM videos WHERE id=?', (video_id,)).fetchone()
    if row is None:
        raise RepairError('video_not_found')
    video = dict(row)
    actors = _rows(conn, 'video_actors', 'video_id=?', (video_id,))
    studios = _rows(conn, 'video_studios', 'video_id=?', (video_id,))
    # Include the complete taxonomy and identity map: an alias/group reassignment
    # or a newly introduced ambiguity invalidates the reviewed plan too.
    related = {table: _related(conn, table, video) for table in RELATED_TABLES}
    if _exists(conn, 'supplement_members') and _exists(conn, 'supplement_batches'):
        related['supplement_members'] = _rows(conn, 'supplement_members',
            'batch_id IN (SELECT id FROM supplement_batches WHERE video_id=?)', (video_id,))
    jobs = _rows(conn, 'background_jobs', "status IN ('queued','running')")
    return {'video': video, 'actors': actors, 'studios': studios,
            'taxonomy': {table: _rows(conn, table) for table in
                         ('actors', 'studios', 'actor_source_aliases', 'actor_identity_events')},
            'cache': _rows(conn, 'source_detail_cache', 'video_id=?', (video_id,)),
            'resources': related, 'active_jobs': jobs, 'publish_gate': _rows(conn, 'mdc_publish_gate'),
            'source_policy': _rows(conn, 'system_settings',
                "key IN ('base_url','source_url_aliases','source_attribution_ingest_enabled')")}


def _projection(snapshot):
    v = snapshot['video']
    taxonomy = snapshot['taxonomy']
    actor_names = {row['id']: row['name'] for row in taxonomy['actors']}
    studio_names = {row['id']: row['name'] for row in taxonomy['studios']}
    return {'video': {key: v.get(key) for key in ('id', 'code', 'title', 'detail_url', 'source', 'actor_name', 'category')},
            'actors': [{'id': row['actor_id'], 'name': actor_names.get(row['actor_id']), 'is_primary': row['is_primary']}
                       for row in sorted(snapshot['actors'], key=lambda r: (-r['is_primary'], r['actor_id']))],
            'studios': [{'id': row['studio_id'], 'name': studio_names.get(row['studio_id']), 'is_primary': row['is_primary']}
                        for row in sorted(snapshot['studios'], key=lambda r: (-r['is_primary'], r['studio_id']))]}


def _activity_blockers(snapshot):
    code = snapshot['video']['code']
    blockers = []
    if snapshot['video'].get('mdc_status') in {'pending', 'ready_for_mdc', 'verification_pending', 'running', 'processing'}:
        blockers.append('active_metadata_pipeline')
    for job in snapshot['active_jobs']:
        try:
            payload = json.loads(job.get('payload') or '{}')
        except (TypeError, ValueError):
            blockers.append('unreadable_active_job')
            continue
        if not isinstance(payload, dict):
            blockers.append('unreadable_active_job')
        elif job['job_type'] in GLOBAL_JOBS or code in [payload.get(key) for key in ('code', 'video_code', 'source_code', 'target_code')]:
            blockers.append('active_collection_transfer_or_publication')
    if any(row.get('owner_code') == code for row in snapshot['publish_gate']):
        blockers.append('active_publish_lock')
    resources = snapshot['resources']
    if any(row.get('status') in {'pending', 'queued', 'running'} for row in resources['download_tasks']):
        blockers.append('active_transfer')
    if any(row.get('state') in {'queued', 'publishing', 'files_published', 'needs_review'}
           for row in resources['supplement_publications']):
        blockers.append('active_supplement_publication')
    if any(row.get('status') in {'pending', 'queued', 'running', 'uncertain'}
           for row in resources.get('supplement_members', [])):
        blockers.append('active_supplement_transfer')
    if any(row.get('manual_lock') or row.get('origin') == 'manual'
           for row in resources['video_attribution_claims'] if row.get('state', 'active') == 'active'):
        blockers.append('protected_manual_attribution')
    return blockers


def _entry(conn, video_id):
    try:
        snapshot = _snapshot(conn, video_id)
    except RepairError as error:
        return {'video_id': video_id, 'blockers': [error.reason], 'before': None, 'after': None}
    video = snapshot['video']
    before = _projection(snapshot)
    blockers = _activity_blockers(snapshot)
    if str(video.get('source') or '').casefold() == 'manual':
        blockers.append('manual_source_video')
    cached = (load_detail_cache(conn, video_id, video['detail_url'])
              if snapshot['cache'] else None)
    after = None
    evidence = None
    if cached is None:
        blockers.append('missing_fresh_verified_cache')
    else:
        blockers += [warning for warning in cached.get('warnings', []) if warning in TAXONOMY_BLOCKERS]
        if cached.get('status') != 'valid' or cached.get('identity', {}).get('template') not in {'entry', 'legacy-rule'}:
            blockers.append('missing_parser_observation')
        actor_ids = cached.get('verified_actor_ids') or []
        studio_ids = cached.get('verified_studio_ids') or []
        if not actor_ids:
            blockers.append('missing_actor_evidence')
        if not studio_ids and (before['studios'] or str(video.get('category') or '').strip()):
            blockers.append('missing_studio_evidence')
        actors = {row['id']: row['name'] for row in snapshot['taxonomy']['actors']}
        studios = {row['id']: row['name'] for row in snapshot['taxonomy']['studios']}
        after = {'video': dict(before['video'], actor_name=actors[actor_ids[0]] if actor_ids else '',
                               category=studios[studio_ids[0]] if studio_ids else ''),
                 'actors': [{'id': value, 'name': actors[value], 'is_primary': int(index == 0)} for index, value in enumerate(actor_ids)],
                 'studios': [{'id': value, 'name': studios[value], 'is_primary': int(index == 0)} for index, value in enumerate(studio_ids)]}
        cache = snapshot['cache'][0]
        evidence = {'observed_at': cache['observed_at'], 'parser_version': cached['parser_version'],
                    'cache_sha256': _hash(cache), 'identity': cached['identity'],
                    'verified_actor_ids': actor_ids, 'verified_studio_ids': studio_ids}
    return {'video_id': video_id, 'before_revision': _hash(snapshot),
            'relation_revision': _hash([snapshot['actors'], snapshot['studios']]), 'before': before, 'after': after,
            'evidence': evidence, 'blockers': sorted(set(blockers)),
            'legacy_provenance': 'unknown; removal requires the explicit selected video IDs',
            'changes': bool(after is not None and before != after)}


@contextmanager
def _read_window(conn):
    owned = not conn.in_transaction
    if owned:
        conn.execute('BEGIN')
    try:
        yield
    finally:
        if owned:
            conn.rollback()


def inspect_database(conn, video_ids=None):
    with _read_window(conn):
        selected = _ids(video_ids) if video_ids is not None else [row[0] for row in conn.execute('SELECT id FROM videos ORDER BY id')]
        entries = [_entry(conn, value) for value in selected]
    return {'tool_version': TOOL_VERSION, 'mode': 'inspect', 'audit_only': True,
            'generated_at': _now().isoformat(), 'entries': entries}


def build_plan(conn, video_ids=None):
    selected = _ids(video_ids)
    report = inspect_database(conn, selected if selected else None)
    plan = {'tool_version': TOOL_VERSION, 'mode': 'plan', 'created_at': _now().isoformat(),
            'selected_video_ids': selected, 'audit_only': not bool(selected),
            'entries': report['entries'], 'applicable': bool(selected) and all(not row['blockers'] for row in report['entries'])}
    plan['plan_hash'] = _hash(plan)
    return plan


def _validate_plan(plan, selected_video_ids):
    if not isinstance(plan, dict) or plan.get('tool_version') != TOOL_VERSION or plan.get('mode') != 'plan':
        raise RepairError('invalid_plan')
    if plan.get('plan_hash') != _hash({key: value for key, value in plan.items() if key != 'plan_hash'}):
        raise RepairError('plan_hash_mismatch')
    selected = _ids(selected_video_ids)
    if not selected or selected != plan.get('selected_video_ids') or plan.get('audit_only') is not False:
        raise RepairError('explicit_selected_video_ids_required')
    if not plan.get('applicable') or [row.get('video_id') for row in plan.get('entries', [])] != selected:
        raise RepairError('plan_is_blocked')
    try:
        created = datetime.fromisoformat(plan['created_at'])
        age = _now() - created
    except (KeyError, ValueError, TypeError):
        raise RepairError('invalid_plan_time') from None
    if age < timedelta(minutes=-1) or age > PLAN_TTL:
        raise RepairError('plan_expired')


def apply_plan(conn, plan, *, selected_video_ids=None, dry_run=True):
    """Revalidate a reviewed selection, then replace only its attribution rows."""
    _validate_plan(plan, selected_video_ids)
    if conn.in_transaction:
        raise RepairError('open_transaction_not_supported')
    conn.execute('BEGIN' if dry_run else 'BEGIN IMMEDIATE')
    try:
        previous = _rows(conn, 'source_history_repair_events', 'plan_hash=?', (plan['plan_hash'],))
        if previous:
            if (sorted(row['video_id'] for row in previous) != plan['selected_video_ids'] or
                    any(_hash(_snapshot(conn, row['video_id'])) != row['after_revision'] for row in previous)):
                raise RepairError('applied_result_changed')
            conn.rollback()
            return {'success': True, 'dry_run': dry_run, 'already_applied': True, 'applied_video_ids': []}
        fresh = []
        for reviewed in plan['entries']:
            current = _entry(conn, reviewed['video_id'])
            if current.get('before_revision') != reviewed.get('before_revision'):
                raise RepairError('precondition_changed')
            if current['blockers']:
                raise RepairError('current_evidence_or_activity_blocked')
            if current['after'] != reviewed.get('after') or current['evidence'] != reviewed.get('evidence'):
                raise RepairError('plan_projection_changed')
            fresh.append(current)
        if dry_run:
            conn.rollback()
            return {'success': True, 'dry_run': True, 'would_apply_video_ids': plan['selected_video_ids'], 'entries': fresh}
        conn.execute('''CREATE TABLE IF NOT EXISTS source_history_repair_events (
            id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id),
            plan_hash TEXT NOT NULL, tool_version TEXT NOT NULL, before_revision TEXT NOT NULL,
            after_revision TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(plan_hash,video_id))''')
        for entry in fresh:
            video_id, after = entry['video_id'], entry['after']
            conn.execute('DELETE FROM video_actors WHERE video_id=?', (video_id,))
            conn.executemany('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,?,?)',
                             [(video_id, row['id'], row['is_primary']) for row in after['actors']])
            conn.execute('DELETE FROM video_studios WHERE video_id=?', (video_id,))
            conn.executemany('INSERT INTO video_studios(video_id,studio_id,is_primary) VALUES(?,?,?)',
                             [(video_id, row['id'], row['is_primary']) for row in after['studios']])
            conn.execute('UPDATE videos SET actor_name=?,category=? WHERE id=?',
                         (after['video']['actor_name'], after['video']['category'], video_id))
            result = _snapshot(conn, video_id)
            if _projection(result) != after:
                raise RepairError('postcondition_failed')
            conn.execute('''INSERT INTO source_history_repair_events(video_id,plan_hash,tool_version,
                before_revision,after_revision,before_json,after_json,evidence_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)''', (video_id, plan['plan_hash'], TOOL_VERSION,
                entry['before_revision'], _hash(result), _json(entry['before']), _json(after),
                _json(entry['evidence']), _now().isoformat()))
        conn.commit()
        return {'success': True, 'dry_run': False, 'applied_video_ids': plan['selected_video_ids'], 'plan_hash': plan['plan_hash']}
    except Exception:
        conn.rollback()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--db', required=True, help='Existing SQLite snapshot or operator-selected database')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('inspect').add_argument('--video-id', type=int, action='append')
    sub.add_parser('plan').add_argument('--video-id', type=int, action='append')
    apply = sub.add_parser('apply')
    apply.add_argument('--video-id', type=int, action='append', required=True)
    apply.add_argument('--plan', required=True)
    apply.add_argument('--apply', action='store_true', help='Write the explicitly selected reviewed plan; default is dry-run')
    args = parser.parse_args(argv)
    conn = None
    try:
        conn = connect_database(args.db, write=args.command == 'apply' and args.apply)
        if args.command == 'apply':
            plan = json.loads(Path(args.plan).read_text())
            result = apply_plan(conn, plan, selected_video_ids=args.video_id, dry_run=not args.apply)
        elif args.command == 'plan':
            result = build_plan(conn, args.video_id)
        else:
            result = inspect_database(conn, getattr(args, 'video_id', None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (RepairError, sqlite3.Error, ValueError) as error:
        print(json.dumps({'success': False, 'error': error.reason if isinstance(error, RepairError) else 'invalid_database_or_plan'}, ensure_ascii=False))
        return 2
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
