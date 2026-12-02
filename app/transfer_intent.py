"""Persist one single-link transfer intent before any external submission.

HTTP and subscription callers share this local reservation. This module does
not contact CD2, schedule work, mutate the film's pipeline, or infer whether a
previous remote request completed.
"""
from datetime import datetime

from app.cd2_client import CD2Client
from app.database import get_db


def reserve_single_transfer(video_snapshot, dest_folder, downloader='cd2'):
    """Return a committed intent or the existing resource protection.

    ``video_snapshot`` is the complete film row read by the caller. Both its
    original link text and staging generation must still match. A pending
    intent remains protected after an interruption until explicitly reconciled
    or released; reserving it never changes ``videos.download_status``.
    """
    video = dict(video_snapshot)
    code = video.get('code')
    identity = CD2Client.magnet_identity(video.get('magnet') or '')
    if not code or not identity:
        raise ValueError('影片缺少可核验的资源链接，未提交转存')
    now = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
        if (not current or current['id'] != video.get('id')
                or current['magnet'] != video.get('magnet')
                or current['resource_staging_folder'] != video.get('resource_staging_folder')):
            raise ValueError('影片资源已经变化，请刷新后再转存')
        if any(current[key] != video.get(key) for key in
               ('title', 'actor_name', 'category', 'publish_time', 'cover_url', 'detail_url', 'source', 'media_type', 'collection_count')):
            raise ValueError('影片元数据已经变化，请刷新后再转存')
        publication = conn.execute("""SELECT 1 FROM supplement_publications
            WHERE video_id=? AND state IN ('queued','publishing','needs_review') LIMIT 1""",
            (current['id'],)).fetchone()
        if publication:
            raise ValueError('该影片还有补充发布待完成或核查，请先处理发布记录')
        for task in conn.execute("""SELECT id,video_code,magnet,status,dest_folder,staging_folder,external_task_id
                FROM download_tasks WHERE status IN ('pending','queued','running','success','superseded')
                ORDER BY id DESC"""):
            if CD2Client.magnet_identity(task['magnet']) != identity:
                continue
            shared = task['video_code'] != code
            message = (f"该资源已由 [{task['video_code']}] 预留或提交；请先审核共享资源，未重复推送" if shared else
                       '本地记录显示该影片已预留或提交；请核查 CD2 任务及文件后再解除本地重复保护')
            protection = {
                'success': False, 'duplicate': True, 'is_duplicate': True,
                'shared_resource': shared, 'status': task['status'],
                'video_code': task['video_code'], 'local_task_id': task['id'],
                'dest_folder': task['dest_folder'] or dest_folder,
                'staging_folder': task['staging_folder'],
                'external_task_id': task['external_task_id'], 'task_id': task['external_task_id'],
                'transfer_outcome': 'shared_resource_review' if shared else 'local_protected',
                'message': message, 'error': message,
            }
            return {'reserved': False, 'task_id': None, 'protection_result': protection}
        supplement = conn.execute("""SELECT m.id,m.status,m.staging_folder,v.code
            FROM supplement_members m JOIN supplement_batches b ON b.id=m.batch_id
            JOIN videos v ON v.id=b.video_id
            WHERE m.identity=? AND m.status IN ('pending','success','uncertain') LIMIT 1""",
            (identity,)).fetchone()
        if supplement:
            message = '该资源已在补充资源流程中保留，请先核查，未重复提交'
            return {'reserved': False, 'task_id': None, 'protection_result': {
                'success': False, 'duplicate': True, 'shared_resource': supplement['code'] != code,
                'status': supplement['status'], 'video_code': supplement['code'],
                'supplement_member_id': supplement['id'], 'dest_folder': dest_folder,
                'staging_folder': supplement['staging_folder'], 'external_task_id': None, 'task_id': None,
                'transfer_outcome': 'supplement_resource_review', 'message': message, 'error': message,
            }}
        task_id = conn.execute("""INSERT INTO download_tasks
            (video_id,video_code,video_title,actor_name,magnet,dest_folder,staging_folder,
             downloader,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
            (current['id'], code, current['title'], current['actor_name'], current['magnet'],
             dest_folder, current['resource_staging_folder'], downloader, now, now)).lastrowid
    return {'reserved': True, 'task_id': task_id, 'protection_result': None}
