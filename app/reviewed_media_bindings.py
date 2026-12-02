"""Source-bound exceptions for reviewed media kept at historical file paths.

Records are installed by the guarded repair controller, never by a scrape or
callback. A changed resource, sidecar or physical file invalidates the exception.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import xml.etree.ElementTree as ET

TABLE = 'reviewed_emby_bindings'
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_SHA1 = re.compile(r'[0-9A-F]{40}\Z')
_KEYS = {'kind', 'video_id', 'code', 'detail_url', 'accepted_task_id',
         'resource_sha256', 'emby_item_id', 'emby_path', 'nfo_sha256',
         'strm_sha256', 'media_path', 'cloud_path', 'media_bytes', 'media_sha1'}


class BindingConflict(ValueError):
    pass


class BindingUnavailable(OSError):
    pass


def init_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS reviewed_emby_bindings (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id),
        emby_item_id TEXT NOT NULL UNIQUE,
        proof TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")


def records(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return {}
    rows = conn.execute('SELECT * FROM reviewed_emby_bindings ORDER BY video_id LIMIT 1001').fetchall()
    if len(rows) > 1000:
        raise ValueError('reviewed_binding_limit')
    return {int(r['video_id']): dict(r) for r in rows}


def _require(value, reason):
    if not value:
        raise BindingConflict(reason)


def _absolute(value):
    _require(isinstance(value, str) and value.startswith('/') and value != '/'
             and '\\' not in value and len(value) <= 4096
             and not any(ord(c) < 32 or ord(c) == 127 for c in value)
             and not any(p in {'', '.', '..'} for p in value.split('/')[1:]),
             'binding_path_invalid')
    return PurePosixPath(value)


def _read_sidecar(host_path, suffix, limit):
    prefix = os.getenv('CNMUSE_NGI_METADATA_PREFIX', '').rstrip('/')
    root_value = os.getenv('CNMUSE_MDC_NFO_ROOT', '')
    if not prefix or not root_value:
        raise BindingUnavailable('binding_metadata_mount_unconfigured')
    path, expected_root = _absolute(host_path), _absolute(prefix)
    _require(path.is_relative_to(expected_root) and path != expected_root,
             'binding_metadata_outside_root')
    root = Path(root_value)
    if not root.is_dir():
        raise BindingUnavailable('binding_metadata_mount_unavailable')
    _require(not root.is_symlink(), 'binding_metadata_symlink')
    relative = Path(str(path.relative_to(expected_root))).with_suffix(suffix)
    current = root
    for part in relative.parts:
        current /= part
        _require(not current.is_symlink(), 'binding_metadata_symlink')
    try:
        with current.open('rb') as handle:
            raw = handle.read(limit + 1)
    except OSError:
        raise BindingUnavailable('binding_metadata_read_unavailable') from None
    _require(0 < len(raw) <= limit, 'binding_metadata_size_invalid')
    return raw


def _source_url(conn, value):
    from app.source_parser import validate_detail_url
    settings = dict(conn.execute("SELECT key,value FROM system_settings WHERE key IN ('base_url','source_url_aliases')"))
    try:
        parsed = validate_detail_url(value,
            base_url=settings.get('base_url') or 'https://madouqu.com',
            aliases=settings.get('source_url_aliases') or 'madouqu.com,www.madouqu.com')
        return parsed['url'].casefold()
    except (ValueError, TypeError):
        raise BindingConflict('binding_source_identity_invalid') from None


def _resource(value):
    from app.cd2_client import CD2Client
    canonical = CD2Client.magnet_identity(value or '')
    return hashlib.sha256(canonical.encode()).hexdigest() if canonical else ''


def media_reader():
    """Bounded metadata reads; one unavailable RPC prevents repeated timeouts."""
    cache = {}
    failed = False
    client = None

    def read(path):
        nonlocal client, failed
        if failed:
            raise BindingUnavailable('binding_media_service_unavailable')
        path = _absolute(path)
        parent = str(path.parent)
        if parent not in cache:
            try:
                from app.cd2_client import CD2Client
                from clouddrive.proto import CloudDrive_pb2 as proto
                if client is None:
                    client = CD2Client()._get_grpc_client()
                sha1_key = getattr(proto, 'HashType_Sha1')
                rows = []
                for reply in client.stub.GetSubFiles(
                    proto.ListSubFileRequest(path=parent, forceRefresh=False),
                    metadata=client.metadata, timeout=5,
                ):
                    for item in reply.subFiles:
                        if len(rows) >= 500:
                            raise BindingUnavailable('binding_media_directory_limit')
                        if item.fileType != 0:
                            rows.append({'name': item.name, 'bytes': int(item.size),
                                         'sha1': str(dict(item.fileHashes).get(sha1_key) or '').upper()})
                cache[parent] = rows
            except Exception:
                failed = True
                raise BindingUnavailable('binding_media_read_unavailable') from None
        matches = [r for r in cache[parent] if r['name'] == path.name]
        _require(len(matches) == 1, 'binding_media_missing_or_ambiguous')
        return matches[0]

    return read


def validate(conn, video, record, item, read_media):
    video = dict(video)
    try:
        proof = json.loads(record['proof']) if isinstance(record.get('proof'), str) else record['proof']
    except (KeyError, TypeError, ValueError):
        raise BindingConflict('binding_proof_invalid') from None
    _require(isinstance(proof, dict) and set(proof) == _KEYS
             and proof['kind'] == 'source-reviewed-media-v1', 'binding_proof_invalid')
    _require(type(proof['video_id']) is int and type(proof['accepted_task_id']) is int
             and proof['video_id'] == video['id'] and proof['code'] == video['code']
             and str(proof['emby_item_id']) == str(record['emby_item_id'])
             and video.get('source') == 'madouqu'
             and video.get('media_type') != 'collection', 'binding_owner_changed')
    _require(all(isinstance(proof[k], str) and _HASH.fullmatch(proof[k])
                 for k in ['resource_sha256', 'nfo_sha256', 'strm_sha256']),
             'binding_fingerprint_invalid')
    _require(type(proof['media_bytes']) is int and proof['media_bytes'] > 0
             and isinstance(proof['media_sha1'], str) and _SHA1.fullmatch(proof['media_sha1']),
             'binding_media_fingerprint_invalid')
    _require(_source_url(conn, proof['detail_url']) == _source_url(conn, video['detail_url']),
             'binding_source_changed')
    task = conn.execute("SELECT id,magnet FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1",
                        (video['code'],)).fetchone()
    _require(task and task['id'] == proof['accepted_task_id']
             and _resource(task['magnet']) == proof['resource_sha256']
             and _resource(video.get('magnet')) == proof['resource_sha256'],
             'binding_resource_generation_changed')
    from app.source_review import assert_source_usable
    try:
        assert_source_usable(conn, video['code'])
    except ValueError:
        raise BindingConflict('binding_source_requires_review') from None
    _require(str(item.get('Id')) == str(proof['emby_item_id'])
             and item.get('Path') == proof['emby_path'], 'binding_emby_path_changed')
    sources = item.get('MediaSources') or []
    _require(len(sources) == 1 and sources[0].get('Path') == proof['media_path'],
             'binding_media_source_changed')
    host, cloud = _absolute(proof['media_path']), _absolute(proof['cloud_path'])
    managed = os.getenv('CNMUSE_MDC_TARGET_PREFIX', '')
    if not managed:
        raise BindingUnavailable('binding_media_mount_unconfigured')
    _require(host.is_relative_to(_absolute(managed)) and host != _absolute(managed),
             'binding_media_outside_managed_root')
    suffix = cloud.parts[2:]
    _require(len(suffix) >= 3 and tuple(host.parts[-len(suffix):]) == suffix,
             'binding_media_mapping_invalid')
    raw = _read_sidecar(proof['emby_path'], '.nfo', 2 * 1024**2)
    stream = _read_sidecar(proof['emby_path'], '.strm', 16384)
    _require(hashlib.sha256(raw).hexdigest() == proof['nfo_sha256']
             and hashlib.sha256(stream).hexdigest() == proof['strm_sha256'],
             'binding_sidecar_changed')
    try:
        _require(b'<!DOCTYPE' not in raw.upper() and b'<!ENTITY' not in raw.upper(),
                 'binding_nfo_format_unsupported')
        root = ET.fromstring(raw)
        target = stream.decode('utf-8-sig').strip()
    except (ET.ParseError, UnicodeError):
        raise BindingConflict('binding_sidecar_invalid') from None
    _require(target == proof['media_path'] and root.tag == 'movie'
             and _source_url(conn, root.findtext('website')) == _source_url(conn, proof['detail_url']),
             'binding_nfo_source_conflict')
    from app.mdc_verification import verify_callback_evidence
    _require(verify_callback_evidence(video['code'], raw.decode('utf-8-sig')).status == 'verified',
             'binding_nfo_identity_conflict')
    physical = read_media(proof['cloud_path'])
    if not physical.get('sha1'):
        raise BindingUnavailable('binding_media_hash_unavailable')
    _require(physical.get('bytes') == proof['media_bytes']
             and physical.get('sha1') == proof['media_sha1'], 'binding_media_changed')
    return str(proof['emby_item_id'])


def install(conn, video_id, item, proof, read_media=None):
    """Guarded administrator operation; does not change completion flags."""
    video = conn.execute('SELECT * FROM videos WHERE id=?', (video_id,)).fetchone()
    _require(video is not None, 'binding_video_missing')
    record = {'emby_item_id': str(item.get('Id') or ''), 'proof': proof}
    validate(conn, video, record, item, read_media or media_reader())
    init_schema(conn)
    stamp = datetime.now(timezone.utc).isoformat()
    conn.execute("""INSERT INTO reviewed_emby_bindings(video_id,emby_item_id,proof,created_at,updated_at)
        VALUES(?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET
        emby_item_id=excluded.emby_item_id,proof=excluded.proof,updated_at=excluded.updated_at""",
        (video_id, str(item['Id']), json.dumps(proof, ensure_ascii=False, sort_keys=True), stamp, stamp))
