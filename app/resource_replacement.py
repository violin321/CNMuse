"""Explicit replacement of an unconsumed staged resource; no remote file writes.

Old candidates are archived, not reused by relative filename. Old submissions
remain protected history (``superseded`` is NOT confirmation of remote deletion).
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime
import hashlib
import json
import uuid

from fastapi import HTTPException

from app.coordination import BRIDGE_LOCK, PROCESS_LOCK
from app.cd2_client import CD2Client
from app.database import get_db, get_setting, register_job_retry_guard


class ResourceChanged(ValueError):
    """A local stale-resource decision with no third-party error content."""


def normalized_magnet(raw: str) -> str:
    try:
        return CD2Client.normalize_download_link(raw)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@contextmanager
def replacement_window(message="后台正在执行任务或核查落盘文件，请稍后重新打开更换窗口"):
    # Match the single-worker runtime: never detach a snapshot while a worker
    # or automatic publisher is using it outside a SQLite transaction.
    with ExitStack() as stack:
        for lock in (PROCESS_LOCK, BRIDGE_LOCK):
            if not lock.acquire(blocking=False):
                raise HTTPException(409, message)
            stack.callback(lock.release)
        yield


def _snapshot(conn, code):
    video = conn.execute("SELECT * FROM videos WHERE code=?", (code,)).fetchone()
    if not video:
        raise HTTPException(404, "影片不存在")
    tasks = [dict(r) for r in conn.execute(
        "SELECT * FROM download_tasks WHERE video_code=? ORDER BY id", (code,))]
    candidates = [dict(r) for r in conn.execute(
        "SELECT * FROM collection_candidates WHERE video_code=? ORDER BY id", (code,))]
    snapshot = {"video": dict(video), "tasks": tasks, "candidates": candidates}
    revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return snapshot, revision


def _eligible(conn, snapshot):
    v = snapshot["video"]
    code = v["code"]
    if conn.execute("SELECT 1 FROM supplement_batches WHERE video_id=? AND state='review'",(v['id'],)).fetchone():
        raise HTTPException(409,'该影片还有补充资源待确认，请先核查补充资源')
    from app.source_resources import batch_for
    if batch_for(conn, code):
        raise HTTPException(409, '该影片包含多条磁链，请在“源站磁链”中核查并选择参与统一审核的资源')
    if v["mdc_status"] != "collection_review" or v["download_status"] != "success" or v["in_emby"]:
        raise HTTPException(409, "仅能更换尚未入库的“多视频待确认”资源，请刷新影片状态")
    if v.get("mdc_override_saved_at") or v.get("emby_item_id"):
        raise HTTPException(409, "该影片已有刮削映射或入库记录，请先人工核查，未更换资源")
    active = [t for t in snapshot["tasks"] if t["status"] in {"pending", "queued", "running"}]
    if active:
        raise HTTPException(409, "该影片还有正在提交的 CD2 任务，请稍后重试")
    accepted = [t for t in snapshot["tasks"] if t["status"] == "success"]
    if not accepted or any(not t["staging_folder"] or not t["dest_folder"] for t in accepted):
        raise HTTPException(409, "旧资源没有可核验的独立暂存记录，不能安全更换")
    current = accepted[-1]
    if CD2Client.magnet_identity(current["magnet"]) != CD2Client.magnet_identity(v["magnet"]):
        raise HTTPException(409, "当前磁链与转存记录不一致，请先人工核查")
    for task in accepted:
        try:
            CD2Client.validate_staging_template(task["staging_folder"], task["dest_folder"], require_code=False)
        except ValueError as exc:
            raise HTTPException(409, "旧资源不在安全暂存区，未更换") from exc
        if conn.execute("SELECT 1 FROM download_tasks WHERE video_code!=? AND staging_folder=? LIMIT 1",
                        (code, task["staging_folder"])).fetchone():
            raise HTTPException(409, "暂存目录还被其他影片使用，请先核查共享资源")
    for c in snapshot['candidates']:
        if c['assigned_code'] and c['assigned_code'] != code:
            # A saved decision for another film belongs to the old resource.
            target = conn.execute('SELECT magnet FROM videos WHERE code=?', (c['assigned_code'],)).fetchone()
            if (target and CD2Client.magnet_identity(target['magnet'] or '') == CD2Client.magnet_identity(v['magnet'])
                    and c['state'] in {'assigned_pending', 'published_main', 'published_part'}):
                continue
        if c['state'] not in {'pending_review', 'ignored'} or c['assigned_code'] or c['part_number']:
            raise HTTPException(409, "旧候选已有本片分组或发布记录，请先处理原分组，未更换资源")
    if conn.execute("SELECT 1 FROM collection_candidates WHERE assigned_code=? LIMIT 1", (code,)).fetchone():
        raise HTTPException(409, "其他资源还有分配给本片的候选，请先处理原分组")
    if conn.execute("SELECT 1 FROM retained_resource_candidates WHERE assigned_code=? AND state='assigned_pending' LIMIT 1", (code,)).fetchone():
        raise HTTPException(409, "保留的旧资源还有分配给本片的候选，请先处理原分组")
    if conn.execute("SELECT 1 FROM mdc_publish_gate WHERE lower(owner_code)=lower(?)", (code,)).fetchone():
        raise HTTPException(409, "该影片仍持有发布锁，请等待发布流程自然结束；不会强制清锁")
    global_jobs = {"sync_actor", "sync_subscriptions", "backfill_actor", "reconcile_actor",
                   "reconcile_subscriptions", "organize_all", "emby_sync"}
    for job in conn.execute("SELECT job_type,payload FROM background_jobs WHERE status IN ('queued','running')"):
        payload = json.loads(job["payload"] or "{}")
        if job["job_type"] in global_jobs or code in [payload.get(k) for k in ("code", "source_code", "target_code")]:
            raise HTTPException(409, "还有转存、同步或发布任务在队列中，请完成后重新打开更换窗口")
    for key in ("scheduler_enabled", "mdcng_enabled", "mdcng_auto_trigger"):
        if get_setting(key, "true" if key != "mdcng_enabled" else "false").lower() != "true":
            raise HTTPException(409, "请先启用定时调度和 MDC-NG 自动协同，再更换并转存")
    client = CD2Client()
    if not client.staging_template:
        raise HTTPException(409, "请先配置独立暂存目录，不能直接将新资源送入刮削目录")
    try:
        CD2Client.validate_staging_template(client.staging_template, client.default_dest)
    except ValueError as exc:
        raise HTTPException(409, "当前暂存目录配置不安全，请先修正设置") from exc
    return current


def replacement_context(code: str):
    with get_db() as conn:
        snapshot, revision = _snapshot(conn, code)
        task = _eligible(conn, snapshot)
        identity = CD2Client.magnet_identity(snapshot['video']['magnet'])
        shared_codes = [r['code'] for r in conn.execute('SELECT code,magnet FROM videos WHERE code!=?', (code,))
                        if CD2Client.magnet_identity(r['magnet'] or '') == identity]
        return {"success": True, "revision": revision, "code": code,
                "old_magnet": snapshot["video"]["magnet"],
                "old_staging_folder": task["staging_folder"],
                "candidate_count": len(snapshot["candidates"]), "shared_codes": shared_codes}


def replace_resource(code: str, *, magnet: str, revision: str, confirmed: bool):
    if confirmed is not True:
        raise HTTPException(422, "请确认保留旧文件并使用独立目录重新转存")
    magnet = normalized_magnet(magnet)
    with replacement_window(), get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        replay = conn.execute("SELECT new_magnet,job_id FROM video_resource_replacements WHERE video_code=? AND expected_revision=?",
                              (code, revision)).fetchone()
        if replay:
            if CD2Client.magnet_identity(replay["new_magnet"]) != CD2Client.magnet_identity(magnet):
                raise HTTPException(409, "此确认窗口已经使用，请刷新后重新核查")
            return {"success": True, "queued": True, "duplicate": True, "job_id": replay["job_id"], "magnet": magnet}
        snapshot, actual = _snapshot(conn, code)
        if revision != actual:
            raise HTTPException(409, "影片、任务或候选已变化，请关闭窗口并重新核查")
        _eligible(conn, snapshot)
        v = snapshot["video"]
        identity = CD2Client.magnet_identity(magnet)
        if identity == CD2Client.magnet_identity(v["magnet"]):
            raise HTTPException(422, "新旧链接指向同一资源，请填写不同的 Magnet 或 ed2k 链接")
        for row in conn.execute("SELECT magnet FROM videos WHERE code!=? UNION ALL SELECT magnet FROM download_tasks WHERE status IN ('pending','success','running','queued','superseded')", (code,)):
            if CD2Client.magnet_identity(row["magnet"]) == identity:
                raise HTTPException(409, "新磁链已有影片或受保护的历史任务，请先核查共享资源；未更换也未重复提交")
        now = datetime.now().isoformat()
        client = CD2Client()
        base = client.format_dest_folder(client.staging_template, actor=v["actor_name"] or "", code=code, title=v["title"])
        staging = base.rstrip("/") + "--resource-" + uuid.uuid4().hex
        try:
            CD2Client.validate_staging_template(staging, client.default_dest, require_code=False)
            for task in snapshot["tasks"]:
                if task["staging_folder"]:
                    old = str(task["staging_folder"]).rstrip("/")
                    if staging == old or staging.startswith(old + "/") or old.startswith(staging + "/"):
                        raise ValueError("暂存目录重叠")
        except ValueError as exc:
            raise HTTPException(409, "无法生成与旧资源隔离的暂存目录，请核查目录配置") from exc
        cursor = conn.execute("""INSERT INTO video_resource_replacements
            (video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at)
            VALUES(?,?,?,?,?,?,?)""", (code, v["magnet"], magnet, revision, json.dumps(snapshot, ensure_ascii=False), staging, now))
        replacement_id = cursor.lastrowid
        from app.collection_resources import retain_candidates
        retain_candidates(conn, replacement_id, snapshot)
        conn.execute("""UPDATE download_tasks SET status='superseded',updated_at=?,
            error_message=COALESCE(error_message || '；','') || '资源已更换；旧文件保留，未确认远端删除'
            WHERE video_code=? AND status IN ('success','failed')""", (now, code))
        # Full candidate rows are retained in old_snapshot. Removing them from
        # the active manifest prevents an identical relative path in a new
        # torrent inheriting a previous review decision or size.
        conn.execute("DELETE FROM collection_candidates WHERE video_code=?", (code,))
        conn.execute("""UPDATE videos SET magnet=?,source='manual',download_status='pending',
            mdc_status='none',collection_count=NULL,media_type='movie',resource_staging_folder=?,updated_at=? WHERE code=?""",
                     (magnet, staging, now, code))
        job = conn.execute("""INSERT INTO background_jobs
            (job_type,payload,status,dedupe_key,created_at,updated_at)
            VALUES('push_video',?,'queued',?,?,?)""",
            (json.dumps({"code": code, "expected_magnet": magnet}), f"push_video:{code}", now, now))
        job_id = job.lastrowid
        conn.execute("UPDATE video_resource_replacements SET job_id=? WHERE id=?", (job_id, replacement_id))
    return {"success": True, "queued": True, "duplicate": False, "job_id": job_id,
            "magnet": magnet, "message": "资源已更换并排队转存；旧文件和历史保留，新资源使用独立暂存目录"}


def assert_job_resource_current(conn, job):
    """Old failed jobs may be retried, but never against a newer resource."""
    payload = job.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    for key in ("code", "source_code", "target_code"):
        code = payload.get(key)
        if code and job['job_type'] in {
            'push_video', 'push_source_resources', 'push_source_supplements',
            'resolve_collection_main_video', 'resolve_collection_parts', 'organize_video',
            'publish_assigned_collection_main', 'publish_assigned_collection_parts',
            'archive_detected_collection', 'repair_mdc_code_only',
        } and conn.execute("""SELECT 1 FROM supplement_publications p JOIN videos v ON v.id=p.video_id
            WHERE v.code=? AND p.state IN ('queued','publishing','needs_review')""", (code,)).fetchone():
            raise ResourceChanged('该影片有补充发布待完成或核查，请先处理发布记录')
        if key == 'source_code' and payload.get('resource_id') and job['job_type'] in {
            'publish_assigned_collection_main', 'publish_assigned_collection_parts'
        }:
            # Explicitly pinned old resources survive later changes to the
            # originating film. The target's resource epoch remains protected.
            from app.collection_resources import candidate_source
            candidate_source(conn, code, payload['resource_id'])
            continue
        if code and conn.execute("SELECT 1 FROM video_resource_replacements WHERE video_code=? AND created_at>? LIMIT 1",
                                 (code, job["created_at"])).fetchone():
            raise ResourceChanged("影片资源已经更换；旧任务不能重试，请从当前影片重新发起操作")


register_job_retry_guard(assert_job_resource_current)
