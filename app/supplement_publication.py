"""Explicit, journalled publication of reviewed supplements into a verified movie.

Review is never publication. A plan pins physical files, metadata and the current
main resource before a separate confirmation queues any filesystem operation.
MDC is deliberately bypassed: the existing verified movie metadata is retained.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import PurePosixPath
import re
import uuid

from app.cd2_client import CD2Client
from app.database import get_db

_JSON = ('manifest', 'journal')
ACTIVE = ('queued', 'publishing', 'needs_review')
FINISHED = ('files_published', 'library_confirmed')


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _hash(value):
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def init_schema(conn):
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS supplement_publications (
        id TEXT PRIMARY KEY,
        video_id INTEGER NOT NULL REFERENCES videos(id),
        batch_id INTEGER NOT NULL REFERENCES supplement_batches(id),
        request_key TEXT NOT NULL UNIQUE,
        revision TEXT NOT NULL,
        kind TEXT NOT NULL,
        layout TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'draft',
        manifest TEXT NOT NULL,
        journal TEXT NOT NULL DEFAULT '{}',
        job_id INTEGER,
        error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_supplement_publication_video ON supplement_publications(video_id,created_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_supplement_publication_active ON supplement_publications(video_id)
      WHERE state IN ('queued','publishing','needs_review');
    ''')


def _row(conn, code, publication_id):
    row = conn.execute('''SELECT p.* FROM supplement_publications p JOIN videos v ON v.id=p.video_id
                         WHERE v.code=? AND p.id=?''', (code, publication_id)).fetchone()
    if not row:
        raise ValueError('发布记录不存在')
    result = dict(row)
    for name in _JSON:
        result[name] = json.loads(result[name])
    if result['state'] == 'queued' and result['job_id']:
        job = conn.execute('SELECT status FROM background_jobs WHERE id=?', (result['job_id'],)).fetchone()
        if job and job['status'] == 'failed':
            result['state'] = 'needs_review'
            result['error'] = '原发布任务已停止，请核查原计划后明确继续'
    return result


def _batch(conn, code, batch_id):
    video = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
    if not video:
        raise ValueError('影片不存在')
    batch = conn.execute('SELECT * FROM supplement_batches WHERE id=? AND video_id=?', (batch_id, video['id'])).fetchone()
    if not batch:
        raise ValueError('补充批次不存在')
    from app.supplemental_resources import _members
    return dict(video), dict(batch), _members(conn, batch_id)


def _published_nfos(conn, video_id):
    """Exact NFO ownership left by completed publications of this movie."""
    records = {}
    for row in conn.execute('''SELECT manifest FROM supplement_publications
            WHERE video_id=? AND state IN ('files_published','library_confirmed')''', (video_id,)):
        manifest = json.loads(row['manifest'])
        for item in (manifest.get('sidecars') or {}).get('files') or []:
            if item.get('kind') == 'nfo':
                record = {'path': item['path'], 'token': item['token']}
                records[_dump(record)] = record
    return [records[key] for key in sorted(records)]


def _anchor(code):
    """Only a completed MDC task plus identity-bearing NFO establishes a target."""
    from app.primary_resource_preview import _context, _mdc_outputs
    context = _context(code)
    if not context['video'].get('in_emby') or context['video'].get('mdc_status') != 'success':
        raise ValueError('请先完成原片的刮削和 Emby 入库确认，再发布补充文件')
    outputs, proof, _ = _mdc_outputs(context)
    if not outputs or not proof or proof.get('unavailable'):
        raise ValueError('尚未核验原片的最终目录及 NFO，请先完成原片入库并刷新原资源')
    paths = sorted({item['root'] + '/' + item['exact_path'] for item in outputs},
                   key=lambda path: tuple(int(part) if part.isdecimal() else part.casefold()
                                          for part in re.split(r'(\d+)', path)))
    with get_db() as conn:
        previous = conn.execute('''SELECT manifest FROM supplement_publications
            WHERE video_id=? AND kind='replace' AND state IN ('files_published','library_confirmed')
            ORDER BY created_at DESC,id DESC LIMIT 1''', (context['video']['id'],)).fetchone()
        published_nfos = _published_nfos(conn, context['video']['id'])
    if previous:
        previous_manifest = json.loads(previous['manifest'])
        paths = previous_manifest['video_targets']
    else:
        previous_manifest = None
    if not 1 <= len(paths) <= 50 or len({str(PurePosixPath(path).parent) for path in paths}) != 1:
        raise ValueError('原主资源目录不唯一，请先核查原资源')
    video = context['video']
    main = {key: video.get(key) for key in ('id', 'code', 'magnet', 'mdc_parser_code', 'mdc_override_saved_at', 'media_type')}
    if main.get('media_type') == 'collection':
        raise ValueError('合集请先分配到具体作品，再发布补充文件')
    mappings = _mdc_sources(code)
    result = {'main': main, 'paths': paths, 'proof': proof, 'mappings': mappings}
    if published_nfos:
        result['published_nfos'] = published_nfos
    if previous_manifest:
        result['template_override'] = previous_manifest['sidecars']['reusable_template']
    return result


def active_primary_paths(conn, video_id):
    row = conn.execute('''SELECT manifest FROM supplement_publications WHERE video_id=? AND kind='replace'
        AND state IN ('files_published','library_confirmed') ORDER BY created_at DESC,id DESC LIMIT 1''', (video_id,)).fetchone()
    return json.loads(row['manifest'])['video_targets'] if row else []


def _primary_files(code, *, anchor=None, cd2=None):
    """Expose opaque references to the exact, verified active originals only."""
    from app.published_file_ops import inspect_files
    anchor = anchor or _anchor(code)
    tokens = inspect_files(cd2 or CD2Client(), anchor['paths'])
    candidates, indexed = [], {}
    for path, token in zip(anchor['paths'], tokens):
        if type(token.get('size')) is not int or token['size'] <= 0:
            raise ValueError('原主视频大小尚未核验，请重新核查原资源')
        ident = _hash(['primary', anchor, path, token])
        candidate = {'id': ident, 'name': PurePosixPath(path).name, 'size': token['size'],
                     'source_label': '已入库原主资源'}
        candidates.append(candidate)
        indexed[ident] = {'candidate': candidate, 'path': path, 'token': token}
    if len(candidates) != len(anchor['paths']):
        raise ValueError('原主视频未能全部核验，请重新核查原资源')
    return {'candidates': candidates, 'error': ''}, indexed


def _active_provenance(conn, video_id):
    """Track reviewed sources still represented by the current primary files.

    Only the latest completed replacement establishes the active generation.
    Ordinary replacements therefore drop provenance for removed content;
    merges carry each retained primary file's own exact source references.
    """
    row = conn.execute('''SELECT manifest FROM supplement_publications
        WHERE video_id=? AND kind='replace' AND state IN ('files_published','library_confirmed')
        ORDER BY created_at DESC,id DESC LIMIT 1''', (video_id,)).fetchone()
    if not row:
        return {}
    manifest = json.loads(row['manifest'])
    result = {}
    for target, entry in zip(manifest.get('video_targets') or [], manifest.get('selection') or []):
        refs = entry.get('provenance') or []
        if entry.get('origin') != 'primary' and 'member_id' in entry and 'path' in entry:
            refs = [{'member_id': entry['member_id'], 'path': entry['path']}]
        normalized = []
        for ref in refs:
            if (not isinstance(ref, dict) or set(ref) != {'member_id', 'path'}
                    or type(ref['member_id']) is not int or ref['member_id'] <= 0
                    or not isinstance(ref['path'], str)):
                raise ValueError('原主资源来源记录不可核验，请先核查发布记录')
            if ref not in normalized:
                normalized.append(ref)
        result[target] = normalized
    return result


def _references(selected, *, merge):
    if not isinstance(selected, list) or not 1 <= len(selected) <= 50:
        raise ValueError('请选择 1–50 个已审核的视频')
    for ref in selected:
        if not isinstance(ref, dict):
            raise ValueError('发布文件引用无效')
        if set(ref) == {'primary_id'}:
            if not merge or not isinstance(ref['primary_id'], str) or not re.fullmatch(r'[a-f0-9]{64}', ref['primary_id']):
                raise ValueError('原片只能通过合并分段发布，请重新核查')
        elif set(ref) == {'member_id', 'path'}:
            if type(ref['member_id']) is not int or ref['member_id'] <= 0 or not isinstance(ref['path'], str):
                raise ValueError('补充文件引用无效')
        else:
            raise ValueError('文件引用不能混用原片编号和补充路径')
    return [ref for ref in selected if 'member_id' in ref]


def listing(code, batch_id=None):
    from app.supplemental_resources import snapshot
    with get_db() as conn:
        video = conn.execute('SELECT id FROM videos WHERE code=?', (code,)).fetchone()
        if not video:
            raise ValueError('影片不存在')
        batches = [dict(row) for row in conn.execute('SELECT id,state,created_at FROM supplement_batches WHERE video_id=? ORDER BY id DESC', (video['id'],))]
        plans = [_row(conn, code, row['id']) for row in conn.execute('SELECT id FROM supplement_publications WHERE video_id=? ORDER BY created_at DESC,id DESC', (video['id'],))]
        provenance = _active_provenance(conn, video['id'])
    incorporated = {(ref['member_id'], ref['path']) for refs in provenance.values() for ref in refs}
    selected = batch_id or next((row['id'] for row in batches if row['state'] == 'reviewed'), None)
    resources = snapshot(code, inspect=True, batch_id=selected) if selected else None
    if resources:
        for member in resources.get('resources') or []:
            member['candidates'] = [{**candidate,
                'incorporated': (member['id'], candidate['path']) in incorporated}
                for candidate in member.get('candidates') or []]
    try:
        primary, _ = _primary_files(code)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        primary = {'candidates': [], 'error': str(exc) if isinstance(exc, ValueError)
                   else '暂时无法核验已入库原片，请重新核查原主资源'}
    return {'success': True, 'batches': batches, 'supplements': resources, 'publications': plans,
            'primary_files': primary, 'incorporated_files': [
                {'member_id': member_id, 'path': path} for member_id, path in sorted(incorporated)]}


def prepare(code, *, batch_id, revision, selected, kind, layout):
    from app.supplement_selection import build_selection
    from app.supplemental_resources import _revision
    from app.published_file_ops import inspect_files
    from app.publication_sidecars import build_sidecars, validate_sidecars, SidecarError
    from app.resource_replacement import replacement_window
    from app.source_resources import _assert_idle
    if kind not in {'supplement', 'replace', 'merge_parts'} or layout not in {'single', 'parts'}:
        raise ValueError('发布方式无效')
    merge = kind == 'merge_parts'
    if merge and layout != 'parts':
        raise ValueError('与原片合并时必须按连续分段发布')
    supplement_refs = _references(selected, merge=merge)
    if merge and not supplement_refs:
        raise ValueError('合并分段至少选择一个已审核补充视频')
    with replacement_window('后台正在操作资源，请稍后生成发布确认'):
        with get_db() as conn:
            video, batch, members = _batch(conn, code, batch_id)
            _assert_idle(conn, code, transfers=True)
            provenance = _active_provenance(conn, video['id'])
        incorporated = {(ref['member_id'], ref['path']) for refs in provenance.values() for ref in refs}
        if kind != 'replace' and any((ref['member_id'], ref['path']) in incorporated for ref in supplement_refs):
            raise ValueError('所选补充视频已整合在当前原片中，请直接调整原片分段，勿重复添加')
        if _revision(batch, members) != revision:
            raise ValueError('审核记录已变化，请重新加载补充批次')
        cd2 = CD2Client()
        candidates = {}
        for member in members:
            if any(ref['member_id'] == member['id'] for ref in supplement_refs):
                result = cd2.inspect_main_video_candidates(member['staging_folder'], preserve_physical=True)
                if not result.get('success'):
                    raise ValueError('所选补充文件尚未核验落盘，请稍后刷新')
                candidates[member['id']] = result.get('candidates') or []
        supplement_selection = build_selection(batch, members, supplement_refs,
            mode=('single' if len(supplement_refs) == 1 else 'parts') if merge else layout,
            candidates_by_member=candidates)
        anchor = _anchor(code)
        if batch['base_identity'] != CD2Client.magnet_identity(anchor['main']['magnet'] or ''):
            raise ValueError('原主链接已变化，请重新审核当前资源')
        old_tokens = inspect_files(cd2, anchor['paths'])
        if merge and (len(old_tokens) != len(anchor['paths'])
                or any(type(token.get('size')) is not int or token['size'] <= 0 for token in old_tokens)):
            raise ValueError('原主视频未能全部核验，请重新核查原资源')
        supplement_paths = [item['staging_folder'].rstrip('/') + '/' + item['path'] for item in supplement_selection]
        supplement_tokens = inspect_files(cd2, supplement_paths)
        if any(int(token['size']) != item['size'] for token, item in zip(supplement_tokens, supplement_selection)):
            raise ValueError('所选文件已变化，请重新预览审核')
        selection, source_paths, source_tokens = supplement_selection, supplement_paths, supplement_tokens
        if merge:
            # Derive the same public IDs from this one fresh, pinned read.
            primary = {_hash(['primary', anchor, path, token]): (path, token)
                       for path, token in zip(anchor['paths'], old_tokens)}
            chosen_primary = [ref['primary_id'] for ref in selected if 'primary_id' in ref]
            if (len(chosen_primary) != len(primary) or len(set(chosen_primary)) != len(chosen_primary)
                    or set(chosen_primary) != set(primary)):
                raise ValueError('合并分段须保留全部已核验原片各一次；原片已变化时请重新加载')
            by_supplement = {(item['member_id'], item['path']): (item, path, token)
                for item, path, token in zip(supplement_selection, supplement_paths, supplement_tokens)}
            selection, source_paths, source_tokens = [], [], []
            for ref in selected:
                if 'primary_id' in ref:
                    path, token = primary[ref['primary_id']]
                    item = {'origin': 'primary', 'primary_id': ref['primary_id'], 'path': path,
                            'size': token['size'], 'token': token, 'provenance': provenance.get(path, [])}
                else:
                    original, path, token = by_supplement[(ref['member_id'], ref['path'])]
                    item = {**original, 'origin': 'supplement', 'token': token,
                            'provenance': [{'member_id': original['member_id'], 'path': original['path']}]}
                selection.append(item); source_paths.append(path); source_tokens.append(token)
            if len(set(path.casefold() for path in source_paths)) != len(source_paths):
                raise ValueError('同一个视频不能重复发布为多个分段')
        request_key = _hash([code, batch_id, revision, selected, kind, layout, anchor, source_tokens, old_tokens])
        superseded = None
        with get_db() as conn:
            prior = conn.execute('SELECT id FROM supplement_publications WHERE request_key=?', (request_key,)).fetchone()
            if prior:
                prior_plan = _row(conn, code, prior['id'])
                try:
                    validate_sidecars(prior_plan['manifest']['sidecars'], prior_plan['journal'])
                except SidecarError:
                    if prior_plan['state'] != 'draft' or prior_plan['journal']:
                        raise
                    superseded = prior['id']
                else:
                    return {'success': True, 'publication': prior_plan}
        publication_id = uuid.uuid4().hex
        folder = str(PurePosixPath(anchor['paths'][0]).parent)
        stem = re.sub(r'(?i)(?:[-_. ]+(?:cd|disc|disk|part)[-_ ]*\d+)$', '', PurePosixPath(anchor['paths'][0]).stem)
        if kind == 'supplement':
            stem += ' - CNMuse-' + publication_id[:10]
        video_targets = [folder + '/' + stem + (f'-cd{index + 1}' if layout == 'parts' else '')
                         + PurePosixPath(item['path']).suffix.lower() for index, item in enumerate(selection)]
        if len({path.casefold() for path in video_targets}) != len(video_targets):
            raise ValueError('发布文件名冲突')
        if not merge and set(source_paths) & set(video_targets):
            raise ValueError('补充暂存目录与发布目录重叠')
        CD2Client.validate_staging_template(batch['root'], folder, require_code=False)
        sources = [{'path': path, 'token': token} for path, token in zip(source_paths, source_tokens)]
        targets = list(video_targets)
        manifest = {'code': code, 'anchor': anchor, 'batch_revision': revision, 'selection': selection,
                    'sources': sources, 'old_files': [{'path': p, 'token': t} for p, t in zip(anchor['paths'], old_tokens)],
                    'targets': targets, 'video_targets': video_targets,
                    'prepare_root': batch['root'] + '/publication-' + publication_id,
                    'archive_root': batch['root'] + '/retained-original-' + publication_id,
                    'emby_item_id': video.get('emby_item_id'), 'expected_emby_paths': []}
        persisted_kind = 'replace' if merge else kind
        if merge:
            manifest['operation'] = 'merge_parts'
        manifest['sidecars'] = build_sidecars(anchor, video_targets, publication_id, persisted_kind)
        # Capture an exact path mapping while the old main is still present.
        manifest['expected_emby_paths'] = _emby_mapping(manifest)
        if not manifest['expected_emby_paths']:
            raise ValueError('Emby 原片的精确媒体路径尚未核验，请同步媒体库后重试')
        stamp = datetime.now().isoformat()
        plan_revision = _hash([publication_id, manifest, persisted_kind, layout])
        with get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            _, latest, latest_members = _batch(conn, code, batch_id)
            if _revision(latest, latest_members) != revision:
                raise ValueError('审核记录已变化，请重新生成发布确认')
            if superseded:
                conn.execute('''UPDATE supplement_publications SET request_key=?,error=?,updated_at=?
                    WHERE id=? AND state='draft' AND journal='{}' ''',
                    (_hash([request_key, superseded, 'superseded']), '原计划的索引已变化，已重新生成发布确认', stamp, superseded))
            conn.execute('''INSERT INTO supplement_publications
                (id,video_id,batch_id,request_key,revision,kind,layout,manifest,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (publication_id,video['id'],batch_id,request_key,plan_revision,persisted_kind,layout,_dump(manifest),stamp,stamp))
            return {'success': True, 'publication': _row(conn, code, publication_id)}


def _mdc_sources(code):
    from app.primary_resource_preview import _context, _mdc_outputs
    outputs, proof, _ = _mdc_outputs(_context(code))
    records = {PurePosixPath(row['target_path']).name: row['target_path'] for row in proof['records']}
    return [{'host': records[item['exact_path']], 'cloud': item['root'] + '/' + item['exact_path']} for item in outputs]


def _emby_mapping(manifest):
    from app.emby_client import EmbyClient
    item = EmbyClient().get_item_paths(manifest.get('emby_item_id'))
    old = {PurePosixPath(path).stem.casefold() for path in manifest['anchor']['paths']}
    primary = str(item.get('Path') or '')
    paths = [primary] if primary.startswith('/') and PurePosixPath(primary).stem.casefold() in old else [str(source.get('Path') or '') for source in item.get('MediaSources') or []]
    matches = [PurePosixPath(path) for path in paths if path.startswith('/') and PurePosixPath(path).stem.casefold() in old]
    mappings = {(str(path.parent), '.strm' if path.suffix.lower() == '.strm' else '') for path in matches}
    if len(mappings) != 1:
        return []
    parent, extension = mappings.pop()
    main_source_paths = [str(source.get('Path') or '') for source in item.get('MediaSources') or []]
    manifest['original_media_paths'] = [path for path in main_source_paths
        if path.startswith('/') and PurePosixPath(path).stem.casefold() in old]
    media_parents = {str(PurePosixPath(path).parent) for path in main_source_paths
                     if path.startswith('/') and PurePosixPath(path).stem.casefold() in old and PurePosixPath(path).suffix.lower() != '.strm'}
    if len(media_parents) == 1:
        media_parent = media_parents.pop()
        manifest['expected_media_paths'] = [media_parent + '/' + PurePosixPath(path).name for path in manifest['video_targets']]
    manifest['original_emby_paths'] = [parent + '/' + (PurePosixPath(path).stem + extension if extension else PurePosixPath(path).name)
                                       for path in manifest['anchor']['paths']]
    return [parent + '/' + (PurePosixPath(path).stem + extension if extension else PurePosixPath(path).name)
            for path in manifest['video_targets']]


def _validate_review(code, plan):
    from app.supplemental_resources import _revision
    from app.publication_sidecars import validate_sidecars, SidecarError
    with get_db() as conn:
        _, batch, members = _batch(conn, code, plan['batch_id'])
    if batch['state'] != 'reviewed' or _revision(batch, members) != plan['manifest']['batch_revision']:
        raise ValueError('补充审核已变化，请重新生成发布确认')
    if _anchor(code) != plan['manifest']['anchor']:
        raise ValueError('原主资源已变化，请重新生成发布确认')
    try:
        validate_sidecars(plan['manifest']['sidecars'], plan['journal'])
    except SidecarError as exc:
        raise ValueError('原片索引或发布位置已变化，请重新生成发布确认') from exc


def queue(code, publication_id, revision, confirmed, *, resume=False):
    from app.resource_replacement import replacement_window
    from app.database import enqueue_background_job
    from app.source_resources import _assert_idle
    if confirmed is not True:
        raise ValueError('请明确确认发布方式、顺序及旧版保留位置')
    with replacement_window():
        with get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            plan = _row(conn, code, publication_id)
            if plan['revision'] != revision:
                raise ValueError('发布确认已变化，请重新生成')
            linked_job = conn.execute('SELECT status FROM background_jobs WHERE id=?', (plan['job_id'],)).fetchone() if plan['job_id'] else None
            if plan['state'] in FINISHED or (plan['state'] in ACTIVE and linked_job and linked_job['status'] in {'queued','running'} and not resume):
                return {'success': True, 'queued': plan['state'] in ACTIVE, 'job_id': plan['job_id'], 'publication': plan}
            if plan['state'] == 'needs_review' and not resume:
                raise ValueError('发布结果待核查，请查看原发布记录后明确继续')
            if plan['state'] == 'queued' and plan['job_id'] and not resume:
                raise ValueError('原发布任务已停止，请刷新发布记录并核查后继续')
            if resume:
                if plan['state'] != 'needs_review':
                    raise ValueError('仅能继续待核查的发布记录')
                job = conn.execute("SELECT 1 FROM background_jobs WHERE id=? AND status IN ('queued','running')", (plan['job_id'],)).fetchone()
                if job:
                    raise ValueError('原发布任务尚未结束，请稍后再核查')
            elif plan['state'] == 'draft':
                _assert_idle(conn, code, transfers=True)
            conn.commit()
        if not plan['journal']:
            _validate_review(code, plan)
        with get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='queued',error='',updated_at=? WHERE id=?", (datetime.now().isoformat(), publication_id))
        # Persistent plan reserves this movie before queuing. A crash here is safe
        # and can be recovered by repeating this explicit confirmation.
        job = enqueue_background_job('publish_supplement', {'code': code, 'publication_id': publication_id}, dedupe_key='publish_supplement:' + publication_id)
        with get_db() as conn:
            conn.execute('UPDATE supplement_publications SET job_id=? WHERE id=?', (job['id'], publication_id))
            return {'success': True, 'queued': True, 'job_id': job['id'], 'publication': _row(conn, code, publication_id)}


def _stop_publication(publication_id, message):
    with get_db() as conn:
        row = conn.execute("SELECT journal FROM supplement_publications WHERE id=? AND state IN ('queued','publishing')", (publication_id,)).fetchone()
        if not row:
            return
        journal = json.loads(row['journal'])
        no_writes = (set(journal) <= {'replacement', 'file_ops', 'sidecars'}
                     and not (journal.get('file_ops') or {}).get('operations')
                     and not (journal.get('sidecars') or {}).get('operations'))
        conn.execute('UPDATE supplement_publications SET state=?,journal=?,error=?,updated_at=? WHERE id=?',
            ('draft' if no_writes else 'needs_review', '{}' if no_writes else row['journal'],
             '首次文件操作前核验失败，未写入文件；请重新生成发布确认' if no_writes else message,
             datetime.now().isoformat(), publication_id))


def execute(code, publication_id):
    from app.published_file_ops import publish_files
    from app.published_resource_swap import replace_files
    from app.publication_sidecars import publish_sidecars, validate_sidecars
    from app.jobs import PublishSlotBusy
    from app.scheduler import _bridge_lock
    if not _bridge_lock.acquire(blocking=False):
        raise PublishSlotBusy({'reason': 'active'})
    try:
        with get_db() as conn:
            plan = _row(conn, code, publication_id)
        if plan['state'] in FINISHED:
            return {'success': True, 'files_published': True}
        if plan['state'] not in {'queued','publishing'}:
            raise ValueError('发布已停止，请核查保留文件及发布记录')
        manifest = plan['manifest']
        if not plan['journal']:
            _validate_review(code, plan)
        validate_sidecars(manifest['sidecars'], plan['journal'])
        def checkpoint(journal):
            with get_db() as conn:
                conn.execute("UPDATE supplement_publications SET state='publishing',journal=?,updated_at=? WHERE id=?", (_dump(journal),datetime.now().isoformat(),publication_id))
        kwargs = dict(publication_id=publication_id, sources=manifest['sources'], targets=manifest['targets'],
                      prepare_root=manifest['prepare_root'], journal=plan['journal'], checkpoint=checkpoint)
        if plan['kind'] == 'replace':
            replacement_kwargs = {'reuse_originals': True} if manifest.get('operation') == 'merge_parts' else {}
            result = replace_files(CD2Client(), old_files=manifest['old_files'], archive_root=manifest['archive_root'],
                                   **kwargs, **replacement_kwargs)
        else:
            result = publish_files(CD2Client(), **kwargs)
        if not result.get('success'):
            _stop_publication(publication_id, '文件操作结果待核查；原暂存和旧版保留，请查看发布记录')
            return {'success': False, 'review_required': True}
        sidecars = publish_sidecars(manifest['sidecars'], plan['journal'], checkpoint)
        if not sidecars.get('success'):
            with get_db() as conn:
                conn.execute("UPDATE supplement_publications SET state='needs_review',error='云端文件已就位，媒体库索引文件待核查；请按原记录继续',updated_at=? WHERE id=?", (datetime.now().isoformat(),publication_id))
            return {'success': False, 'review_required': True}
        with get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published',error='',updated_at=? WHERE id=?", (datetime.now().isoformat(),publication_id))
            from app.notifications import record
            record(conn, f'补充文件已发布：[{code}]', '文件与媒体库索引已核验就位，等待 Emby 完整比对确认入库。',
                   event_type='supplement_published', code=code, dedupe_key='supplement-files:' + publication_id)
        from app.emby_client import EmbyClient
        try:
            EmbyClient().refresh_library()
        except Exception:
            pass  # Files are committed; a refresh failure is never a file retry.
        return {'success': True, 'files_published': True, 'library_pending': True}
    except Exception:
        _stop_publication(publication_id, '发布中断，请核查发布记录；不会自动重放文件写入')
        raise
    finally:
        _bridge_lock.release()


def reconcile_library(conn, items):
    """Called only after a complete Emby fetch, never after a refresh request."""
    from app.publication_verification import match_publication_items
    for row in conn.execute("SELECT * FROM supplement_publications WHERE state IN ('files_published','library_confirmed')").fetchall():
        manifest = json.loads(row['manifest'])
        expected = manifest.get('expected_media_paths') or manifest.get('expected_emby_paths') or []
        match = match_publication_items(items, expected) if expected else {}
        verified = match.get('verified') and (row['kind'] != 'replace' or _replacement_sizes(manifest, items))
        state = 'library_confirmed' if verified else 'files_published'
        if state != row['state']:
            conn.execute('UPDATE supplement_publications SET state=?,updated_at=? WHERE id=?', (state,datetime.now().isoformat(),row['id']))
            if state == 'library_confirmed':
                from app.notifications import record
                record(conn, f"补充版本已确认入库：[{manifest['code']}]", 'Emby 完整比对已确认本次发布的全部精确文件。',
                       event_type='supplement_imported', code=manifest['code'], dedupe_key='supplement-emby:' + row['id'])


def approved_library_items(conn, video_id, items):
    """Exclude only exactly recorded companion paths from primary ambiguity."""
    paths, groups = set(), []
    for row in conn.execute("SELECT manifest FROM supplement_publications WHERE video_id=? AND kind='supplement' AND state IN ('files_published','library_confirmed')", (video_id,)):
        manifest = json.loads(row['manifest'])
        paths.update(manifest.get('expected_emby_paths') or [])
        original_indexes = manifest.get('original_emby_paths') or []
        original_media = manifest.get('original_media_paths') or original_indexes
        if original_media and original_indexes:
            groups.append((set(original_media), original_indexes[0]))
    replacement = conn.execute("""SELECT manifest FROM supplement_publications WHERE video_id=?
        AND kind='replace' AND state IN ('files_published','library_confirmed')
        ORDER BY created_at DESC,id DESC LIMIT 1""", (video_id,)).fetchone()
    if replacement:
        manifest = json.loads(replacement['manifest'])
        indexes = manifest.get('expected_emby_paths') or []
        media = manifest.get('expected_media_paths') or indexes
        groups = [(set(media), indexes[0])] if media and indexes else []
    result = []
    for item in items:
        if item.get('Path') not in paths:
            result.append(item)
            continue
        source_paths = {source.get('Path') for source in item.get('MediaSources') or []}
        canonical = {index for media, index in groups if media <= source_paths}
        if len(canonical) == 1:
            # Emby can choose a version's filename as Item.Path. Retain a
            # grouped item only when its sources contain the exact old main.
            result.append({**item, 'Path': canonical.pop()})
    return result


def _replacement_sizes(manifest, items):
    """A cached old item at the same filename does not prove a new generation."""
    expected = manifest.get('expected_media_paths') or manifest.get('expected_emby_paths') or []
    sizes = [entry['size'] for entry in manifest['selection']]
    old_sizes = {entry['token']['size'] for entry in manifest['old_files']}
    originals = {entry['path']: entry['token'] for entry in manifest['old_files']}
    merge = manifest.get('operation') == 'merge_parts'
    for index, (path, size) in enumerate(zip(expected, sizes)):
        values = {source.get('Size') for item in items for source in item.get('MediaSources') or []
                  if source.get('Path') == path and type(source.get('Size')) is int}
        # STRM installations which do not report media sizes remain pending;
        # the exact file publication is still separately recorded as complete.
        if values != {size}:
            return False
        if merge:
            previous = originals.get(manifest['video_targets'][index])
            source = manifest['selection'][index]
            unchanged = (source.get('origin') == 'primary'
                         and source.get('path') == manifest['video_targets'][index]
                         and source.get('token') == previous)
            # New paths prove all newly added segments. An unchanged original
            # may retain its size. Same-size content changes at an old filename
            # remain pending because a cached Emby item cannot prove the swap.
            if previous and size == previous['size'] and not unchanged:
                return False
        elif size in old_sizes:
            return False
    return len(expected) == len(sizes) and bool(expected)


def replacement_library_item(conn, video_id, items):
    from app.publication_verification import match_publication_items
    row = conn.execute("""SELECT manifest FROM supplement_publications WHERE video_id=? AND kind='replace'
        AND state IN ('files_published','library_confirmed') ORDER BY created_at DESC,id DESC LIMIT 1""", (video_id,)).fetchone()
    if not row:
        return None
    manifest = json.loads(row['manifest'])
    paths = manifest.get('expected_media_paths') or manifest.get('expected_emby_paths') or []
    if not paths:
        return None
    result = match_publication_items(items, paths)
    if result['verified']:
        return result['matches'][0]['item_id']
    return None
