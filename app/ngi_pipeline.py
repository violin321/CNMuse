"""Durable, exclusive ownership of URL-bound NGi publications.

Only the native queue writes the selected staging file. An uncertain enqueue is
reconciled by reading queue history; it is never sent again automatically.
"""
from __future__ import annotations

from datetime import datetime
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
import xml.etree.ElementTree as ET

from app import database as db

ACTIVE = ('reserved', 'planned', 'submitting', 'queued', 'verifying', 'uncertain')


def enabled():
    return (os.getenv('CNMUSE_NGI_ENABLED', '').lower() == 'true'
            or (os.getenv('CNMUSE_NGI_ENABLED', '').lower() == 'staged'
                and db.get_setting('ngi_url_short_enabled', 'false').lower() == 'true'))


def init_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS ngi_publications (
      id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL,
      task_id INTEGER NOT NULL, code TEXT NOT NULL,
      source TEXT NOT NULL UNIQUE, size INTEGER NOT NULL,
      snapshot TEXT NOT NULL, state TEXT NOT NULL,
      prepared TEXT, job_id TEXT UNIQUE, job TEXT,
      evidence TEXT, error TEXT NOT NULL DEFAULT '', prepare_failures INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      UNIQUE(video_id, task_id)
    );
    """)
    if 'prepare_failures' not in {r[1] for r in conn.execute('PRAGMA table_info(ngi_publications)')}:
        conn.execute('ALTER TABLE ngi_publications ADD COLUMN prepare_failures INTEGER NOT NULL DEFAULT 0')


def owns_current(conn, video_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ngi_publications'").fetchone():
        return False
    return bool(conn.execute("""SELECT 1 FROM ngi_publications p
        WHERE p.video_id=? AND p.task_id=(SELECT max(d.id) FROM download_tasks d
          JOIN videos v ON v.code=d.video_code WHERE v.id=p.video_id AND d.status='success')""",
        (video_id,)).fetchone())


def _stamp():
    return datetime.now().isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _update(ident, state, **values):
    allowed = {'prepared', 'job_id', 'job', 'evidence', 'error'}
    if not set(values).issubset(allowed):
        raise ValueError('invalid_native_update')
    with db.get_db() as conn:
        fields = ['state=?', 'updated_at=?'] + [key + '=?' for key in values]
        cursor = conn.execute('UPDATE ngi_publications SET ' + ','.join(fields) + " WHERE id=? AND state NOT IN ('verified','blocked')",
                     [state, _stamp(), *[(_json(v) if key in {'prepared', 'job', 'evidence'} else v)
                                        for key, v in values.items()], ident])
        return cursor.rowcount == 1


def _path(value, root):
    value, root = str(value), str(root).rstrip('/')
    if (not value.startswith(root + '/') or '\\' in value or '\x00' in value
            or any(p in {'.', '..', ''} for p in value.split('/')[1:])):
        raise ValueError('native_path_outside_root')
    return PurePosixPath(value)


def _snapshot(v, task, source, size):
    from app.cd2_client import CD2Client
    return {'video_id': v['id'], 'code': v['code'], 'task_id': task['id'],
            'detail_url': v['detail_url'], 'magnet': CD2Client.magnet_identity(v['magnet']),
            'source': source, 'size': size, 'staging_folder': task['staging_folder']}


def _transfer_matches(v, task):
    """The accepted file must belong to the currently selected resource."""
    from app.cd2_client import CD2Client
    selected = CD2Client.magnet_identity(v['magnet'] or '')
    accepted = CD2Client.magnet_identity(task['magnet'] or '')
    return bool(selected and accepted and selected == accepted)


def _generation(conn, snap):
    v = conn.execute('SELECT * FROM videos WHERE id=?', (snap['video_id'],)).fetchone()
    task = conn.execute("SELECT * FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1",
                        (snap['code'],)).fetchone()
    if not v or not task or not _transfer_matches(v, task):
        return False
    return _snapshot(v, task, snap['source'], snap['size']) == snap


def _review_transfer_mismatch(video_id, expected_task_id):
    """Block a stale accepted transfer before either automatic route publishes.

    A normal source rescan can update videos.magnet while an older accepted
    task still owns a staging folder. This is a local identity check only;
    metadata fetches cannot prove that the old file is the new resource.
    """
    changed = False
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        v = conn.execute('SELECT * FROM videos WHERE id=?', (video_id,)).fetchone()
        task = conn.execute("SELECT * FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1",
                            (v['code'],)).fetchone() if v else None
        if (v and task and task['id'] == expected_task_id
                and v['download_status'] == 'success' and v['mdc_status'] == 'pending'
                and not _transfer_matches(v, task)):
            conn.execute("UPDATE videos SET mdc_status='metadata_conflict',updated_at=? WHERE id=?",
                         (_stamp(), video_id))
            changed = True
            code = v['code']
    if changed:
        db.log_event('WARNING', f"[{code}] 当前资源与已接受转存任务不一致，已暂停自动发布并保留原文件", 'mdcng')
    return changed


def _current(conn, snap):
    from app.source_review import assert_source_usable
    v = conn.execute('SELECT mdc_status FROM videos WHERE id=?', (snap['video_id'],)).fetchone()
    if not v or v['mdc_status'] not in {'pending', 'ready_for_mdc'} or not _generation(conn, snap):
        return False
    assert_source_usable(conn, snap['code'])
    return True


def _file_size(cd2, path):
    from clouddrive.proto import CloudDrive_pb2
    path = PurePosixPath(path)
    found = []
    client = cd2._get_grpc_client()
    for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=str(path.parent), forceRefresh=True)):
        for item in reply.subFiles:
            if item.name == path.name and item.fileType != 0:
                found.append(int(item.size))
    return found[0] if len(found) == 1 else None


def _local_metadata(path):
    prefix = os.environ['CNMUSE_NGI_METADATA_PREFIX'].rstrip('/')
    rel = _path(path, prefix).relative_to(prefix)
    root = Path(os.environ['CNMUSE_MDC_NFO_ROOT']).resolve(strict=True)
    candidate = root / rel
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('native_output_symlink')
    if not candidate.resolve().is_relative_to(root):
        raise ValueError('native_output_escape')
    return candidate


def verify_outputs(row, prepared, job, cd2):
    """Read real media via CD2 and real metadata from the read-only mount."""
    from PIL import Image
    from app.mdc_verification import verify_callback_evidence
    plan = prepared['plan']
    if job.get('status') != 'succeeded' or not job.get('operation_id'):
        raise ValueError('native_job_not_completed')
    result = job.get('result') or {}
    for key in ('source', 'video', 'nfo', 'mode', 'automatic_metadata'):
        if job.get(key) != plan.get(key) or result.get(key) != plan.get(key):
            raise ValueError('native_job_binding_changed')
    snap = json.loads(row['snapshot'])
    cloud_prefix = os.environ['CNMUSE_NGI_DRIVE_PREFIX'].rstrip('/')
    cd2_prefix = os.environ['CNMUSE_NGI_CD2_PREFIX'].rstrip('/')
    target = cd2_prefix + '/' + str(_path(plan['video'], cloud_prefix).relative_to(cloud_prefix))
    if _file_size(cd2, target) != snap['size']:
        raise ValueError('native_video_missing_or_changed')
    nfo = _local_metadata(plan['nfo'])
    raw = nfo.read_bytes()
    if not 0 < len(raw) <= 2 * 1024 * 1024:
        raise ValueError('native_nfo_size_invalid')
    if verify_callback_evidence(row['code'], raw.decode('utf-8-sig')).status != 'verified':
        raise ValueError('native_nfo_identity_conflict')
    tree = ET.fromstring(raw)
    preview = result.get('nfo_preview')
    if (not isinstance(preview, str) or not preview
            or ET.canonicalize(xml_data=raw.decode('utf-8-sig'), strip_text=True)
            != ET.canonicalize(xml_data=preview, strip_text=True)):
        raise ValueError('native_nfo_content_conflict')
    expected = prepared['metadata']['data']['review']['presentation']['metadata']
    if (tree.findtext('website') != snap['detail_url']
            or tree.findtext('studio') != expected['studio']
            or tree.findtext('premiered') != expected['release']
            or [a.findtext('name') for a in tree.findall('actor')] != expected['actors']):
        raise ValueError('native_nfo_fields_conflict')
    actual_assets = result.get('assets') or []
    images = []
    for kind in ('poster', 'thumb', 'fanart'):
        assets = [a for a in actual_assets if a.get('kind') == kind]
        if len(assets) != 1:
            raise ValueError('native_image_missing')
        asset = assets[0]
        path = _local_metadata(asset['target'])
        if path.stat().st_size != asset.get('bytes'):
            raise ValueError('native_image_size_conflict')
        with Image.open(path) as image:
            if image.size != (asset.get('width'), asset.get('height')):
                raise ValueError('native_image_dimensions_conflict')
            image.verify()
        images.append({'kind': kind, 'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    return {'operation_id': job['operation_id'], 'video': target, 'size': snap['size'],
            'nfo_sha256': hashlib.sha256(raw).hexdigest(), 'images': images}


def publish_stream_index(row, prepared, evidence):
    """Install the missing native STRM with a durable intent and no overwrite."""
    plan = prepared['plan']
    read_path = _local_metadata(plan['nfo']).with_suffix('.strm')
    read_root = Path(os.environ['CNMUSE_MDC_NFO_ROOT']).resolve(strict=True)
    write_root = Path(os.environ['CNMUSE_PUBLICATION_OUTPUT_ROOT']).resolve(strict=True)
    path = write_root / read_path.relative_to(read_root)
    current = write_root
    for part in path.relative_to(write_root).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('native_stream_symlink')
    if not path.resolve().is_relative_to(write_root) or path.is_symlink():
        raise ValueError('native_stream_escape')
    data = (plan['video'] + '\n').encode()
    proof = dict(evidence, strm_path=str(path), strm_sha256=hashlib.sha256(data).hexdigest())

    def committed_proof():
        # The local STRM generator may win the no-clobber race with a valid
        # single-line index that omits LF. Preserve its bytes and fingerprint
        # them, while still rejecting any other target or additional line.
        if path.is_symlink():
            raise ValueError('native_stream_symlink')
        raw = path.read_bytes()
        text = raw[3:] if raw.startswith(b'\xef\xbb\xbf') else raw
        target = plan['video'].encode()
        if text not in (target, target + b'\n', target + b'\r\n'):
            raise ValueError('native_stream_index_conflict')
        if read_path.read_bytes() != raw:
            raise ValueError('native_stream_mount_mismatch')
        return dict(proof, strm_sha256=hashlib.sha256(raw).hexdigest())

    if path.exists():
        proof = committed_proof()
        _update(row['id'], 'verifying', evidence=proof)
        return proof
    _update(row['id'], 'verifying', evidence=proof)
    descriptor, temporary = tempfile.mkstemp(prefix='.cnmuse-ngi-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            committed_proof()
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(temporary)
    proof = committed_proof()
    _update(row['id'], 'verifying', evidence=proof)
    return proof


def reconcile(client, cd2):
    with db.get_db() as conn:
        init_schema(conn)
        rows = [dict(r) for r in conn.execute("SELECT * FROM ngi_publications WHERE state NOT IN ('verified','blocked') ORDER BY id")]
    for row in rows:
        try:
            prepared = json.loads(row['prepared']) if row['prepared'] else None
            if row['state'] in {'reserved', 'planned'}:
                # Restart before any enqueue is safe to resume through the
                # same reservation. Metadata/plan calls cannot move media.
                _submit(row, client, cd2)
                return True
            if not prepared:
                _update(row['id'], 'blocked', error='missing_durable_plan')
                return True
            job = client.get_job(row['job_id'], expected_plan=prepared['plan']) if row['job_id'] else client.find_job(prepared['plan'])
            if not job:
                if (datetime.now() - datetime.fromisoformat(row['created_at'])).total_seconds() > 1800:
                    _block(row, 'enqueue_result_unknown_requires_review_no_replay')
                else:
                    _update(row['id'], 'uncertain', error='enqueue_result_unknown_no_replay')
                return True
            _update(row['id'], 'queued', job_id=job['id'], job=job)
            if job['status'] in {'failed', 'cancelled', 'interrupted'}:
                _block(row, 'native_job_failed')
            elif job['status'] == 'succeeded':
                evidence = verify_outputs(row, prepared, job, cd2)
                with db.get_db() as conn:
                    if not _current(conn, json.loads(row['snapshot'])):
                        raise ValueError('native_resource_generation_changed')
                evidence = publish_stream_index(row, prepared, evidence)
                with db.get_db() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    if not _current(conn, json.loads(row['snapshot'])):
                        raise ValueError('native_resource_generation_changed')
                    conn.execute("UPDATE ngi_publications SET state='verified',evidence=?,updated_at=? WHERE id=?",
                                 (_json(evidence), _stamp(), row['id']))
                    conn.execute("UPDATE videos SET mdc_status='success',updated_at=? WHERE id=?", (_stamp(), row['video_id']))
                    db.enqueue_background_job('emby_refresh', dedupe_key='emby_refresh', conn=conn)
                from app.mdc_publish_gate import release_publish_slot
                release_publish_slot(row['code'])
                db.log_event('INFO', f"[{row['code']}] 准确 URL 原生任务、视频、NFO、图片和索引已核验", 'mdcng')
            return True
        except OSError:
            # FUSE/read-only metadata mounts may become visible after the job.
            # Only reads and the no-clobber index installation are retried.
            if (datetime.now() - datetime.fromisoformat(row['created_at'])).total_seconds() > 1800:
                _block(row, 'native_outputs_unavailable_requires_review')
            return True
        except (ValueError, KeyError) as exc:
            # A verification failure never triggers a second external write.
            if row['state'] in {'reserved', 'planned'}:
                _prepare_error(row, exc)
            else:
                _block(row, type(exc).__name__ + '_verification_requires_review')
            return True
        except Exception as exc:
            # Transport errors retain the durable owner and are read back later.
            from app.ngi_client import NGiError
            if row['state'] in {'reserved', 'planned'}:
                _prepare_error(row, exc)
            elif isinstance(exc, NGiError) and exc.code not in {'native_transport_error', 'native_http_error'}:
                _block(row, exc.code + '_requires_review')
            else:
                _prepare_error(row, exc)
            return True
    return False


def _block(row, error):
    if not _update(row['id'], 'blocked', error=error):
        return
    with db.get_db() as conn:
        if _generation(conn, json.loads(row['snapshot'])):
            conn.execute("UPDATE videos SET mdc_status='metadata_conflict',updated_at=? WHERE id=? AND mdc_status IN ('pending','ready_for_mdc')",
                         (_stamp(), row['video_id']))
    from app.mdc_publish_gate import release_publish_slot
    release_publish_slot(row['code'])
    db.log_event('WARNING', f"[{row['code']}] URL 原生处理待核查：{error}；保留永久提交记录", 'mdcng')


def _prepare_error(row, exc):
    """Bound harmless metadata retries; never repeat a possibly sent enqueue."""
    from app.ngi_client import NGiError
    with db.get_db() as conn:
        current = conn.execute('SELECT state,prepare_failures FROM ngi_publications WHERE id=?', (row['id'],)).fetchone()
        if not current or current['state'] not in {'reserved', 'planned'}:
            return
        count = current['prepare_failures'] + 1
        conn.execute('UPDATE ngi_publications SET prepare_failures=?,updated_at=? WHERE id=?', (count,_stamp(),row['id']))
    transient = isinstance(exc, NGiError) and (exc.code == 'native_transport_error' or (exc.status or 0) >= 500)
    if not transient or count >= 3:
        _block(row, (exc.code if isinstance(exc, NGiError) else 'native_prepare_error') + '_requires_review')


def _submit(row, client, cd2):
    snap = json.loads(row['snapshot'])
    with db.get_db() as conn:
        state = conn.execute('SELECT state FROM ngi_publications WHERE id=?', (row['id'],)).fetchone()
        if not state or state[0] not in {'reserved', 'planned'}:
            return
        if not _current(conn, snap):
            raise ValueError('native_generation_changed_before_plan')
    source_cd2 = os.environ['CNMUSE_NGI_CD2_PREFIX'].rstrip('/') + '/' + str(
        _path(snap['source'], os.environ['CNMUSE_NGI_DRIVE_PREFIX']).relative_to(os.environ['CNMUSE_NGI_DRIVE_PREFIX']))
    if _file_size(cd2, source_cd2) != snap['size']:
        raise ValueError('native_source_changed')
    attributes = client.short_file_attributes(row['source'], row['code'])
    prepared = client.prepare_plan(row['code'], snap['detail_url'], row['source'], file_attributes=attributes)
    if _file_size(cd2, source_cd2) != snap['size']:
        raise ValueError('native_source_changed_after_plan')
    # Do not submit a stale or changed resource after a slow source fetch.
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _current(conn, snap):
            raise ValueError('native_generation_changed_before_enqueue')
        conn.execute("UPDATE ngi_publications SET state='submitting',prepared=?,updated_at=? WHERE id=? AND state IN ('reserved','planned')",
                     (_json(prepared), _stamp(), row['id']))
        if conn.execute('SELECT changes()').fetchone()[0] != 1:
            return
    job = client.enqueue(prepared)
    _update(row['id'], 'queued', job_id=job['id'], job=job)


@contextmanager
def _process_slot():
    path = Path(db.DB_PATH).parent / '.ngi-pipeline.lock'
    with path.open('a') as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def advance():
    """Return whether the native channel owns work; called under bridge lock."""
    if not enabled():
        return False
    # All web workers share the same mounted data directory. An OS lock is
    # released on process death, while the SQLite intent survives that death.
    with _process_slot() as acquired:
        return _advance() if acquired else True


def _advance():
    from app.ngi_client import NGiClient
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import try_acquire_publish_slot, release_publish_slot, mark_publish_started
    client, cd2 = NGiClient.from_environment(), CD2Client()
    if reconcile(client, cd2):
        return True
    if db.has_queued_manual_publication():
        return True
    with db.get_db() as conn:
        rows = [dict(r) for r in conn.execute("""SELECT v.* FROM videos v
          WHERE v.download_status='success' AND v.mdc_status='pending' AND COALESCE(v.in_emby,0)=0
            AND v.source='madouqu' AND COALESCE(v.media_type,'movie')='movie'
            AND NOT EXISTS(SELECT 1 FROM ngi_publications p WHERE p.video_id=v.id
              AND p.task_id=(SELECT max(d.id) FROM download_tasks d WHERE d.video_code=v.code AND d.status='success'))
            AND NOT EXISTS(SELECT 1 FROM video_resource_batches b WHERE b.video_code=v.code AND b.state='review')
          ORDER BY v.id DESC""")]
    # Structural parsing already works for ordinary codes. Filter before the
    # bounded probe batch so newer ordinary works cannot starve a short ID.
    rows = [v for v in rows if re.fullmatch(r'[A-Za-z]{1,12}-?\d{1,2}', v['code'])][:5]
    for v in rows:
        with db.get_db() as conn:
            task = conn.execute("SELECT * FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (v['code'],)).fetchone()
        if not task or not task['staging_folder']:
            continue
        if not _transfer_matches(v, task):
            _review_transfer_mismatch(v['id'], task['id'])
            return True
        source_root = os.environ['CNMUSE_NGI_SOURCE_PREFIX'].rstrip('/')
        drive, cloud = os.environ['CNMUSE_NGI_DRIVE_PREFIX'].rstrip('/'), os.environ['CNMUSE_NGI_CD2_PREFIX'].rstrip('/')
        stage = drive + '/' + str(_path(task['staging_folder'], cloud).relative_to(cloud))
        _path(stage + '/placeholder', source_root)
        inspected = cd2.inspect_main_video_candidates(task['staging_folder'], preserve_physical=True)
        if not inspected.get('success') or len(inspected.get('candidates') or []) != 1:
            continue
        candidate = inspected['candidates'][0]
        source = str(_path(stage + '/' + candidate['path'], source_root))
        snap = _snapshot(v, task, source, candidate['size'])
        slot = try_acquire_publish_slot(v['code'])
        if not slot.get('acquired'):
            return True
        try:
            with db.get_db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                if not _current(conn, snap):
                    conn.execute('COMMIT')
                    release_publish_slot(v['code'], notify=False)
                    _review_transfer_mismatch(v['id'], task['id'])
                    return True
                now = _stamp()
                conn.execute("""INSERT INTO ngi_publications(video_id,task_id,code,source,size,snapshot,state,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,'reserved',?,?)""", (v['id'],task['id'],v['code'],source,candidate['size'],_json(snap),now,now))
                ident = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
                conn.execute("UPDATE videos SET mdc_status='ready_for_mdc',updated_at=? WHERE id=?", (now,v['id']))
            mark_publish_started(v['code'])
            with db.get_db() as conn:
                row = dict(conn.execute('SELECT * FROM ngi_publications WHERE id=?',(ident,)).fetchone())
            try:
                _submit(row, client, cd2)
            except Exception as exc:
                # State and exact plan already distinguish safe prepare retries
                # from uncertain submissions on the next scheduler scan.
                _prepare_error(row, exc)
            return True
        except sqlite3.IntegrityError:
            release_publish_slot(v['code'], notify=False)
            return True
    return False
