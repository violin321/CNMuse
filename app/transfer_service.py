"""Single-video magnet update and CD2 offline transfer orchestration.

Extracted from ``app.api`` so background workers (``app.jobs``) and HTTP routes
share one durable submission path without creating a reverse ``jobs -> api``
dependency. Preserves ``transfer_intent`` reservation, cross-number magnet
protection, and remote idempotence invariants.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from app.cd2_client import CD2Client
from app.clock import now_iso
from app.database import get_db, get_setting, log_event, record_cd2_submission
from app.media_rules import magnet_identity as _magnet_identity
from app.notifier import Notifier


def save_video_magnet(code: str, magnet: str, *, auto_transfer: bool = False) -> dict[str, Any]:
    """Save one link, optionally queuing its exact resource in the same commit."""
    try:
        normalized = CD2Client.normalize_download_link(magnet)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    job = None
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        if not video:
            raise HTTPException(status_code=404, detail="影片不存在")
        from app.source_resources import _assert_idle, batch_for

        if _magnet_identity(video["magnet"]) != _magnet_identity(normalized):
            try:
                _assert_idle(conn, code, transfers=True)
                from app.supplemental_resources import assert_primary_change_safe

                assert_primary_change_safe(conn, video["id"])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if batch_for(conn, code):
                raise HTTPException(409, '该影片使用多磁链审核，请从“源站全部磁链”管理资源')
            for publishing_job in conn.execute(
                "SELECT payload FROM background_jobs WHERE status IN ('queued','running') "
                "AND job_type IN ('publish_assigned_collection_main','publish_assigned_collection_parts')"
            ):
                payload_json = json.loads(publishing_job["payload"] or "{}")
                if code in (payload_json.get("source_code"), payload_json.get("target_code")):
                    raise HTTPException(409, "还有共享资源发布任务，请完成后再修改磁链")
            protected = conn.execute(
                """SELECT id FROM download_tasks WHERE video_code = ?
                   AND status IN ('pending', 'success', 'running', 'queued', 'superseded') LIMIT 1""",
                (code,),
            ).fetchone()
            if protected or video["download_status"] == "success":
                raise HTTPException(
                    status_code=409,
                    detail="该影片已有 CD2 接受的任务；请先核查远端文件，不能直接更换磁链",
                )
        else:
            # A renamed ED2K link must not replace the accepted audit pointer.
            normalized = video["magnet"]
        if auto_transfer:
            try:
                _assert_idle(conn, code)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if batch_for(conn, code) or conn.execute(
                "SELECT 1 FROM supplement_batches WHERE video_id=? AND state='review'",
                (video["id"],),
            ).fetchone():
                raise HTTPException(409, "该影片已有多磁链或补充资源审核，请从资源审核流程继续处理")
            if (
                video["in_emby"]
                or video["download_status"] == "success"
                or (video["mdc_status"] or "none") not in {"none", "pending", ""}
            ):
                raise HTTPException(409, "该影片已进入候选审核、刮削或入库流程，请先核查原资源")
            if (video["media_type"] or "movie") == "collection":
                raise HTTPException(409, '该条目是合集，请先保存资源链接，再单独选择“归档合集”')
            if conn.execute(
                """SELECT 1 FROM download_tasks WHERE video_code=?
                   AND status IN ('pending','queued','running','success','superseded') LIMIT 1""",
                (code,),
            ).fetchone():
                raise HTTPException(409, '该影片已有受保护的转存任务，请核查任务或使用“更换资源”')
            active = conn.execute(
                """SELECT id,status,job_type,payload FROM background_jobs
                   WHERE dedupe_key=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1""",
                (f"push_video:{code}",),
            ).fetchone()
            if active:
                try:
                    active_payload = json.loads(active["payload"] or "{}")
                except (ValueError, TypeError):
                    active_payload = {}
                if not isinstance(active_payload, dict):
                    active_payload = {}
                expected = active_payload.get("expected_magnet") or video["magnet"]
                if active["job_type"] != "push_video" or _magnet_identity(expected) != _magnet_identity(normalized):
                    raise HTTPException(409, "该影片还有其他资源转存任务，请完成后再保存并转存")
                job = {"id": active["id"], "status": active["status"], "duplicate": True}
        now = now_iso()
        if normalized != video["magnet"] or (auto_transfer and video["source"] != "manual"):
            conn.execute(
                "UPDATE videos SET magnet = ?, source = 'manual', updated_at = ? WHERE id = ?",
                (normalized, now, video["id"]),
            )
        # Keep the saved pointer represented immediately; discovery history is
        # retained by the same helper used by source-page observations.
        from app.source_resources import sync_source_links

        sync_source_links(conn, video["id"], [normalized])
        if auto_transfer:
            conn.execute("UPDATE videos SET download_status='pending' WHERE id=?", (video["id"],))
        if auto_transfer and job is None:
            # Do not call enqueue_background_job here: its separate connection
            # would split the saved pointer from the queue acknowledgement.
            try:
                cursor = conn.execute(
                    """INSERT INTO background_jobs
                       (job_type,payload,status,dedupe_key,attempts,max_attempts,created_at,updated_at)
                       VALUES('push_video',?,'queued',?,0,1,?,?)""",
                    (
                        json.dumps({"code": code, "expected_magnet": normalized}, ensure_ascii=False),
                        f"push_video:{code}",
                        now,
                        now,
                    ),
                )
            except sqlite3.Error as exc:
                raise HTTPException(503, "转存排队失败，资源链接未保存，请稍后重试") from exc
            job = {"id": cursor.lastrowid, "status": "queued", "duplicate": False}
    if job:
        log_event("INFO", f"手动保存影片资源链接 [{code}] 并排队转存 #{job['id']}", "api")
        return {
            "success": True,
            "magnet": normalized,
            "queued": True,
            "job_id": job["id"],
            "duplicate": job["duplicate"],
            "status": job["status"],
            "message": f"[{code}] 资源链接已保存并排队转存；CD2 接受结果待核查",
        }
    log_event("INFO", f"手动保存影片资源链接 [{code}]（未提交 CD2）", "api")
    return {"success": True, "message": f"[{code}] 资源链接已保存，尚未提交 CD2", "magnet": normalized}


def push_video_download(
    code: str,
    *,
    dest_folder: Optional[str] = None,
    custom_magnet: Optional[str] = None,
    archive_collection: bool = False,
) -> Any:
    """Execute the single-video CD2 offline transfer with durable reservation."""
    target_dest = dest_folder

    with get_db() as conn:
        v = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()

    if not v:
        raise HTTPException(status_code=404, detail="视频不存在")

    from app.source_resources import batch_for, source_links, submit_resources

    with get_db() as conn:
        from app.source_review import assert_source_usable

        if not custom_magnet:
            try:
                assert_source_usable(conn, code)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        multiple_links = len(source_links(conn, code)) > 1
        multi_batch = batch_for(conn, code)
        has_supplement_history = (
            conn.execute(
                "SELECT 1 FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id WHERE b.video_id=? LIMIT 1",
                (v["id"],),
            ).fetchone()
            is not None
        )
    if (
        multiple_links
        and not custom_magnet
        and (v["source"] != "manual" or multi_batch)
        and (multi_batch or not has_supplement_history)
    ):
        try:
            return submit_resources(code, dest_folder=target_dest, retry_failed=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    is_collection = (v["media_type"] or "movie") == "collection"
    if is_collection and not archive_collection:
        raise HTTPException(
            status_code=409,
            detail="该条目是多文件合集，请使用“归档合集”；合集不会进入 MDC-NG 单片流程",
        )
    if archive_collection and not is_collection:
        raise HTTPException(status_code=400, detail="普通影片不能使用合集归档模式")
    if archive_collection:
        target_dest = target_dest or get_setting(
            "cd2_collection_folder", "/115/麻豆影视合集/{actor}/[{code}] {title}"
        )
        regular_dest = get_setting("cd2_dest_folder", "/115/麻豆影视/{actor}")
        staging_dest = get_setting("cd2_staging_folder", "")
        try:
            CD2Client.validate_staging_template(target_dest, regular_dest)
            CD2Client.validate_staging_template(staging_dest, target_dest)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"合集归档目录不安全: {exc}") from exc

    magnet = custom_magnet or v["magnet"]
    if not magnet:
        raise HTTPException(status_code=400, detail="该作品尚无磁力链接，无法推送")

    if custom_magnet and custom_magnet != v["magnet"]:
        save_video_magnet(code, custom_magnet)
        with get_db() as conn:
            v = conn.execute("SELECT * FROM videos WHERE code=?", (code,)).fetchone()
        magnet = v["magnet"]

    probe_cd2 = CD2Client()
    probe_dest = probe_cd2.format_dest_folder(
        target_dest or probe_cd2.default_dest,
        actor=v["actor_name"] or "",
        code=v["code"],
        title=v["title"],
    )
    magnet_identity = _magnet_identity(magnet)
    with get_db() as conn:
        if magnet_identity:
            shared_rows = conn.execute(
                """SELECT video_code, magnet, status, id, dest_folder, staging_folder
                   FROM download_tasks
                   WHERE video_code != ? AND status IN ('pending','success','running','queued','superseded')""",
                (v["code"],),
            ).fetchall()
            for shared in shared_rows:
                if _magnet_identity(shared["magnet"] if "magnet" in shared.keys() else "") == magnet_identity:
                    message = f"该磁链已由 [{shared['video_code']}] 提交；未重复推送，请先审核共享资源中的候选文件归属"
                    log_event("INFO", f"跳过共享磁链推送: [{code}] -> [{shared['video_code']}]", "cd2")
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "duplicate": True,
                            "shared_resource": True,
                            "transfer_outcome": "shared_resource_review",
                            "status": shared["status"],
                            "message": message,
                            "error": message,
                            "dest_folder": shared["dest_folder"] or probe_dest,
                            "task_id": None,
                        },
                    )
            shared_videos = conn.execute(
                "SELECT code, magnet FROM videos WHERE code != ? AND magnet IS NOT NULL AND magnet != ''",
                (v["code"],),
            ).fetchall()
            for shared in shared_videos:
                if _magnet_identity(shared["magnet"]) == magnet_identity:
                    message = f"该磁链已被 [{shared['code']}] 记录；未重复推送，请先审核是否同片或多合集资源"
                    log_event("INFO", f"拦截跨番号共享磁链: [{code}] -> [{shared['code']}]", "cd2")
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "duplicate": True,
                            "shared_resource": True,
                            "transfer_outcome": "shared_resource_review",
                            "status": "known_resource",
                            "message": message,
                            "error": message,
                            "dest_folder": probe_dest,
                            "task_id": None,
                        },
                    )
        conn.create_function("magnet_key", 1, _magnet_identity, deterministic=True)
        duplicate = conn.execute(
            """SELECT id, status, dest_folder, staging_folder, external_task_id, created_at
               FROM download_tasks
               WHERE video_code = ? AND magnet_key(magnet) = ?
                 AND status IN ('pending', 'success', 'running', 'queued', 'superseded')
               ORDER BY id DESC LIMIT 1""",
            (v["code"], magnet_identity),
        ).fetchone()
    if duplicate:
        message = "本地记录显示该影片已提交；如果你已在 CD2 后台删除任务和文件，请到「离线转存」解除本地重复保护"
        log_event("INFO", f"跳过重复 CD2 推送: [{code}] ({duplicate['status']})，本地任务 #{duplicate['id']} 仍保留", "cd2")
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "duplicate": True,
                "is_duplicate": True,
                "transfer_outcome": "local_protected",
                "status": duplicate["status"],
                "message": message,
                "error": message,
                "dest_folder": duplicate["dest_folder"] or probe_dest,
                "task_id": duplicate["external_task_id"],
            },
        )

    from app.transfer_intent import reserve_single_transfer

    try:
        intent = reserve_single_transfer(
            dict(v),
            probe_dest,
            downloader="cd2_collection" if archive_collection else "cd2",
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not intent["reserved"]:
        return JSONResponse(status_code=409, content=intent["protection_result"])
    reservation_id = intent["task_id"]

    cd2 = CD2Client()
    try:
        push_res = cd2.add_offline_task(
            magnet=magnet,
            actor=v["actor_name"] or "",
            code=v["code"],
            title=v["title"],
            dest_folder=target_dest,
            cover_url=v["cover_url"] or "",
            publish_time=v["publish_time"] or "",
            category=v["category"] or "",
            detail_url=v["detail_url"] or "",
            staging_override=v["resource_staging_folder"] or None,
            force_direct=archive_collection,
            inject_nfo=not archive_collection,
        )
    except Exception:
        with get_db() as conn:
            conn.execute(
                "UPDATE download_tasks SET error_message = ?, updated_at = ? WHERE id = ?",
                ("CD2 提交结果未确认；请先核查远端任务及文件，确认后再解除本地重复保护", now_iso(), reservation_id),
            )
            conn.execute(
                "UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'",
                (code,),
            )
            conn.commit()
        raise

    now = now_iso()
    with get_db() as conn:
        err_val = push_res.get("message") if push_res.get("is_duplicate") else push_res.get("error")
        conn.execute(
            """
            UPDATE download_tasks
            SET dest_folder = ?, staging_folder = ?, status = ?, error_message = ?,
                external_task_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                push_res.get("dest_folder") or probe_dest,
                push_res.get("staging_folder") or None,
                push_res.get("status") or "failed",
                err_val,
                push_res.get("task_id"),
                now,
                reservation_id,
            ),
        )
        if push_res.get("success"):
            if archive_collection:
                conn.execute(
                    "UPDATE videos SET download_status = 'success', mdc_status = 'collection_archived' WHERE code = ?",
                    (code,),
                )
            else:
                record_cd2_submission(conn, code, reset_mdc=not bool(push_res.get("already_present")))
        elif push_res.get("status") == "pending":
            conn.execute(
                "UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'",
                (code,),
            )
        else:
            conn.execute("UPDATE videos SET download_status = 'failed' WHERE code = ?", (code,))
        conn.commit()

    if push_res.get("success"):
        if archive_collection:
            push_res["collection_archived"] = True
            push_res["message"] = "合集已提交至 CD2 独立归档目录，不会进入 MDC-NG 单片流程"
        Notifier.send_download_accepted(dict(v), push_res)

    return push_res
