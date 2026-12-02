"""Local-only proof of a fail-closed Madouqu mapping registrar.

Not connected to the publisher, HTTP server, production databases or Docker.
The caller supplies a ONE-WORK scoped CN export, a read-only MDC task view, and
a publication receipt MACed by a future trusted publish/readback hook. Merely
finding a video basename or a successful download reservation is insufficient.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import PurePosixPath
import re
import sqlite3
import threading
import time

from app.mdc_compat import CompatError, WorkMapping, mappings_from_config
from app.source_metadata import load_detail_cache, transfer_metadata_matches
from app.source_parser import PARSER_VERSION


class RegistrationError(ValueError):
    pass


def need(value, reason):
    if not value:
        raise RegistrationError(reason)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def path_sha(path):
    return hashlib.sha256(path.encode()).hexdigest()


def _rows(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params)]


def cache_digest(conn, video_id):
    return digest(_rows(conn, 'SELECT * FROM source_detail_cache WHERE video_id=?', (video_id,)))


def taxonomy_digest(conn):
    return digest({
        'actors': _rows(conn, 'SELECT id,name,tag_url,wordpress_tag_id,canonical_actor_id FROM actors ORDER BY id'),
        'aliases': _rows(conn, 'SELECT name,actor_id FROM actor_source_aliases ORDER BY name'),
        'studios': _rows(conn, 'SELECT id,name,slug,source_url,wordpress_category_id FROM studios ORDER BY id'),
    })


def reservation_digest(row):
    return digest({key: row.get(key) for key in (
        'id', 'video_id', 'video_code', 'status', 'staging_folder', 'dest_folder',
        'external_task_id', 'updated_at')})


def _instant(value):
    try:
        result = datetime.fromisoformat(value)
        need(result.tzinfo is not None, 'naive_timestamp')
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise RegistrationError('invalid_timestamp') from None


def _path(value, root):
    need(isinstance(value, str) and isinstance(root, str), 'invalid_source_path')
    path, prefix = PurePosixPath(value), PurePosixPath(root)
    need(path.is_absolute() and prefix.is_absolute() and str(path) == value
         and '..' not in path.parts and '\\' not in value and '\x00' not in value,
         'invalid_source_path')
    need(path != prefix and path.is_relative_to(prefix), 'outside_watcher_root')
    need(path.suffix.casefold() in {'.mp4', '.mkv', '.ts', '.avi', '.wmv', '.mov', '.flv', '.m4v'},
         'invalid_media_extension')
    return path


def _readonly(conn):
    need(conn.row_factory is sqlite3.Row and conn.execute('PRAGMA query_only').fetchone()[0] == 1,
         'readonly_row_connection_required')


def _single_work_scope(conn, video_id, task_id):
    """Deliberately refuse a full CN database, even when it is read-only."""
    allowed = {'videos', 'download_tasks', 'source_detail_cache', 'actors',
               'actor_source_aliases', 'studios', 'system_settings'}
    actual = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    need(actual == allowed, 'single_work_cn_scope_required')
    for table, column, expected in (
            ('videos', 'id', video_id), ('download_tasks', 'id', task_id),
            ('source_detail_cache', 'video_id', video_id)):
        values = list(conn.execute(f'SELECT {column} FROM {table}'))
        need(len(values) == 1 and values[0][0] == expected, 'single_work_cn_scope_required')
    need(all(row[0] in {'base_url', 'source_url_aliases'}
             for row in conn.execute('SELECT key FROM system_settings')), 'unrelated_settings_in_scope')


@dataclass(frozen=True)
class RegistrationPolicy:
    watcher_root: str
    cd2_root: str
    watcher_config_revision: str
    max_cache_age_hours: float = 1
    max_claim_age_seconds: int = 60
    clock_skew_seconds: int = 2


@dataclass(frozen=True)
class RegistrationDecision:
    mapping: WorkMapping
    claim_id: str
    claim_digest: str
    cache_digest: str
    taxonomy_digest: str
    observed_task_id: int
    observed_at: str


def resolve_mapping(cn, mdc, envelope, request_number, *, policy, publication_key, now=None):
    """Read evidence and return a candidate; performs no DB or filesystem write.

    ``publication_key`` authenticates a private trusted hook's receipt. A hash
    alone is not proof of publication. The hook MUST confirm one actual main
    file, its exact final container path, size and file generation after move.
    This PoC intentionally supplies no live signer, publisher or broad DB reader.
    """
    _readonly(cn)
    _readonly(mdc)
    now = now or datetime.now(timezone.utc)
    need(now.tzinfo is not None, 'naive_current_time')
    need(0 < policy.max_cache_age_hours <= 24 and 0 < policy.max_claim_age_seconds <= 300
         and 0 <= policy.clock_skew_seconds <= 5, 'invalid_time_policy')
    need(isinstance(request_number, str) and bool(request_number), 'invalid_request_number')
    need(isinstance(publication_key, bytes) and len(publication_key) >= 32, 'publication_key_required')
    need(isinstance(envelope, dict) and set(envelope) == {'claim', 'mac'}, 'invalid_envelope')
    claim = envelope['claim']
    need(isinstance(claim, dict), 'invalid_claim')
    expected_mac = hmac.new(publication_key, canonical(claim), hashlib.sha256).hexdigest()
    need(isinstance(envelope['mac'], str) and hmac.compare_digest(expected_mac, envelope['mac']),
         'unauthenticated_publication')
    required = {'schema_version', 'claim_id', 'video_id', 'source_code', 'detail_url',
                'reservation_task_id', 'reservation_digest', 'resource_staging_folder',
                'published_source_path', 'source_path_sha256', 'file_size', 'file_generation',
                'publication_state', 'unique_main_file', 'readback_confirmed',
                'published_at', 'readback_at', 'expires_at', 'cache_digest', 'taxonomy_digest',
                'parser_version', 'watcher_config_revision'}
    need(set(claim) == required and claim['schema_version'] == 1, 'invalid_claim_schema')
    need(isinstance(claim['claim_id'], str) and re.fullmatch(r'[a-f0-9]{32}', claim['claim_id']), 'invalid_claim_id')
    need(type(claim['video_id']) is int and claim['video_id'] > 0
         and type(claim['reservation_task_id']) is int and claim['reservation_task_id'] > 0, 'invalid_cn_identity')
    need(isinstance(claim['source_code'], str) and re.fullmatch(r'[A-Za-z0-9_-]+', claim['source_code'])
         and isinstance(claim['detail_url'], str), 'invalid_cn_identity')
    need(claim['publication_state'] == 'published' and claim['unique_main_file'] is True
         and claim['readback_confirmed'] is True, 'unpublished_or_ambiguous')
    need(type(claim['file_size']) is int and claim['file_size'] >= 100 * 1024 * 1024
         and isinstance(claim['file_generation'], str) and re.fullmatch(r'[a-f0-9]{64}', claim['file_generation']),
         'missing_file_generation')
    need(claim['parser_version'] == PARSER_VERSION, 'parser_revision_changed')
    need(re.fullmatch(r'[a-f0-9]{64}', policy.watcher_config_revision or '')
         and claim['watcher_config_revision'] == policy.watcher_config_revision, 'watcher_config_changed')
    published, readback, expires = (_instant(claim[key]) for key in ('published_at', 'readback_at', 'expires_at'))
    skew = timedelta(seconds=policy.clock_skew_seconds)
    need(published <= readback <= now + skew and published >= now - timedelta(seconds=policy.max_claim_age_seconds)
         and published < expires <= published + timedelta(seconds=policy.max_claim_age_seconds)
         and now <= expires, 'stale_publication_claim')
    source_path = claim['published_source_path']
    _path(source_path, policy.watcher_root)
    need(claim['source_path_sha256'] == path_sha(source_path), 'source_path_digest_conflict')
    _single_work_scope(cn, claim['video_id'], claim['reservation_task_id'])
    video = dict(cn.execute('SELECT * FROM videos WHERE id=?', (claim['video_id'],)).fetchone())
    task = dict(cn.execute('SELECT * FROM download_tasks WHERE id=?', (claim['reservation_task_id'],)).fetchone())
    need(video['source'] == 'madouqu' and video['code'] == claim['source_code']
         and video['detail_url'] == claim['detail_url'], 'cn_identity_changed')
    need(video['download_status'] == 'success' and video['mdc_status'] == 'ready_for_mdc', 'unpublished_video')
    need(task['status'] == 'success' and task['video_id'] == video['id'] and task['video_code'] == video['code']
         and task.get('external_task_id') not in (None, '')
         and task['staging_folder'] == claim['resource_staging_folder'] == video['resource_staging_folder']
         and reservation_digest(task) == claim['reservation_digest'], 'reservation_unconfirmed_or_changed')
    try:
        relative_folder = PurePosixPath(task['dest_folder']).relative_to(PurePosixPath(policy.cd2_root))
    except (TypeError, ValueError):
        raise RegistrationError('unconfirmed_publication_target') from None
    need(str(PurePosixPath(policy.watcher_root) / relative_folder) == str(PurePosixPath(source_path).parent),
         'unconfirmed_publication_target')
    need(cache_digest(cn, video['id']) == claim['cache_digest'], 'source_cache_changed')
    need(taxonomy_digest(cn) == claim['taxonomy_digest'], 'taxonomy_revision_changed')
    detail = load_detail_cache(cn, video['id'], video['detail_url'], max_age_hours=policy.max_cache_age_hours)
    need(detail is not None, 'stale_or_rejected_cache')
    need(not detail.get('warnings') and detail.get('post_id') and detail.get('cover_url')
         and detail.get('publish_time') and detail.get('verified_actor_ids') and detail.get('verified_studio_ids')
         and detail.get('identity', {}).get('canonical_url')
         and transfer_metadata_matches(video, detail), 'incomplete_or_unknown_source_metadata')
    rows = _rows(mdc, 'SELECT id,source_path,number,status,stage,parse_result,started_at FROM task '
                      'WHERE (source_path=? OR number=? COLLATE NOCASE) AND status IN (0,1) LIMIT 2',
                      (source_path, request_number))
    need(bool(rows), 'missing_active_task')
    need(len(rows) == 1, 'ambiguous_active_task')
    active = rows[0]
    need(active['source_path'] == source_path, 'active_task_path_conflict')
    need(type(active['id']) is int and active['id'] > 0 and active['status'] == 1 and active['stage'] == 200,
         'wrong_active_task_stage')
    need(published-skew <= _instant(active['started_at']) <= now+skew, 'task_outside_publication_window')
    try:
        parsed = json.loads(active['parse_result'])
    except (ValueError, TypeError):
        raise RegistrationError('missing_parse_result') from None
    need(isinstance(parsed, dict) and parsed.get('category') == 'CN'
         and parsed.get('file_path') == source_path and parsed.get('id') == active['number'] == request_number,
         'request_parse_identity_conflict')
    mapping_row = {'source_code': video['code'], 'mdc_number': parsed['id'], 'detail_url': video['detail_url'],
                   'source_task_id': active['id'], 'source_path_sha256': path_sha(source_path)}
    # Reuse the exact explicit-mapping validator. No basename/alias inference.
    settings = dict(cn.execute('SELECT key,value FROM system_settings'))
    need(bool(settings.get('base_url')), 'source_policy_missing')
    try:
        validated, _ = mappings_from_config({'work_mappings': [mapping_row],
            'source_base': settings['base_url'], 'source_aliases': settings.get('source_url_aliases', '')})
    except CompatError as error:
        raise RegistrationError(error.reason) from None
    return RegistrationDecision(validated[video['code'].casefold()], claim['claim_id'], digest(claim),
                                claim['cache_digest'], claim['taxonomy_digest'], active['id'], now.isoformat())


def wait_for_mapping(lookup, *, timeout_seconds=1.0, interval_seconds=0.05,
                     clock=time.monotonic, sleep=time.sleep):
    """Only a not-yet-visible row may retry; conflicts never wait or guess."""
    need(0 < timeout_seconds <= 2 and 0 < interval_seconds <= timeout_seconds, 'invalid_wait_policy')
    deadline = clock() + timeout_seconds
    while True:
        try:
            return lookup()
        except RegistrationError as error:
            if str(error) != 'missing_active_task' or clock() >= deadline:
                raise
            sleep(min(interval_seconds, max(0, deadline-clock())))


class CandidateRegistry:
    """Local atomic demonstration only; not wired into CompatibilityEngine."""
    def __init__(self, mappings=()):
        mappings = tuple(mappings)
        self._lock = threading.RLock()
        self._by_code = {m.source_code.casefold(): m for m in mappings}
        self._by_number = {m.mdc_number.casefold(): m for m in mappings}
        need(len(self._by_code) == len(self._by_number) == len(tuple(mappings)), 'ambiguous_initial_registry')

    def activate(self, decision, *, revalidate):
        need(isinstance(decision, RegistrationDecision), 'validated_decision_required')
        mapping = decision.mapping
        with self._lock:
            current = revalidate()
            need(isinstance(current, RegistrationDecision) and current.mapping == mapping
                 and current.claim_digest == decision.claim_digest, 'registration_evidence_changed')
            owners = (self._by_code.get(mapping.source_code.casefold()),
                      self._by_number.get(mapping.mdc_number.casefold()))
            need(all(owner is None or owner == mapping for owner in owners), 'immutable_mapping_collision')
            self._by_code[mapping.source_code.casefold()] = mapping
            self._by_number[mapping.mdc_number.casefold()] = mapping
            return asdict(mapping)
