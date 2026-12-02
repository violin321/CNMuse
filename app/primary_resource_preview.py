"""Read-only comparison of the original resource, independent of its review state.

Only server-recorded folders belonging to the current resource are inspected.
The browser receives opaque candidate IDs, never a folder-selection capability.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.cd2_client import CD2Client
from app.database import get_db
from app.mdc_verification import normalize_code, parse_nfo_codes, verify_codes


_CHANGED = '原资源或候选已变化，请刷新原资源后预览'
_HEX = re.compile(r'^[a-f0-9]{64}$')
_VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.ts', '.avi', '.wmv', '.mov', '.flv', '.m4v'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def _context(code):
    with get_db() as conn:
        video = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
        if not video:
            raise ValueError('影片不存在')
        tasks = [dict(row) for row in conn.execute(
            'SELECT * FROM download_tasks WHERE video_code=? ORDER BY id DESC', (code,))]
        batch = conn.execute('SELECT * FROM video_resource_batches WHERE video_code=?', (code,)).fetchone()
        members = [dict(row) for row in conn.execute(
            'SELECT * FROM video_resource_members WHERE video_code=? ORDER BY link_id', (code,))]
        alias = normalize_code(video['mdc_parser_code'])
        alias_owners = sorted(row['code'] for row in conn.execute(
            'SELECT code,mdc_parser_code FROM videos') if alias and alias in {
                normalize_code(row['code']), normalize_code(row['mdc_parser_code'])})
        publications = [dict(row) for row in conn.execute(
            "SELECT id,state,manifest FROM supplement_publications WHERE video_id=? AND kind='replace' ORDER BY created_at,id", (video['id'],))]
    return {'video': dict(video), 'tasks': tasks, 'batch': dict(batch) if batch else None,
            'members': members, 'alias_owners': alias_owners, 'publications': publications}


def _primary_task(context):
    identity = CD2Client.magnet_identity(context['video'].get('magnet') or '')
    return next((task for task in context['tasks'] if task['status'] == 'success' and identity
                 and CD2Client.magnet_identity(task['magnet']) == identity), None)


def _safe_folder(value, code):
    """Avoid legacy actor/library roots even when they were saved as a target.

    A complete code token in the server-recorded path is the narrow evidence
    that permits a recursive inspection. A broad legacy path remains available
    in CD2 itself, but is not searched on behalf of a single movie here.
    """
    root = str(value or '').strip().rstrip('/')
    if (not root.startswith('/') or len(root.split('/')) < 4
            or any(c in root for c in ('\\', '\x00', '\r', '\n'))
            or any(part in {'', '.', '..'} for part in root.split('/')[1:])):
        return ''
    compact = re.escape(str(code or '').strip()).replace(r'\-', '[-_ ]?')
    if not compact or not re.search(r'(?<![a-z0-9])' + compact + r'(?![a-z0-9])', root, re.I):
        return ''
    return root


def _sources(context):
    video, batch, members = context['video'], context['batch'], context['members']
    code = video['code']
    accepted = [task for task in context['tasks'] if task['status'] == 'success']
    primary = _primary_task(context)
    by_id = {task['id']: task for task in accepted}
    selected = [primary] if primary else []
    result, warnings = [], []

    def member_matches_task(member, task):
        if not batch or not task:
            return False
        root = _safe_folder(batch['root'], code)
        stage = _safe_folder(member.get('staging_folder'), code)
        return bool(root and stage and (stage == root or stage.startswith(root + '/'))
                    and stage == _safe_folder(task.get('staging_folder'), code)
                    and str(task.get('dest_folder') or '').rstrip('/') == str(batch['dest_folder']).rstrip('/'))

    # The primary may have been excluded from publication while another member
    # was selected. Its recorded membership still anchors the resource family;
    # included controls only which additional resources may be inspected.
    anchor = next((member for member in members if primary and member['task_id'] == primary['id']
                   and member_matches_task(member, primary)), None)
    batch_is_current = bool(batch and anchor)
    if batch and not batch_is_current:
        warnings.append('原资源批次与当前主链接的关联尚未确认；仅显示当前主任务自身目录，不读取旧批次')
    if batch_is_current:
        for member in members:
            task = by_id.get(member['task_id'])
            if member['included'] and member_matches_task(member, task) and task not in selected:
                selected.append(task)
    seen = set()
    archived = video.get('mdc_status') == 'collection_archived'
    published = bool(video.get('in_emby') or video.get('mdc_status') in {
        'success', 'ready_for_mdc', 'verification_pending', 'metadata_conflict'})

    def add(root, kind, label, *, exclusions=()):
        if not root:
            return
        safe = _safe_folder(root, code)
        if not safe:
            warnings.append(f'{label}缺少可安全核查的本片精确目录，请在 CD2 查看')
            return
        if safe in seen:
            return
        seen.add(safe)
        result.append({'root': safe, 'source_kind': kind, 'source_label': label,
                       'exclusions': sorted(set(exclusions))})

    # Targets precede staging so one archived directory is not listed twice.
    if batch_is_current:
        add(batch['dest_folder'], 'archived' if archived else ('published' if published else 'target'),
            '原资源已归档目录' if archived else ('原资源发布目录' if published else '原资源目标目录（未确认发布）'))
    for task in selected:
        add(task.get('dest_folder'), 'archived' if archived else ('published' if published else 'target'),
            '原资源已归档目录' if archived else ('原资源发布目录' if published else '原资源目标目录（未确认发布）'))
    member_by_task = {member['task_id']: member for member in members
                      if batch_is_current and member_matches_task(member, by_id.get(member['task_id']))}
    all_member_roots = [str(member['staging_folder'] or '').rstrip('/') for member in members]
    for task in selected:
        member = member_by_task.get(task['id'])
        stage = (member['staging_folder'] if member else None) or task.get('staging_folder')
        stage = str(stage or '').rstrip('/')
        exclusions = [root for root in all_member_roots if root and root.startswith(stage + '/')]
        add(stage, 'archived' if archived else 'staging',
            '原资源已归档目录' if archived else ('原主资源暂存候选' if task == primary else '原审核资源暂存候选'),
            exclusions=exclusions)
    if not selected:
        warnings.append('没有与当前原主链接对应的成功转存目录，无法安全定位原资源；请在 Emby 或 CD2 查看')
    return result, list(dict.fromkeys(warnings))


def _absolute_path(value):
    raw = str(value or '')
    if (not raw.startswith('/') or any(c in raw for c in ('\\', '\x00', '\r', '\n'))
            or any(part in {'', '.', '..'} for part in raw.split('/')[1:])):
        raise ValueError('路径不可安全映射')
    return PurePosixPath(raw)


def _moment(value, *, allow_local=False):
    moment = datetime.fromisoformat(str(value or ''))
    if moment.tzinfo is None:
        if not allow_local:
            raise ValueError('MDC 完成记录缺少时区')
        local_zone = os.environ.get('TZ', '').strip()
        moment = moment.replace(tzinfo=ZoneInfo(local_zone) if local_zone else datetime.now().astimezone().tzinfo)
    return moment


def _read_verified_nfo(output_root, relative, video, aliases):
    root = Path(output_root).resolve(strict=True)
    path = (root / relative.with_suffix('.nfo').as_posix()).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('NFO 不在已配置输出目录内')
    with path.open('rb') as source:
        content = source.read(2 * 1024 * 1024 + 1)
    if not 0 < len(content) <= 2 * 1024 * 1024:
        raise ValueError('NFO 大小不可核验')
    text = content.decode('utf-8-sig')
    verification = verify_codes(video['code'], parse_nfo_codes(text), 'MDC-NG 完成输出 NFO', aliases=aliases)
    if verification.status != 'verified':
        raise ValueError('NFO 归属未通过核验')
    return {'path': str(path), 'sha256': hashlib.sha256(content).hexdigest(), 'size': len(content)}


def _mdc_outputs(context):
    """Derive an exact CD2 output file from a completed current-resource task.

    MDC's source path must end in the complete recorded CD2 destination after
    its mount component. That exact suffix proves the host-drive/CD2 mapping;
    neither a guessed mount prefix nor an Emby filename can establish it.
    """
    video, task = context['video'], _primary_task(context)
    settings = [os.environ.get(key, '').strip() for key in (
        'CNMUSE_MDC_TASK_DB', 'CNMUSE_MDC_NFO_ROOT', 'CNMUSE_MDC_TARGET_PREFIX')]
    if not all(settings) or not task or not (video.get('in_emby') or video.get('mdc_status') in {
            'success', 'ready_for_mdc', 'verification_pending', 'metadata_conflict'}):
        return [], None, []
    proof = {'settings': settings, 'timezone': os.environ.get('TZ', ''),
             'task_id': task['id'], 'records': []}
    unavailable = ['MDC-NG 已完成输出暂未通过原资源、路径与 NFO 的联合核验；不会猜测其他文件']
    try:
        destination = _absolute_path(_safe_folder(task.get('dest_folder'), video['code']))
        # Remove exactly the saved mount component, never a user-supplied root.
        mount = destination.parts[1]
        suffix = destination.parts[2:]
        if len(suffix) < 2:
            raise ValueError('原转存目录过宽')
        target_prefix = _absolute_path(settings[2].rstrip('/'))
        created = _moment(task.get('created_at'), allow_local=True)
        needle = '/' + '/'.join(suffix) + '/'
        escaped = needle.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')

        def completed_rows(database):
            db_path = Path(database).resolve(strict=True)
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
                conn.row_factory = sqlite3.Row
                found = [dict(row) for row in conn.execute(
                    "SELECT id,status,source_path,target_path,started_at,end_at FROM task "
                    "WHERE status=2 AND source_path LIKE ? ESCAPE '\\' ORDER BY id LIMIT 201",
                    ('%' + escaped + '%',))]
            if len(found) > 200:
                raise ValueError('完成记录超过安全核查上限')
            exact = []
            for row in found:
                source = _absolute_path(row['source_path'])
                _absolute_path(row['target_path'])
                if source.parent.parts[-len(suffix):] == suffix:
                    exact.append(row)
            return exact

        rows = completed_rows(settings[0])
        legacy_database = os.environ.get('CNMUSE_MDC_LEGACY_TASK_DB', '').strip()
        if not rows and legacy_database:
            # A healthy primary database with no record for this resource may
            # use old completion evidence. Any primary row for the exact
            # resource, including running/failed work, owns the result and
            # prevents stale legacy evidence from hiding it.
            db_path = Path(settings[0]).resolve(strict=True)
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
                found = conn.execute(
                    "SELECT source_path FROM task WHERE source_path LIKE ? ESCAPE '\\' ORDER BY id LIMIT 201",
                    ('%' + escaped + '%',)).fetchall()
            if len(found) > 200 or any(
                _absolute_path(row[0]).parent.parts[-len(suffix):] == suffix for row in found
            ):
                raise ValueError('主任务库已有本片记录，不能使用旧库结果')
            rows = completed_rows(legacy_database)
            proof['primary_task_db'] = settings[0]
            proof['task_db_source'] = 'legacy'
            settings = [legacy_database, *settings[1:]]
            proof['settings'] = settings
        expected_alias = normalize_code(video.get('mdc_parser_code'))
        aliases = [video['mdc_parser_code']] if expected_alias and context['alias_owners'] == [video['code']] else []
        outputs, mappings, parents, source_targets, target_sources = [], set(), set(), {}, {}
        for row in rows:
            source, target = _absolute_path(row['source_path']), _absolute_path(row['target_path'])
            if source.parent.parts[-len(suffix):] != suffix:
                continue
            proof['records'].append(row)
            started, ended = _moment(row['started_at']), _moment(row['end_at'])
            if ended < started:
                raise ValueError('MDC 完成时间无效')
            if started < created or ended < created:
                # Same-named historical resources cannot describe a new transfer.
                continue
            if source.suffix.lower() not in _VIDEO_EXTENSIONS or target.suffix.lower() not in _VIDEO_EXTENSIONS:
                raise ValueError('完成记录不是可核验视频')
            source_code = normalize_code(source.stem)
            if source_code and source_code not in {normalize_code(video['code']), *(normalize_code(alias) for alias in aliases)}:
                raise ValueError('完成记录的源文件不属于当前影片')
            host_drive = PurePosixPath(*source.parent.parts[:-len(suffix)])
            if len(host_drive.parts) < 2:
                raise ValueError('本机挂载根不可确认')
            mappings.add((host_drive.as_posix(), mount))
            if len(mappings) != 1:
                raise ValueError('完成记录存在不同挂载映射')
            relative = target.relative_to(target_prefix)
            if not relative.parts or target == target_prefix:
                raise ValueError('完成输出不在配置目标范围')
            drive_relative = target.relative_to(host_drive)
            mapped = PurePosixPath('/', mount, *drive_relative.parts)
            if mapped == destination or not mapped.suffix:
                raise ValueError('完成输出路径无效')
            parents.add(mapped.parent.as_posix())
            if len(parents) != 1:
                raise ValueError('完成记录存在不同输出目录')
            previous_target = source_targets.setdefault(source.as_posix(), target.as_posix())
            if previous_target != target.as_posix():
                raise ValueError('同一源文件存在多个完成输出')
            previous_source = target_sources.setdefault(target.as_posix(), source.as_posix())
            if previous_source != source.as_posix():
                raise ValueError('同一完成输出对应多个源文件')
            nfo = _read_verified_nfo(settings[1], relative, video, aliases)
            proof.setdefault('nfos', {})[target.as_posix()] = nfo
            outputs.append({'root': mapped.parent.as_posix(), 'exact_path': mapped.name,
                            'source_kind': 'published', 'source_label': 'MDC-NG 已核验原主资源',
                            'exclusions': []})
        unique = {item['root'] + '/' + item['exact_path']: item for item in outputs}
        return list(unique.values()), proof, [] if unique else unavailable
    except (OSError, ValueError, TypeError, sqlite3.Error, UnicodeError, ZoneInfoNotFoundError):
        proof['unavailable'] = True
        return [], proof, unavailable


def _inspect(code):
    context = _context(code)
    sources, warnings = _sources(context)
    mdc_sources, mdc_proof, mdc_warnings = _mdc_outputs(context)
    from app.supplement_publication import active_primary_paths
    with get_db() as conn:
        active = active_primary_paths(conn, context['video']['id'])
    if active and mdc_sources:
        mdc_sources = [{'root': str(PurePosixPath(path).parent), 'exact_path': PurePosixPath(path).name,
                        'source_kind': 'published', 'source_label': '已发布的新主资源（旧版已保留）',
                        'exclusions': []} for path in active]
        for source in sources:
            source['source_kind'] = 'retained'
            source['source_label'] = '换版前原来源目录（保留记录）'
    sources = mdc_sources + sources
    warnings.extend(mdc_warnings)
    client = CD2Client()
    candidates, resolved = [], {}
    for source in sources:
        try:
            landing = client.inspect_main_video_candidates(source['root'], preserve_physical=True)
        except Exception:
            landing = {'success': False}
        own = []
        if landing.get('success'):
            for item in landing.get('candidates') or []:
                try:
                    raw_path = item.get('path')
                    if not isinstance(raw_path, str) or raw_path.startswith(('/', '\\')):
                        continue
                    path = CD2Client._normalize_candidate_path(raw_path)
                    if source.get('exact_path') and path != source['exact_path']:
                        continue
                    absolute = source['root'] + '/' + path
                    if any(absolute.startswith(root + '/') for root in source['exclusions']):
                        continue
                    size = int(item.get('size') or 0)
                    if size < 0:
                        continue
                except (ValueError, TypeError):
                    continue
                candidate_id = _digest([code, source['root'], path, size])
                if candidate_id in resolved:
                    continue
                candidate = {'id': candidate_id, 'name': path.rsplit('/', 1)[-1],
                             'path': path, 'size': size,
                             'source_label': source['source_label'], 'source_kind': source['source_kind']}
                own.append(candidate)
                resolved[candidate_id] = absolute
        own.sort(key=lambda item: (item['path'].casefold(), item['path']))
        candidates.extend(own)
        if not own:
            if source['source_kind'] == 'published' and mdc_sources and not source.get('exact_path'):
                continue
            if source['source_kind'] == 'published':
                warnings.append('原发布目录未找到可播放文件，MDC-NG 可能已移动文件；暂存候选不代表已发布主片，请在 Emby 或 CD2 查看')
            else:
                warnings.append(f"{source['source_label']}暂未找到可播放视频，可能尚未落盘、已移动或暂时无法读取")
    if _digest(_context(code)) != _digest(context):
        raise ValueError(_CHANGED)
    if _digest(_mdc_outputs(context)[1]) != _digest(mdc_proof):
        raise ValueError(_CHANGED)
    warnings = list(dict.fromkeys(warnings))
    revision = _digest([context, candidates, warnings, mdc_proof])
    public = {'success': True, 'code': code, 'title': context['video']['title'],
              'revision': revision, 'candidates': candidates, 'warnings': warnings,
              'message': '原资源仅供预览比较，暂存候选与已发布文件分别标注；不会修改原片或审核记录' if candidates
              else '暂时无法定位可预览的原资源，请查看下方原因或在 Emby/CD2 核查'}
    return public, resolved, client, context


def snapshot(code):
    return _inspect(code)[0]


def preview_candidate(code, candidate_id, revision):
    if not isinstance(candidate_id, str) or not _HEX.fullmatch(candidate_id):
        raise ValueError('原资源候选无效，请重新加载原资源')
    if not isinstance(revision, str) or not _HEX.fullmatch(revision):
        raise ValueError(_CHANGED)
    current, resolved, client, context = _inspect(code)
    if current['revision'] != revision:
        raise ValueError(_CHANGED)
    file_path = resolved.get(candidate_id)
    if not file_path:
        raise ValueError('该文件已不在当前原资源候选内，请刷新后预览')
    if _digest(_context(code)) != _digest(context):
        raise ValueError(_CHANGED)
    try:
        return client.get_file_preview_url(file_path)
    except Exception as exc:
        raise RuntimeError('暂时无法生成原资源播放地址，请稍后重试') from exc
