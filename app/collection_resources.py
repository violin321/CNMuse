"""Candidate manifests belong to a resource generation, not a mutable magnet.

Current resources retain the legacy table. Detached resources use the immutable
replacement snapshot for their origin and a separate mutable review manifest.
No remote files or other video records are changed when a resource is detached.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import posixpath

from app.cd2_client import CD2Client
from app.database import sync_collection_candidates


@dataclass(frozen=True)
class CandidateSource:
    code: str
    resource_id: int
    video: dict
    task: dict | None

    @property
    def table(self):
        return "retained_resource_candidates" if self.resource_id else "collection_candidates"

    @property
    def scope(self):
        return "resource_id=?" if self.resource_id else "video_code=?"

    @property
    def key(self):
        return self.resource_id or self.code

    def rows(self, conn, *, pending_only=False):
        clause = " AND state IN ('pending_review','assigned_pending')" if pending_only else ""
        return conn.execute(f"SELECT * FROM {self.table} WHERE {self.scope}{clause} ORDER BY id", (self.key,)).fetchall()

    def sync(self, conn, candidates):
        if not self.resource_id:
            return sync_collection_candidates(conn, self.code, candidates, expected_task_id=self.task['id'])
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        candidate_source(conn, self.code, self.resource_id)
        now = datetime.now().isoformat()
        for item in candidates or []:
            path = CD2Client._normalize_candidate_path(item.get('path') or '')
            conn.execute("""INSERT INTO retained_resource_candidates
                (resource_id,video_code,candidate_path,name,size,first_seen_at,last_seen_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(resource_id,candidate_path) DO UPDATE SET
                name=excluded.name,size=excluded.size,last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
                (self.resource_id,self.code,path,item.get('name') or path,int(item.get('size') or 0),now,now,now))
        return self.rows(conn)


def candidate_source(conn, code, resource_id=0):
    if not isinstance(resource_id, int) or resource_id < 0:
        raise ValueError("旧资源编号无效")
    if resource_id:
        row = conn.execute("SELECT * FROM video_resource_replacements WHERE id=? AND video_code=?", (resource_id,code)).fetchone()
        if not row:
            raise ValueError("保留的旧资源不存在，请重新打开共享审核")
        invalid_snapshot = "旧资源历史快照缺少可核验的来源或转存记录，请人工核查"
        try:
            snapshot = json.loads(row['old_snapshot'])
        except (TypeError, ValueError) as exc:
            raise ValueError(invalid_snapshot) from exc
        video = snapshot.get('video') if isinstance(snapshot, dict) else None
        tasks = snapshot.get('tasks') if isinstance(snapshot, dict) else None
        if (not isinstance(video, dict) or video.get('code') != code
                or not isinstance(video.get('title'), str) or not isinstance(tasks, list)):
            raise ValueError(invalid_snapshot)
        successful = [task for task in tasks if isinstance(task, dict) and task.get('status') == 'success']
        if not successful or any(type(task.get('id')) is not int or not 0 < task['id'] <= 2**63 - 1 for task in successful):
            raise ValueError(invalid_snapshot)
        task = max(successful, key=lambda item: item['id'])
        old_identity = CD2Client.magnet_identity(row['old_magnet'])
        if (task.get('video_code') != code or not isinstance(task.get('magnet'), str)
                or not old_identity or CD2Client.magnet_identity(task['magnet']) != old_identity
                or any(not isinstance(task.get(key), str) or not task[key].strip()
                       for key in ('staging_folder', 'dest_folder'))):
            raise ValueError(invalid_snapshot)
        CD2Client.validate_staging_template(task['staging_folder'], task['dest_folder'], require_code=False)
        current = conn.execute("SELECT * FROM download_tasks WHERE id=?", (task['id'],)).fetchone()
        if (not current or current['status']!='superseded' or current['video_code']!=code
                or current['staging_folder']!=task['staging_folder']
                or current['dest_folder']!=task['dest_folder']
                or CD2Client.magnet_identity(current['magnet'])!=old_identity):
            raise ValueError("旧资源的暂存记录已变化，未操作文件")
        return CandidateSource(code, resource_id, video, task)
    video = conn.execute("SELECT * FROM videos WHERE code=?", (code,)).fetchone()
    if not video:
        raise ValueError("来源影片不存在")
    task = conn.execute("SELECT * FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (code,)).fetchone()
    if task:
        from app.source_resources import review_folder
        task = {**dict(task), 'staging_folder': review_folder(conn, code, task) or task['staging_folder']}
    return CandidateSource(code, 0, dict(video), dict(task) if task else None)


def retain_candidates(conn, replacement_id, snapshot):
    for row in snapshot['candidates']:
        fields = ('video_code','candidate_path','name','size','state','part_number','assigned_code','note','first_seen_at','last_seen_at','updated_at')
        conn.execute("INSERT INTO retained_resource_candidates (resource_id,"+','.join(fields)+") VALUES ("+','.join('?' for _ in range(len(fields)+1))+")",
                     [replacement_id, *(row[key] for key in fields)])


def assert_retained_target(conn, source, target_code):
    """A detached old torrent cannot be assigned back to a corrected resource."""
    if not source.resource_id:
        return
    target = conn.execute("SELECT magnet FROM videos WHERE code=?", (target_code,)).fetchone()
    if not target or CD2Client.magnet_identity(target['magnet'] or '') != CD2Client.magnet_identity(source.task['magnet']):
        raise ValueError("目标影片已不再引用这份旧磁链，请重新核查共享关系")


def shared_candidate_evidence(row):
    """Only operative manifest fields belong in a user approval."""
    return {key: row[key] for key in ('id', 'candidate_path', 'size', 'state', 'assigned_code')}


def shared_batch_members(conn, source_code):
    """Describe physical ownership before checking inclusion or task readiness."""
    from app.source_resources import _review_state
    batch, members, tasks, _revision = _review_state(conn, source_code)
    if not batch:
        return None
    root = str(batch['root'] or '').rstrip('/')
    layout_reason = ''
    if (not root.startswith('/') or posixpath.normpath(root) != root
            or any(char in root for char in ('\\', '\x00', '\n', '\r'))):
        layout_reason = '多磁链暂存根目录无法核验，请先打开本作品统一审核'
    owners = []
    for member in members:
        task = tasks.get(member['task_id']) or {}
        identity = CD2Client.magnet_identity(member['magnet'] or '')
        folder = str(member['staging_folder'] or '').rstrip('/')
        # A newly discovered, unsubmitted member has no physical directory yet.
        # Reserve its deterministic child so it cannot fall back to a root owner.
        if not folder and identity:
            folder = root + '/resource-' + hashlib.sha256(identity.encode()).hexdigest()
        reason = ''
        if (not folder or posixpath.normpath(folder) != folder
                or any(char in folder for char in ('\\', '\x00', '\n', '\r'))
                or not (folder == root or folder.startswith(root + '/'))):
            reason = '多磁链成员目录记录异常，请先打开本作品统一审核'
            layout_reason = reason
        elif not member['included']:
            reason = '该资源未纳入本作品审核，请先在统一审核中确认是否纳入'
        elif not task or task.get('status') != 'success':
            reason = '该资源尚无成功转存记录，请先核查对应资源状态'
        elif (task.get('video_code') != source_code or task.get('id') != member['task_id']
                or not identity or identity != member['identity']
                or CD2Client.magnet_identity(task.get('magnet') or '') != identity
                or str(task.get('staging_folder') or '').rstrip('/') != folder
                or str(task.get('dest_folder') or '').rstrip('/') != str(batch['dest_folder'] or '').rstrip('/')):
            reason = '该资源的转存身份或目录记录已变化，请先打开本作品统一审核'
        owners.append({'link_id': member['link_id'], 'identity': identity,
                       'included': bool(member['included']),
                       'state': member['state'],
                       'link_identity_valid': bool(identity and identity == member['identity']),
                       'folder': folder, 'task_id': member['task_id'], 'blocked_reason': reason})
    return {'root': root, 'owners': owners, 'blocked_reason': layout_reason}


def shared_batch_candidate_reason(batch, candidate, source_code, target_code, target_identity):
    try:
        path = CD2Client._normalize_candidate_path(candidate['candidate_path'])
        if path != candidate['candidate_path']:
            raise ValueError('noncanonical path')
    except (TypeError, ValueError):
        return '候选路径无法核验，请重新核查来源候选'
    absolute = batch['root'] + '/' + path
    owners = [item for item in batch['owners'] if absolute.startswith(item['folder'] + '/')]
    if not owners:
        return '无法确认候选属于哪条磁链，请先打开本作品统一审核'
    depth = max(len(item['folder']) for item in owners)
    owners = [item for item in owners if len(item['folder']) == depth]
    if len(owners) != 1:
        return '候选对应多个重叠资源目录，请先核查统一审核中的来源'
    owner = owners[0]
    if owner['blocked_reason']:
        return owner['blocked_reason']
    if source_code != target_code and owner['identity'] != target_identity:
        return '该候选属于另一条磁链，请到对应影片或本作品统一审核中确认'
    return ''


def shared_confirmation_snapshot(conn, source_code, resource_id, target_code):
    """Recompute a local, generation-bound approval without scanning or writing."""
    source = candidate_source(conn, source_code, resource_id)
    target = conn.execute('SELECT * FROM videos WHERE code=?', (target_code,)).fetchone()
    if not target:
        raise ValueError('目标影片不存在，请重新打开共享审核')
    task = source.task or {}
    target_task = conn.execute("SELECT id,dest_folder FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (target_code,)).fetchone()
    from app.source_resources import batch_for, collection_review_snapshot
    target_batch = batch_for(conn, target_code)
    binding = {
        'source_code': source_code, 'resource_id': resource_id,
        'source_task_id': task.get('id'),
        'expected_source_staging_folder': str(task.get('staging_folder') or ''),
        'expected_source_dest_folder': str(task.get('dest_folder') or ''),
        'expected_source_magnet': CD2Client.magnet_identity(task.get('magnet') or ''),
        'expected_source_video_magnet': CD2Client.magnet_identity(source.video.get('magnet') or ''),
        'target_code': target_code,
        'expected_target_id': target['id'],
        'expected_target_magnet': CD2Client.magnet_identity(target['magnet'] or ''),
        'expected_target_title': target['title'],
        'expected_target_actor': target['actor_name'],
        'expected_target_task_id': target_task['id'] if target_task else None,
        'expected_target_dest_folder': str(target_task['dest_folder'] or '') if target_task else str((target_batch or {}).get('dest_folder') or ''),
    }
    batch = None
    if not resource_id:
        binding['expected_source_resources_revision'] = collection_review_snapshot(conn, source_code)['source_revision']
        batch = shared_batch_members(conn, source_code)
    if source_code != target_code:
        binding['expected_target_resources_revision'] = collection_review_snapshot(conn, target_code)['source_revision']
    candidates = [shared_candidate_evidence(row) for row in source.rows(conn)]
    target_candidates = [shared_candidate_evidence(row) for row in conn.execute(
        'SELECT * FROM collection_candidates WHERE video_code=? ORDER BY id', (target_code,))]
    evidence = {'binding': binding, 'candidates': candidates, 'target_in_emby': bool(target['in_emby']),
                'target_mdc_status': target['mdc_status'], 'target_download_status': target['download_status'],
                'target_candidates': target_candidates}
    revision = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    reason = ''
    if not task or not binding['expected_source_staging_folder']:
        reason = '共享资源暂存记录不可用，请先核查来源候选'
    elif batch and batch['blocked_reason']:
        reason = batch['blocked_reason']
    elif batch and not any(owner['included'] and owner['link_identity_valid'] and owner['identity'] == binding['expected_source_video_magnet'] for owner in batch['owners']):
        reason = '原主磁链未列入本作品的资源审核，请先打开本作品统一审核'
    elif not batch and binding['expected_source_video_magnet'] != binding['expected_source_magnet']:
        reason = '来源磁链与转存记录不一致，请先核查来源资源'
    elif not batch and (not binding['expected_source_magnet'] or binding['expected_source_magnet'] != binding['expected_target_magnet']):
        reason = '来源和目标已不再共享这份磁链，请重新核查共享关系'
    elif bool(target['in_emby']):
        reason = '目标影片已经入库 Emby，不能覆盖已有媒体'
    elif target['mdc_status'] not in (None, '', 'none', 'pending', 'collection_review'):
        reason = '目标影片已有发布或刮削状态，请先核查主资源'
    elif source_code != target_code and (target_task or any(item['state'] in {'pending_review', 'assigned_pending'} for item in target_candidates)):
        reason = '目标影片已有原资源或暂存候选，请先完成目标原资源的统一审核'
    else:
        try:
            CD2Client.validate_staging_template(binding['expected_source_staging_folder'],
                                               binding['expected_source_dest_folder'], require_code=False)
            assert_retained_target(conn, source, target_code)
        except ValueError:
            reason = '来源暂存目录或共享关系已变化，请重新核查资源'
    if not reason and target_batch:
        target_layout = batch if source_code == target_code and batch else shared_batch_members(conn, target_code)
        included = [item for item in target_layout['owners'] if item['included']]
        primary_identity = binding['expected_target_magnet']
        if (target_layout['blocked_reason'] or not included
                or not any(item['identity'] == primary_identity and item['link_identity_valid'] for item in included)):
            reason = '目标主磁链未处于已纳入资源中，请先完成目标统一审核'
        elif any(not item['link_identity_valid']
                 or (item['state'] != 'shared' and item['blocked_reason']) for item in included):
            reason = '目标仍有已纳入但未完成转存的资源，请先在统一审核中处理或明确排除'
        elif source_code != target_code and any(item['state'] != 'shared' for item in included):
            reason = '目标还有自身资源待确认，请先完成目标原资源的统一审核'
    candidate_reasons = {item['id']: shared_batch_candidate_reason(batch, item, source_code, target_code,
                         binding['expected_target_magnet']) for item in candidates} if batch else {}
    return {'source': source, 'target': dict(target), 'binding': binding,
            'candidates': candidates, 'review_revision': revision, 'blocked_reason': reason,
            'candidate_reasons': candidate_reasons}


def shared_confirmation_conflict(conn, source_code, target_code, *, exclude_job_id=None):
    """One source generation and target may have only one active decision."""
    for row in conn.execute("SELECT id,job_type,payload FROM background_jobs WHERE status IN ('queued','running')"):
        if row['id'] == exclude_job_id:
            continue
        try:
            payload = json.loads(row['payload'] or '{}')
        except (TypeError, ValueError):
            return '后台存在无法核验的任务，请先核查任务队列'
        if not isinstance(payload, dict):
            return '后台存在无法核验的任务，请先核查任务队列'
        referenced = [payload.get(key) for key in ('code', 'source_code', 'target_code')]
        if isinstance(payload.get('codes'), list):
            referenced.extend(payload['codes'])
        if (source_code in referenced or target_code in referenced
                or row['job_type'] in {'organize_all', 'emby_sync'}):
            return '来源或目标已有任务正在处理，请等待完成后重新打开共享审核'
    for code in (source_code, target_code):
        if conn.execute("SELECT 1 FROM download_tasks WHERE video_code=? AND status IN ('pending','queued','running')", (code,)).fetchone():
            return '来源或目标还有转存提交待核查，请先完成已有任务'
        if conn.execute('SELECT 1 FROM mdc_publish_gate WHERE lower(owner_code)=lower(?)', (code,)).fetchone():
            return '来源或目标仍在发布处理中，请等待现有流程完成'
        if conn.execute('''SELECT 1 FROM supplement_publications p JOIN videos v ON v.id=p.video_id
                WHERE v.code=? AND p.state IN ('queued','publishing','needs_review')''', (code,)).fetchone():
            return '来源或目标还有补充发布待完成或核查，请先处理发布记录'
    return ''


def shared_candidate_blocked_reason(candidate, target_code):
    if candidate['state'] not in {'pending_review', 'assigned_pending'}:
        return '候选已发布或已忽略，请重新打开共享审核'
    if candidate['assigned_code'] not in (None, '', target_code):
        return '候选已分配给其他影片，请先核查原分组'
    try:
        CD2Client._normalize_candidate_path(candidate['candidate_path'])
    except (TypeError, ValueError):
        return '候选路径无法核验，请重新核查来源候选'
    return ''
