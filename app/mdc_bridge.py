"""Prepare real CD2 media files for MDC-NG's independent directory watcher.

No SSH, Docker socket, or pretend direct-scrape API is involved.
"""
from datetime import datetime
from app.database import (
    get_setting,
    log_event,
    get_db,
    record_collection_review,
    record_staging_probe,
    has_queued_manual_publication,
)
from app.mdc_publish_gate import (
    mark_publish_started,
    release_publish_slot,
    try_acquire_publish_slot,
)


class MDCBridge:
    _last_checked_id = 0
    _last_gate_notice = None

    def __init__(self):
        self.enabled = get_setting("mdcng_enabled", "false").lower() == "true"

    def scan_and_auto_bridge(self):
        """Only prepare newly accepted CD2 tasks after a real main video appears.

        Do not wash/delete torrent contents before MDC-NG attempts scraping.
        Older `none` records are deliberately excluded from automatic writes.
        """
        from app.cd2_client import CD2Client

        from app.ngi_pipeline import advance
        if advance():
            return

        now_iso = datetime.now().isoformat()
        with get_db() as conn:
            pending_ids = [r[0] for r in conn.execute("""
                SELECT id FROM videos WHERE download_status = 'success' AND mdc_status = 'pending'
                AND NOT EXISTS (SELECT 1 FROM video_resource_batches b WHERE b.video_code=videos.code AND b.state='review')
                AND NOT EXISTS (SELECT 1 FROM ngi_publications p WHERE p.video_id=videos.id
                    AND p.task_id=(SELECT max(d.id) FROM download_tasks d WHERE d.video_code=videos.code AND d.status='success'))
                AND NOT EXISTS (SELECT 1 FROM staging_probes sp WHERE sp.video_id=videos.id
                    AND sp.task_id=COALESCE((SELECT max(d.id) FROM download_tasks d WHERE d.video_code=videos.code AND d.status='success'), 0)
                    AND sp.next_probe_at IS NOT NULL AND julianday(sp.next_probe_at) > julianday(?))
                ORDER BY id
            """, (now_iso,))]
            if not pending_ids:
                return
            # Probe a rotating bounded batch, but the persistent publish gate
            # below allows at most one watched-tree mutation per run.
            cursor = MDCBridge._last_checked_id
            rotated = [i for i in pending_ids if i > cursor] + [i for i in pending_ids if i <= cursor]
            selected = rotated[:5]
            marks = ",".join("?" for _ in selected)
            rows = conn.execute(f"""
                SELECT v.*,
                       (SELECT t.id FROM download_tasks t
                        WHERE t.video_code = v.code AND t.status = 'success'
                        ORDER BY t.id DESC LIMIT 1) AS task_id,
                       (SELECT t.dest_folder FROM download_tasks t
                        WHERE t.video_code = v.code AND t.status = 'success'
                        ORDER BY t.id DESC LIMIT 1) AS task_dest_folder,
                       (SELECT t.staging_folder FROM download_tasks t
                        WHERE t.video_code = v.code AND t.status = 'success'
                        ORDER BY t.id DESC LIMIT 1) AS task_staging_folder
                FROM videos v WHERE v.id IN ({marks}) ORDER BY v.id
            """, selected).fetchall()

        by_id = {row["id"]: row for row in rows}
        rows = [by_id[item_id] for item_id in selected]
        # A human-selected part order must not compete with automatic publication.
        if has_queued_manual_publication():
            return
        cd2 = CD2Client()
        for v in rows:
            code = v["code"]
            slot = try_acquire_publish_slot(code)
            if not slot.get("acquired"):
                from app.coordination import request_publish_wakeup
                request_publish_wakeup(slot.get("remaining_seconds") or 1)
                notice = (slot.get("reason"), slot.get("owner_code"), slot.get("remaining_seconds"))
                if notice != MDCBridge._last_gate_notice:
                    if slot.get("reason") == "active":
                        log_event(
                            "INFO",
                            f"[串行发布锁] 等待 [{slot.get('owner_code')}] 的 MDC-NG 回调，暂不发布后续影片",
                            "mdcng",
                        )
                    else:
                        log_event(
                            "INFO",
                            f"[串行发布锁] 距上次发布不足安全间隔，约 {slot.get('remaining_seconds')} 秒后再检查",
                            "mdcng",
                        )
                    MDCBridge._last_gate_notice = notice
                return
            MDCBridge._last_gate_notice = None
            MDCBridge._last_checked_id = v["id"]
            if slot.get("stale_owner"):
                log_event(
                    "WARNING",
                    f"[串行发布锁] [{slot['stale_owner']}] 长时间未回调，已超时释放并继续处理 [{code}]",
                    "mdcng",
                )
            dest_folder = v["task_dest_folder"] or cd2.format_dest_folder(
                actor=v["actor_name"] or "未分类", code=code, title=v["title"]
            )
            staging_folder = v["task_staging_folder"] or ""
            try:
                if staging_folder:
                    result = cd2.publish_staged_video(staging_folder, dest_folder, code, v["title"])
                else:
                    result = cd2.prepare_main_video_for_mdc(dest_folder, code, v["title"])
            except Exception as exc:
                # The external write may have happened before the exception.
                # Keep the persistent owner until webhook or timeout rather than
                # risk publishing a second file concurrently.
                mark_publish_started(code)
                log_event("WARNING", f"[主视频预处理] [{code}] 调用异常: {type(exc).__name__}", "mdcng")
                return
            if not result.get("success"):
                status = result.get("status")
                with get_db() as conn:
                    record_staging_probe(
                        conn,
                        v["id"],
                        v["task_id"],
                        dir_readable=(status != "retry"),
                        candidate_count=int(result.get("candidate_count") or 0),
                        probe_status=str(status or "unknown"),
                        probe_error=str(result.get("message") or result.get("reason") or ""),
                    )
                    conn.commit()
                if status == "retry" and result.get("mutation_attempted") is False:
                    # Only an explicit pre-write failure is safe to release.
                    # Unknown/move/readback failures still retain durable protection.
                    release_publish_slot(code, notify=False)
                    log_event("WARNING", f"[发布预检] [{code}] 读取失败，未执行文件修改；本次占位已释放", "mdcng")
                    continue
                if status in ("waiting", "ambiguous"):
                    release_publish_slot(code, notify=False)
                else:
                    # `retry` can mean a move succeeded but readback failed.
                    mark_publish_started(code)
                if result.get("reason") == "multiple_main_videos":
                    candidate_count = max(2, int(result.get("candidate_count") or 2))
                    with get_db() as conn:
                        changed = record_collection_review(conn, code, candidate_count)
                    log_event(
                        "WARNING",
                        f"[主视频预处理] [{code}] 检测到 {candidate_count} 个不同主视频，已暂停 MDC-NG 发布并等待多视频人工确认",
                        "mdcng",
                    )
                    if changed:
                        from app.notifier import Notifier
                        Notifier.send_collection_review(dict(v), candidate_count)
                    continue
                # `waiting` is the expected state immediately after CD2 accepts a task.
                if status not in ("waiting", "retry"):
                    log_event("WARNING", f"[主视频预处理] [{code}] {result.get('message')}", "mdcng")
                if status == "retry":
                    log_event(
                        "WARNING",
                        f"[串行发布锁] [{code}] 外部文件状态未确认，保持锁定等待回调或超时复核",
                        "mdcng",
                    )
                    return
                continue
            mark_publish_started(code)
            with get_db() as conn:
                record_staging_probe(
                    conn,
                    v["id"],
                    v["task_id"],
                    dir_readable=True,
                    candidate_count=1,
                    probe_status="ready",
                    probe_error="",
                )
                conn.execute("UPDATE videos SET mdc_status = 'ready_for_mdc' WHERE code = ? AND mdc_status = 'pending'", (code,))
                changed = conn.execute("SELECT changes()").fetchone()[0]
                conn.commit()
            if changed:
                log_event("INFO", f"[主视频预处理] [{code}] 已确认并规范主视频，等待 NAS 端 MDC-NG 刮削回调", "mdcng")
            # Exactly one file may enter the watched tree during this scan.
            return
