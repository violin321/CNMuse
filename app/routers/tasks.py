"""Download task and durable background job endpoints."""
from __future__ import annotations

from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.cd2_client import CD2Client
from app.clock import now_iso
from app.database import (
    get_background_job_status,
    get_background_job_summary,
    get_db,
    list_background_jobs,
    log_event,
    record_cd2_submission,
    retry_background_job,
)
from app.media_rules import magnet_identity
from app.notifier import Notifier

router = APIRouter()


class TaskBatchModel(BaseModel):
    ids: List[int]


def _validated_task_ids(payload: TaskBatchModel) -> List[int]:
    ids = sorted({int(task_id) for task_id in payload.ids if int(task_id) > 0})
    if not ids:
        raise HTTPException(status_code=422, detail="至少选择一条任务")
    if len(ids) > 100:
        raise HTTPException(status_code=422, detail="单次最多操作 100 条任务")
    return ids


@router.get("/api/tasks")
def list_tasks(
    status: Optional[Literal["active", "pending", "success", "failed", "skipped", "released", "superseded"]] = None,
    q: Optional[str] = Query(default=None, max_length=100),
    actor: Optional[str] = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
):
    offset = (page - 1) * limit
    where_clauses = []
    params = []
    if status == "active":
        where_clauses.append("status IN ('pending', 'queued', 'running')")
    elif status:
        where_clauses.append("status = ?")
        params.append(status)
    q_text = q.strip() if isinstance(q, str) else ""
    actor_text = actor.strip() if isinstance(actor, str) else ""
    if q_text:
        query = f"%{q_text}%"
        where_clauses.append("(video_code LIKE ? OR video_title LIKE ? OR actor_name LIKE ? OR dest_folder LIKE ?)")
        params.extend([query, query, query, query])
    if actor_text:
        where_clauses.append("actor_name = ?")
        params.append(actor_text)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM download_tasks {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM download_tasks {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()

    return {
        "tasks": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "limit": limit,
    }


@router.get("/api/tasks/actors")
def list_task_actors():
    with get_db() as conn:
        rows = conn.execute(
            """SELECT actor_name, COUNT(*) AS task_count
               FROM download_tasks
               WHERE actor_name IS NOT NULL AND TRIM(actor_name) != ''
               GROUP BY actor_name
               ORDER BY actor_name COLLATE NOCASE ASC"""
        ).fetchall()
    return {"actors": [dict(row) for row in rows]}


@router.post("/api/tasks/batch-release")
def release_tasks_batch(payload: TaskBatchModel):
    """Release local CD2 idempotence locks in one explicit, auditable action."""
    ids = _validated_task_ids(payload)
    now = now_iso()
    released_codes = set()
    released_count = 0
    with get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, video_code, magnet, status FROM download_tasks WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="未找到可操作的任务")
        active_rows = [row for row in rows if row["status"] in ("pending", "queued", "running", "success")]
        if not active_rows:
            raise HTTPException(status_code=409, detail="所选任务没有可解除的 CD2 提交保护")

        groups = {(row["video_code"], row["magnet"]) for row in active_rows}
        for video_code, magnet in groups:
            changed = conn.execute(
                """UPDATE download_tasks
                   SET status = 'released',
                       error_message = ?,
                       updated_at = ?
                   WHERE video_code = ? AND magnet = ?
                     AND status IN ('pending', 'queued', 'running', 'success')""",
                ("用户确认 CD2 任务及文件已删除；已解除本地重复保护，可重新提交", now, video_code, magnet),
            ).rowcount
            released_count += changed
            released_codes.add(video_code)
            remaining = conn.execute(
                """SELECT 1 FROM download_tasks
                   WHERE video_code = ? AND magnet = ?
                     AND status IN ('pending', 'queued', 'running', 'success')
                   LIMIT 1""",
                (video_code, magnet),
            ).fetchone()
            if not remaining:
                conn.execute(
                    "UPDATE videos SET download_status = 'pending' WHERE code = ? AND download_status = 'success'",
                    (video_code,),
                )
        conn.commit()

    log_event("WARNING", f"批量解除 CD2 本地重复保护: {', '.join(sorted(released_codes))}，共 {released_count} 条记录", "cd2")
    return {
        "success": True,
        "released_count": released_count,
        "message": f"已解除 {released_count} 条本地重复保护，可重新提交",
    }


@router.delete("/api/tasks/batch-delete")
def delete_tasks_batch(payload: TaskBatchModel):
    """Delete local task history only; never deletes remote CD2 tasks or files."""
    ids = _validated_task_ids(payload)
    with get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, video_code, status FROM download_tasks WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="未找到可删除的任务记录")
        protected = [row for row in rows if row["status"] in ("pending", "queued", "running", "success", "superseded")]
        if protected:
            codes = sorted({row["video_code"] for row in protected})
            raise HTTPException(
                status_code=409,
                detail=f"所选任务包含仍受保护的提交记录（{', '.join(codes)}）；请先确认 CD2 已删除并解除本地保护",
            )
        conn.execute(f"DELETE FROM download_tasks WHERE id IN ({placeholders})", ids)
        deleted = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()

    log_event("INFO", f"批量删除本地转存记录: {deleted} 条；未操作 CD2 远端任务或文件", "cd2")
    return {
        "success": True,
        "deleted_count": int(deleted),
        "message": f"已删除 {deleted} 条本地任务记录（未操作 CD2 文件）",
    }


@router.post("/api/tasks/{task_id}/release")
def release_task(task_id: int):
    """Release a stale local CD2 idempotence lock after the user verified remote deletion."""
    now = now_iso()
    with get_db() as conn:
        task = conn.execute("SELECT * FROM download_tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] not in ("pending", "queued", "running", "success"):
            raise HTTPException(status_code=409, detail="该任务当前没有可解除的 CD2 提交保护")

        changed = conn.execute(
            """UPDATE download_tasks
               SET status = 'released',
                   error_message = ?,
                   updated_at = ?
               WHERE video_code = ? AND magnet = ?
                 AND status IN ('pending', 'queued', 'running', 'success')""",
            ("用户确认 CD2 任务及文件已删除；已解除本地重复保护，可重新提交", now, task["video_code"], task["magnet"]),
        ).rowcount
        remaining_active = conn.execute(
            """SELECT 1 FROM download_tasks
               WHERE video_code = ? AND magnet = ?
                 AND status IN ('pending', 'queued', 'running', 'success')
               LIMIT 1""",
            (task["video_code"], task["magnet"]),
        ).fetchone()
        if not remaining_active:
            conn.execute(
                "UPDATE videos SET download_status = 'pending' WHERE code = ? AND download_status = 'success'",
                (task["video_code"],),
            )
        conn.commit()

    log_event(
        "WARNING",
        f"已解除 CD2 本地重复保护: [{task['video_code']}]，影响 {changed} 条本地记录；请确认远端任务和文件确已删除",
        "cd2",
    )
    return {
        "success": True,
        "released_count": changed,
        "message": f"已解除 [{task['video_code']}] 的本地重复保护，可重新提交 CD2",
    }


@router.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: int):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task_row = conn.execute("SELECT * FROM download_tasks WHERE id = ?", (task_id,)).fetchone()
        task = dict(task_row) if task_row else None
        video_row = (
            conn.execute("SELECT * FROM videos WHERE code = ?", (task["video_code"],)).fetchone()
            if task
            else None
        )
        video = dict(video_row) if video_row else None

        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        member = conn.execute(
            "SELECT link_id FROM video_resource_members WHERE video_code=? AND task_id=?",
            (task["video_code"], task_id),
        ).fetchone()
        if task["status"] == "superseded" or (
            not member and video and magnet_identity(task["magnet"]) != magnet_identity(video["magnet"])
        ):
            raise HTTPException(409, "影片资源已经更换，不能重试旧资源任务；请从当前影片发起转存")
        if task["status"] in ("pending", "queued", "running", "success"):
            raise HTTPException(409, "该任务仍在排队或已被接受，不能重复提交")
        link_id = member["link_id"] if member else None
        if not member:
            conn.execute("UPDATE download_tasks SET status='pending',updated_at=? WHERE id=?", (now_iso(), task_id))

    if link_id is not None:
        from app.source_resources import submit_resources

        try:
            return submit_resources(task["video_code"], retry_failed=True, only_link_id=link_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    cd2 = CD2Client()
    stage = (video or {}).get("resource_staging_folder") or task["staging_folder"] or None
    try:
        push_res = cd2.add_offline_task(
            magnet=task["magnet"],
            actor=task["actor_name"] or "",
            code=task["video_code"] or "",
            title=task["video_title"] or "",
            dest_folder=task["dest_folder"],
            staging_override=stage,
            force_direct=not bool(stage),
        )
    except Exception:
        with get_db() as conn:
            conn.execute(
                "UPDATE download_tasks SET error_message=?,updated_at=? WHERE id=? AND status='pending'",
                ("CD2 提交结果未确认；请先核查远端任务及文件，本地预留保护保留", now_iso(), task_id),
            )
            conn.execute(
                "UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'",
                (task["video_code"],),
            )
        raise

    now = now_iso()
    with get_db() as conn:
        conn.execute(
            """
            UPDATE download_tasks SET
                status = ?,
                error_message = ?,
                external_task_id = ?,
                dest_folder = ?,
                staging_folder = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                push_res.get("status"),
                push_res.get("error"),
                push_res.get("task_id"),
                push_res.get("dest_folder") or task.get("dest_folder"),
                push_res.get("staging_folder") or task.get("staging_folder"),
                now,
                task_id,
            ),
        )
        if push_res.get("success"):
            record_cd2_submission(conn, task["video_code"], reset_mdc=not bool(push_res.get("already_present")))
        elif push_res.get("status") == "pending":
            conn.execute(
                "UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'",
                (task["video_code"],),
            )
        conn.commit()

    if push_res.get("success"):
        notification_video = video or {
            "code": task.get("video_code") or "",
            "title": task.get("video_title") or task.get("video_code") or "未命名作品",
            "actor_name": task.get("actor_name") or "",
            "magnet": task.get("magnet") or "",
        }
        Notifier.send_download_accepted(notification_video, push_res)

    return push_res


@router.get("/api/jobs")
def get_jobs(limit: int = Query(default=50, ge=1, le=200)):
    return {"jobs": list_background_jobs(limit), "summary": get_background_job_summary()}


@router.get("/api/jobs/{job_id}")
def get_job_status(job_id: int):
    job = get_background_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="后台任务不存在")
    return job


@router.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: int):
    try:
        result = retry_background_job(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log_event("INFO", f"后台任务 #{job_id} 已由控制台手动重新排队", "jobs")
    return {"success": True, **result}
