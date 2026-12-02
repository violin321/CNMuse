"""All links on a source page, independent transfers, one explicit review.

The legacy videos.magnet is only a compatibility pointer. Link count never
decides whether a work is a movie, multipart movie or collection.
"""
from datetime import datetime
import hashlib
import html
import json
import re
import uuid

from app.cd2_client import CD2Client
from app.database import get_db, get_setting

PROTECTED = {'pending', 'queued', 'running', 'success', 'superseded'}
PUBLICATIONS = {'resolve_collection_main_video', 'resolve_collection_parts',
                'archive_detected_collection', 'publish_assigned_collection_main',
                'publish_assigned_collection_parts', 'organize_video', 'publish_supplement'}


def extract_source_links(soup, *, verified_body=False):
    """Read resources from one body, never fall back to the entire page.

    Network callers must verify page identity first, then pass the parser's
    body scope with ``verified_body=True``. The default retains the lightweight
    extraction API for isolated content snippets, but requires an unambiguous
    entry-content container instead of treating recommendation links as a body.
    """
    if verified_body:
        content = soup
    elif 'entry-content' in (soup.get('class', []) if getattr(soup, 'name', None) != '[document]' else []):
        content = soup
    else:
        candidates = soup.select('.entry-content')
        if len(candidates) != 1:
            return []
        content = candidates[0]
    links, seen = [], set()
    for anchor in content.find_all('a', href=re.compile(r'^\s*(?:magnet:\?|ed2k://\|file\|)', re.I)):
        value = html.unescape(str(anchor['href'])).strip()
        key = CD2Client.magnet_identity(value)
        if not key or key in seen:
            continue
        seen.add(key)
        links.append({'magnet': value, 'label': anchor.get_text(' ', strip=True)[:200]})
    return links


def sync_source_links(conn, video_id, links):
    """Save every discovered link without changing transfer/review decisions."""
    now = datetime.now().isoformat()
    identities = []
    for item in links:
        raw = item if isinstance(item, str) else item.get('magnet', '')
        value = html.unescape(str(raw)).strip()
        identity = CD2Client.magnet_identity(value)
        if not identity or identity in identities:
            continue
        identities.append(identity)
        label = '' if isinstance(item, str) else str(item.get('label') or '')[:200]
        conn.execute("""INSERT INTO video_source_links
            (video_id,identity,magnet,label,position,first_seen_at,last_seen_at)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(video_id,identity) DO UPDATE SET
            magnet=excluded.magnet,label=excluded.label,position=excluded.position,last_seen_at=excluded.last_seen_at""",
            (video_id, identity, value, label, len(identities), now, now))
    # Retain older discoveries and decisions, while keeping resource numbers
    # unambiguous if the page removes or reorders links.
    older = [row['identity'] for row in conn.execute('SELECT identity FROM video_source_links WHERE video_id=? ORDER BY position,id', (video_id,)) if row['identity'] not in identities]
    for position, identity in enumerate(identities + older, 1):
        conn.execute('UPDATE video_source_links SET position=? WHERE video_id=? AND identity=?', (position,video_id,identity))


def source_links(conn, code):
    return [dict(row) for row in conn.execute("""SELECT l.* FROM video_source_links l
        JOIN videos v ON v.id=l.video_id WHERE v.code=? ORDER BY l.position,l.id""", (code,))]


def batch_for(conn, code):
    row = conn.execute('SELECT * FROM video_resource_batches WHERE video_code=?', (code,)).fetchone()
    return dict(row) if row else None


def review_folder(conn, code, task):
    batch = batch_for(conn, code)
    return batch['root'] if batch else str((dict(task) if task else {}).get('staging_folder') or '')


def _assert_idle(conn, code, *, transfers=False):
    if conn.execute("""SELECT 1 FROM supplement_publications p JOIN videos v ON v.id=p.video_id
        WHERE v.code=? AND p.state IN ('queued','publishing','needs_review')""", (code,)).fetchone():
        raise ValueError('该影片还有补充发布待完成或核查，请先处理发布记录')
    for row in conn.execute("SELECT job_type,payload FROM background_jobs WHERE status IN ('queued','running')"):
        if row['job_type'] in PUBLICATIONS or (transfers and row['job_type'] in {'push_source_resources', 'push_video', 'push_source_supplements'}):
            payload = json.loads(row['payload'] or '{}')
            if code in [payload.get(key) for key in ('code', 'source_code', 'target_code')]:
                raise ValueError('该影片还有候选发布任务，请完成后再调整磁链资源')
    if conn.execute('SELECT 1 FROM mdc_publish_gate WHERE lower(owner_code)=lower(?)', (code,)).fetchone():
        raise ValueError('该影片仍持有发布锁，请等待现有发布完成')


def _members(conn, code):
    # New discoveries also participate in readiness before they have a task.
    return [dict(row) for row in conn.execute("""SELECT l.id AS link_id,? AS video_code,
        COALESCE(m.included,1) AS included,COALESCE(m.state,'unsubmitted') AS state,
        COALESCE(m.staging_folder,'') AS staging_folder,m.task_id,m.error,
        l.magnet,l.identity,l.label,l.position
        FROM video_source_links l JOIN videos v ON v.id=l.video_id
        LEFT JOIN video_resource_members m ON m.link_id=l.id AND m.video_code=v.code
        WHERE v.code=? ORDER BY l.position,l.id""", (code,code))]


def _review_state(conn, code):
    batch = batch_for(conn, code)
    members = _members(conn, code)
    tasks = {row['id']: dict(row) for row in conn.execute('SELECT * FROM download_tasks WHERE video_code=?', (code,))}
    revision = hashlib.sha256(json.dumps([batch, members, tasks], sort_keys=True).encode()).hexdigest()
    return batch, members, tasks, revision


def collection_review_snapshot(conn, code):
    """Identify the local review inputs without probing CD2 or changing them."""
    batch, members, tasks, revision = _review_state(conn, code)
    video = conn.execute('SELECT magnet FROM videos WHERE code=?', (code,)).fetchone()
    revision = hashlib.sha256(json.dumps([revision, video['magnet'] if video else None]).encode()).hexdigest()
    return {'source_revision': revision, 'batch': batch,
            'resources': [{**member, 'status': (tasks.get(member['task_id']) or {}).get('status', member['state'])}
                          for member in members] if batch else []}


def collection_review_approval(conn, code, review_revision, *, paths=None, archive=False):
    """Bind an approval to one saved manifest and its unchanged local inputs."""
    if not review_revision:
        raise ValueError('审核快照缺失，请重新打开审核窗口')
    row = conn.execute('SELECT * FROM collection_review_snapshots WHERE video_code=?', (code,)).fetchone()
    video = conn.execute('SELECT mdc_status FROM videos WHERE code=?', (code,)).fetchone()
    task = conn.execute("SELECT * FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (code,)).fetchone()
    if not row or not video or video['mdc_status'] != 'collection_review' or not task:
        raise ValueError('审核资源状态已变化，请重新打开审核窗口')
    snapshot = json.loads(row['snapshot_json'])
    current = collection_review_snapshot(conn, code)
    folder = review_folder(conn, code, task) or task['dest_folder'] or ''
    if (snapshot.get('review_revision') != review_revision or row['task_id'] != task['id']
            or row['source_revision'] != current['source_revision']
            or snapshot.get('source_folder') != folder
            or snapshot.get('target_folder') != str(task['dest_folder'] or '')
            or snapshot.get('resources_ready') is not True or snapshot.get('needs_refresh')):
        raise ValueError('审核快照或资源已变化，请重新打开审核窗口')
    if archive and any(not item['included'] for item in snapshot.get('resources', [])):
        raise ValueError('整目录归档会包含所有资源，请先将全部资源纳入审核')
    validate_selection(snapshot, paths or [])
    binding = {'expected_review_revision': review_revision,
               'expected_review_input_revision': row['source_revision'], 'expected_task_id': task['id'],
               'expected_review_source_folder': folder,
               'expected_review_target_folder': snapshot['target_folder'],
               'expected_review_archive_folder': snapshot['collection_folder'],
               'approved_review_paths': [item['path'] for item in snapshot['candidates']]}
    if snapshot.get('resources'):
        binding.update(review_payload(snapshot))
    return {'snapshot': snapshot, 'task': dict(task), 'binding': binding}


def assert_collection_review_job(conn, code, payload, *, archive=False):
    """A queued approval cannot adopt another task, folder or refreshed manifest."""
    paths = payload.get('candidate_paths') or ([payload['candidate_path']] if payload.get('candidate_path') else [])
    approved = collection_review_approval(conn, code, payload.get('expected_review_revision'), paths=paths, archive=archive)
    if any(payload.get(key) != value for key, value in approved['binding'].items()):
        raise ValueError('审核任务未绑定当前资源快照，请重新打开审核窗口')
    return approved['binding']


def assert_collection_review_queue_compatible(conn, code, *, job_type=None, payload=None):
    """Refresh needs idle approval work; only the exact same submit may dedupe."""
    kinds = ('resolve_collection_main_video', 'resolve_collection_parts', 'archive_detected_collection')
    for row in conn.execute("""SELECT job_type,payload FROM background_jobs
            WHERE status IN ('queued','running') AND job_type IN (?,?,?)""", kinds):
        queued = json.loads(row['payload'] or '{}')
        if queued.get('code') != code:
            continue
        if job_type == row['job_type'] and payload == queued:
            continue
        raise ValueError('已有审核决定正在处理，请等待结果后重新打开审核')


def resource_snapshot(code):
    with get_db() as conn:
        video = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
        if not video:
            raise ValueError('影片不存在')
        links = source_links(conn, code)
        batch = batch_for(conn, code)
        original_tasks = [dict(r) for r in conn.execute('SELECT * FROM download_tasks WHERE video_code=? ORDER BY id DESC',(code,))]
        members = {row['link_id']: row for row in _members(conn, code)}
        supplements = {}
        for row in conn.execute('''SELECT m.* FROM supplement_members m
                JOIN supplement_batches b ON b.id=m.batch_id WHERE b.video_id=? ORDER BY m.id DESC''',(video['id'],)):
            supplements.setdefault(row['link_id'],dict(row))
        resources = []
        for link in links:
            member = members.get(link['id'])
            task = conn.execute('SELECT * FROM download_tasks WHERE id=?', (member['task_id'],)).fetchone() if member and member['task_id'] else None
            if not task and not (member and member['task_id']):
                task = next((t for t in original_tasks if CD2Client.magnet_identity(t['magnet'])==link['identity']),None)
            supplement = supplements.get(link['id']) if not task else None
            resources.append({**link, 'included': bool(member['included']) if member else True,
                              'staging_folder': supplement['staging_folder'] if supplement else (member['staging_folder'] if member else ''),
                              'task_id': task['id'] if task else None,
                              'status': task['status'] if task else (supplement['status'] if supplement else (member['state'] if member else 'unsubmitted')),
                              'error': task['error_message'] if task else (supplement['error'] if supplement else (member['error'] if member else ''))})
        from app.source_review import check_record
        from app.source_change_review import source_review_context
        from app.supplemental_resources import snapshot as supplement_snapshot
        check = check_record(conn,code)
        source_review = source_review_context(video, check, links)
        roles = {item['id']: item for item in source_review['resources']}
        for resource in resources:
            resource.update({key: roles[resource['id']][key] for key in ('role','role_label','is_primary','in_current')})
    return {'success': True, 'code': code, 'title': video['title'], 'resources': resources,
            'resource_count': len(resources), 'batch': batch, 'source_check': check, 'source_review':source_review,
            'supplements': supplement_snapshot(code)}


def refresh_sources(code):
    from app.source_review import check_source_page
    outcome = check_source_page(code)
    snapshot = resource_snapshot(code)
    # The snapshot includes retained discoveries. They are not this attempt's
    # extracted links and must never make an unsuccessful page read successful.
    return {**snapshot, 'success': outcome['success'], 'source_refresh': outcome}


def submit_resources(code, *, dest_folder=None, retry_failed=False, only_link_id=None):
    """Reserve all distinct resources before RPCs; success is never auto-publication."""
    client = CD2Client()
    if not client.staging_template:
        raise ValueError('多磁链转存需要配置独立暂存目录')
    for key in ('scheduler_enabled', 'mdcng_enabled', 'mdcng_auto_trigger'):
        if get_setting(key, 'false' if key == 'mdcng_enabled' else 'true').lower() != 'true':
            raise ValueError('请先启用定时调度和 MDC-NG 自动协同')
    now = datetime.now().isoformat()
    reservations = []
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        _assert_idle(conn, code)
        video_row = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
        if not video_row:
            raise ValueError('影片不存在')
        video = dict(video_row)
        from app.source_review import assert_source_usable
        assert_source_usable(conn,code)
        if conn.execute("SELECT 1 FROM supplement_batches WHERE video_id=? AND state='review'",(video['id'],)).fetchone():
            raise ValueError('该影片还有独立补充资源待确认，请在补充资源中核查')
        if video['in_emby'] or video['mdc_status'] not in {'none', 'pending', 'collection_review'}:
            raise ValueError('影片已发布或进入刮削流程，不能追加转存；请先人工核查')
        links = source_links(conn, code)
        if len(links) < 2:
            raise ValueError('该影片尚未发现多条不同磁链')
        batch = batch_for(conn, code)
        target = client.format_dest_folder(dest_folder or client.default_dest, actor=video['actor_name'] or '', code=code, title=video['title'])
        CD2Client.validate_staging_template(client.staging_template, target)
        all_tasks = [dict(t) for t in conn.execute('SELECT * FROM download_tasks ORDER BY id DESC')]
        protected = {}
        for task in all_tasks:
            identity = CD2Client.magnet_identity(task['magnet'])
            if task['status'] in PROTECTED and identity not in protected:
                protected[identity] = task
        if batch:
            if batch['state'] != 'review' or batch['dest_folder'] != target:
                raise ValueError('多磁链资源已确认或目标目录变化，未重新转存')
            root = batch['root']
        else:
            accepted = [t for t in all_tasks if t['video_code'] == code and t['status'] in PROTECTED]
            if any(t['status'] == 'superseded' for t in accepted):
                raise ValueError('该影片已更换过资源，请先核查旧资源，未重新提交源站磁链')
            if any(t['status'] != 'success' or not t['staging_folder'] for t in accepted):
                raise ValueError('原任务尚未完成提交或没有独立暂存区，请先核查')
            roots = {t['staging_folder'].rstrip('/') for t in accepted}
            if len(roots) > 1:
                raise ValueError('原影片已有多处暂存目录，请先核查来源')
            root = next(iter(roots)) if roots else client.format_dest_folder(client.staging_template, actor=video['actor_name'] or '', code=code, title=video['title']) + '--sources-' + uuid.uuid4().hex
            CD2Client.validate_staging_template(root, target, require_code=False)
            for task in all_tasks:
                other = str(task['staging_folder'] or '').rstrip('/')
                if other and task['video_code'] != code and (other == root or other.startswith(root + '/') or root.startswith(other + '/')):
                    raise ValueError('暂存目录与其他影片重叠，请先核查共享资源')
            conn.execute('INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES(?,?,?,?,?)', (code, root, target, 'review', now))
        for link in links:
            member = conn.execute('SELECT * FROM video_resource_members WHERE video_code=? AND link_id=?', (code, link['id'])).fetchone()
            if member and not member['included']:
                continue
            existing = protected.get(link['identity'])
            stage = member['staging_folder'] if member else root + '/resource-' + hashlib.sha256(link['identity'].encode()).hexdigest()
            if existing and existing['video_code'] == code:
                stage = existing['staging_folder'] or stage
                if not stage or not (stage == root or stage.startswith(root + '/')):
                    raise ValueError('已有任务不在本片统一暂存目录中')
            conn.execute("""INSERT OR IGNORE INTO video_resource_members
                (video_code,link_id,staging_folder,state) VALUES(?,?,?,'unsubmitted')""", (code, link['id'], stage))
            if existing:
                state = existing['status'] if existing['video_code'] == code else 'shared'
                conn.execute('UPDATE video_resource_members SET task_id=?,state=?,error=? WHERE video_code=? AND link_id=?',
                             (existing['id'] if existing['video_code'] == code else None, state,
                              '' if state != 'shared' else f"该资源已由 [{existing['video_code']}] 提交，请核查共享关系或暂不纳入", code, link['id']))
                continue
            if only_link_id is not None and link['id'] != only_link_id:
                continue
            if member and member['task_id'] and not retry_failed:
                continue
            try:
                normalized = CD2Client.normalize_download_link(link['magnet'])
            except ValueError:
                conn.execute("UPDATE video_resource_members SET state='invalid',error='Magnet 或 ed2k 资源链接无效，请核查源站' WHERE video_code=? AND link_id=?", (code, link['id']))
                continue
            reservation = conn.execute("""INSERT INTO download_tasks
                (video_id,video_code,video_title,actor_name,magnet,dest_folder,staging_folder,downloader,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'cd2','pending',?,?)""",
                (video['id'],code,video['title'],video['actor_name'],normalized,target,stage,now,now))
            task_id = reservation.lastrowid
            conn.execute("UPDATE video_resource_members SET task_id=?,state='pending',error=NULL WHERE video_code=? AND link_id=?", (task_id, code, link['id']))
            reservations.append((task_id, normalized, stage))
        conn.execute("UPDATE videos SET mdc_status='collection_review',collection_count=NULL,updated_at=? WHERE code=?", (now, code))
    results = []
    for task_id, magnet, stage in reservations:
        try:
            result = client.add_offline_task(magnet=magnet, actor=video['actor_name'] or '', code=code,
                title=video['title'], dest_folder=target, staging_override=stage, inject_nfo=False)
        except Exception:
            # The remote side may have accepted the request. Keep the durable
            # reservation protected until the task and files are reconciled;
            # retry_failed must not silently replay this uncertain submission.
            result = {'success': False, 'status': 'pending',
                      'error': 'CD2 提交结果未确认；请先核查远端任务及文件，本地预留保护保留'}
        if result.get('already_present'):
            result = {**result, 'success': False, 'status': 'failed', 'error': '资源只在最终目录发现，未确认本次暂存落盘，请人工核查'}
        task_status = 'success' if result.get('success') else ('pending' if result.get('status') == 'pending' else 'failed')
        with get_db() as conn:
            conn.execute('UPDATE download_tasks SET status=?,error_message=?,external_task_id=?,updated_at=? WHERE id=?',
                         (task_status,result.get('error'),result.get('task_id'),datetime.now().isoformat(),task_id))
            conn.execute('UPDATE video_resource_members SET state=?,error=? WHERE task_id=?',
                         (task_status,result.get('error'),task_id))
        results.append(result)
    with get_db() as conn:
        accepted = conn.execute("SELECT 1 FROM video_resource_members m JOIN download_tasks t ON t.id=m.task_id WHERE m.video_code=? AND t.status='success' LIMIT 1", (code,)).fetchone()
        pending_count = conn.execute("""SELECT COUNT(*) FROM video_resource_members m
            JOIN download_tasks t ON t.id=m.task_id WHERE m.video_code=? AND m.included=1
            AND t.status IN ('pending','queued','running')""", (code,)).fetchone()[0]
        outcome = 'success' if accepted else ('pending' if pending_count else 'failed')
        conn.execute("UPDATE videos SET download_status=?,mdc_status='collection_review' WHERE code=?", (outcome,code))
    submitted = sum(bool(r.get('success')) for r in results)
    failed = sum(not r.get('success') and r.get('status') != 'pending' for r in results)
    unresolved = failed > 0 or pending_count > 0
    message = f'已记录 {len(links)} 条磁链，本次接受 {submitted} 条、失败 {failed} 条；统一审核后发布'
    if pending_count:
        message += f'；另有 {pending_count} 条预留或提交结果待核查，请先核查 CD2 任务及文件，本地保护保留'
    return {'success': not unresolved, 'partial': unresolved and bool(accepted), 'multi_resource': True, 'submitted_count': submitted,
            'failed_count': failed, 'pending_count': pending_count, 'resource_count': len(links), 'status': outcome,
            'dest_folder': target, 'staging_folder': root,
            'message': message, 'error': message if unresolved else None}


def set_resource_included(code, link_id, included):
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        _assert_idle(conn, code, transfers=True)
        batch = batch_for(conn, code)
        if not batch or batch['state'] != 'review':
            raise ValueError('当前没有待确认的多磁链资源')
        link = next((l for l in source_links(conn, code) if l['id'] == link_id), None)
        if not link:
            raise ValueError('磁链资源不存在')
        conn.execute("INSERT OR IGNORE INTO video_resource_members(video_code,link_id,staging_folder) VALUES(?,?,?)",
                     (code,link_id,batch['root']+'/resource-'+hashlib.sha256(link['identity'].encode()).hexdigest()))
        conn.execute('UPDATE video_resource_members SET included=? WHERE video_code=? AND link_id=?', (int(included),code,link_id))
    return resource_snapshot(code)


def inspect_resources(code, *, require_ready=False, archive=False):
    """Re-read each included resource before exposing the common root to MDC."""
    with get_db() as conn:
        batch, members, tasks, revision = _review_state(conn, code)
        if not batch:
            return None
    client = CD2Client()
    resources, warnings, candidates = [], [], []
    included = [m for m in members if m['included']]
    for member in members:
        task = tasks.get(member['task_id'])
        status = task['status'] if task else member['state']
        item = {**member, 'status': status, 'candidate_count': 0}
        if member['included']:
            if not task or status != 'success':
                warnings.append(f"资源 {member['position']} 尚未成功提交（{status}）")
            else:
                live = client.inspect_main_video_candidates(member['staging_folder'], preserve_physical=True)
                own = []
                if live.get('success'):
                    for candidate in live.get('candidates') or []:
                        absolute = member['staging_folder'].rstrip('/') + '/' + candidate['path']
                        if any(other['staging_folder'].startswith(member['staging_folder'].rstrip('/') + '/') and absolute.startswith(other['staging_folder'].rstrip('/') + '/') for other in members):
                            continue
                        own.append({**candidate, 'path': CD2Client._candidate_relative_path(batch['root'], absolute), 'resource_number': member['position']})
                item['candidate_count'] = len(own)
                candidates.extend(own)
                if not own:
                    warnings.append(f"资源 {member['position']} 尚未确认视频落盘")
        resources.append(item)
    if not included:
        warnings.append('至少保留一个资源参与审核')
    if archive and any(not m['included'] for m in members):
        warnings.append('整目录归档会包含所有资源，请先将全部资源纳入审核')
    if require_ready and warnings:
        raise ValueError('；'.join(warnings) + '；可继续等待、重试失败资源，或明确标记暂不纳入')
    return {'resources': resources, 'resources_ready': not warnings, 'resource_warnings': warnings,
            'source_revision': revision, 'candidates': candidates, 'candidate_count': len(candidates), 'duplicate_candidates': 0}


def assert_review_ready(code, payload=None, *, archive=False):
    if payload and payload.get('expected_source_revision'):
        # The queued job pins an already verified review. Recheck local inputs,
        # then let the publisher reconcile its own interrupted move states.
        with get_db() as conn:
            batch, _members_now, _tasks, revision = _review_state(conn, code)
        if not batch or revision != payload['expected_source_revision']:
            raise ValueError('磁链、任务或参与审核的资源已变化，请重新打开审核窗口')
        result = {'source_revision': revision, 'candidates': [{'path': p} for p in payload.get('approved_source_paths', [])]}
        validate_selection(result, payload.get('candidate_paths') or ([payload['candidate_path']] if payload.get('candidate_path') else []))
        return result
    result = inspect_resources(code, require_ready=True, archive=archive)
    if result and payload:
        raise ValueError('多磁链审核缺少已确认的资源快照，请重新打开审核窗口')
    return result


def validate_selection(review, paths):
    if review and not set(paths).issubset({c['path'] for c in review['candidates']}):
        raise ValueError('所选文件不在本次纳入审核的资源中，请重新加载候选')


def review_payload(review):
    return {'expected_source_revision': review['source_revision'],
            'approved_source_paths': [c['path'] for c in review['candidates']]} if review else {}


def finish_review(conn, code, *, archived=False, target_folder=None):
    batch = batch_for(conn, code)
    if batch and archived and target_folder:
        for member in _members(conn, code):
            stage = member['staging_folder']
            if stage:
                destination = target_folder.rstrip('/') + stage[len(batch['root'].rstrip('/')):]
                conn.execute('UPDATE video_resource_members SET staging_folder=? WHERE video_code=? AND link_id=?', (destination,code,member['link_id']))
                conn.execute("UPDATE download_tasks SET dest_folder=?,staging_folder=?,downloader='cd2_collection_existing' WHERE id=?",
                             (target_folder,destination,member['task_id']))
        conn.execute('UPDATE video_resource_batches SET root=?,dest_folder=? WHERE video_code=?', (target_folder,target_folder,code))
    conn.execute('UPDATE video_resource_batches SET state=? WHERE video_code=?', ('archived' if archived else 'resolved', code))
