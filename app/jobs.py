"""Durable in-process worker backed by SQLite job state.

The queue survives container restarts and uses an atomic SQLite claim so multiple
web workers cannot execute the same job concurrently. External operations may be non-idempotent; interrupted writes require manual review.
"""
from __future__ import annotations

from typing import Any, Callable
from datetime import datetime, timedelta
from pathlib import Path
import hashlib
import re

from app.clock import now_iso
from app.coordination import PROCESS_LOCK, PublishSlotBusy
from app.media_rules import magnet_identity, mdc_safe_stem
from app.resource_replacement import ResourceChanged
from app.database import (
    DB_PATH,
    get_setting,
    claim_background_job,
    defer_background_job,
    enqueue_background_job,
    finish_background_job,
    get_db,
    log_event,
    link_background_job_children,
    mark_collection_candidates,
)

_PROCESS_LOCK = PROCESS_LOCK


class PublishResultError(RuntimeError):
    """Only retain a fixed category, never upstream path, URL or credential text."""

    def __init__(self, status: str):
        self.status = status if status in {"ambiguous", "waiting", "retry"} else "unknown"
        super().__init__(self.status)


def _require_publish_success(result: dict[str, Any]) -> None:
    if not result.get("success"):
        raise PublishResultError(str(result.get("status") or "unknown"))


class PartialJobError(RuntimeError):
    """A scrape wrote useful rows but could not prove the run was complete."""

    def __init__(self, message: str, result: dict[str, Any]):
        super().__init__(message)
        self.result = result


def _require_success(result: Any, fallback: str) -> Any:
    if isinstance(result, dict) and result.get("success") is False:
        # Keep bounded counters for a partial scrape so the UI can distinguish
        # "some rows were imported" from "the job never ran".
        if result.get("partial") is True:
            raise PartialJobError(fallback, result)
        # Never persist an upstream error: it may contain URLs, tokens or headers.
        raise RuntimeError(fallback)
    return result


def _compact_result(result: Any) -> dict[str, Any]:
    """Persist only bounded, typed counters; upstream strings can contain secrets."""
    if not isinstance(result, dict):
        return {"completed": True}
    allowed_counts = {
        "total", "new", "updated", "total_found", "new_count", "pushed_count",
        "discovered_new", "metadata_updated", "unchanged_count",
        "completed", "failed", "submitted_count", "failed_count", "uncertain_count", "resource_count",
        "synced_actors", "total_pushed", "matched_count", "total_emby_items",
        "deleted_junk_count", "pages_scanned", "last_page", "listed_count",
        "failed_page_count", "failed_detail_count", "transfer_queued", "transfer_skipped", "candidate_count",
        "queued_actors", "duplicate_actors", "queued", "cached", "skipped", "policy_skipped", "downloaded", "checked", "missing_previews",
        "mdc_reconciled", "duplicate_candidates", "studio_total", "studio_new", "studio_updated",
    }
    compact: dict[str, Any] = {"completed": True}
    for key in allowed_counts:
        value = result.get(key)
        if type(value) is int and 0 <= value <= 10_000_000:
            compact[key] = value
    if result.get("history_complete") is True:
        compact["history_complete"] = True
    if result.get("reconciled") is True:
        compact["reconciled"] = True
    if result.get("partial") is True:
        compact["partial"] = True
    if result.get("complete") is True:
        compact["complete"] = True
    if result.get("review_required") is True:
        compact["review_required"] = True
    if result.get("collection_archived") is True:
        compact["collection_archived"] = True
    if result.get("main_video_selected") is True:
        compact["main_video_selected"] = True
    if result.get("skipped") is True:
        compact["skipped"] = True
    if result.get("cached") is True:
        compact["cached"] = True
    for key in ('files_published', 'library_pending'):
        if result.get(key) is True:
            compact[key] = True
    return compact


def _history_transfer_eligible(conn, actor_name: str, code: str | None = None):
    """One policy for historical queue creation and the last check before CD2.

    A historical scrape is metadata-only until complete. Explicit history
    transfers only cover the subscribed date range, never a shared title from
    an unrelated actor. Do not retry any prior external attempt automatically.
    """
    from app.actor_identity import resolve_source_actor
    try:
        actor = resolve_source_actor(conn,name=actor_name)
    except LookupError:
        actor = None
    if not actor or not actor["is_subscribed"] or get_setting("auto_push_download", "true").lower() != "true":
        return []
    start = str(actor["subscription_start_date"] or "").strip()
    query = """SELECT v.* FROM videos v
        WHERE EXISTS (SELECT 1 FROM video_actors va WHERE va.video_id = v.id AND va.actor_id = ?)
          AND COALESCE(v.media_type, 'movie') != 'collection'
          AND COALESCE(v.mdc_status, 'none') NOT IN ('collection_review', 'duplicate_covered')
          AND COALESCE(v.in_emby, 0) = 0
          AND TRIM(COALESCE(v.magnet, '')) != ''
          AND NOT EXISTS (SELECT 1 FROM download_tasks d WHERE d.video_code = v.code OR d.magnet = v.magnet)
    """
    params: list[Any] = [actor["id"]]
    if start and start != "all":
        # Date-limited subscriptions never silently transfer undated history.
        query += " AND substr(COALESCE(v.publish_time, ''), 1, 10) GLOB '????-??-??' AND substr(v.publish_time, 1, 10) >= ?"
        params.append(start)
    if code is not None:
        query += " AND v.code = ?"
        params.append(code)
    query += " ORDER BY v.publish_time DESC, v.id DESC"
    from app.source_metadata import load_detail_cache, transfer_metadata_matches
    from app.subscription_guardrails import evaluate_auto_transfer_guardrails
    blacklist = get_setting("keyword_blacklist", "")
    try:
        max_actors_cap = max(0, int(get_setting("subscription_max_actors_per_video", "0") or 0))
    except (TypeError, ValueError):
        max_actors_cap = 0
    eligible = []
    for row in conn.execute(query, params).fetchall():
        observed = load_detail_cache(conn, row["id"], row["detail_url"])
        if (observed and actor["id"] in observed.get("verified_actor_ids", [])
                and transfer_metadata_matches(dict(row), observed)):
            guard = evaluate_auto_transfer_guardrails(
                title=row["title"] or "",
                verified_actor_ids=observed.get("verified_actor_ids"),
                keyword_blacklist=blacklist,
                max_actors_per_video=max_actors_cap,
                pushed_so_far=0,
                max_push_per_run=0,
            )
            if not guard["allowed"]:
                continue
            eligible.append(row["code"])
    return eligible


def queue_actor_history_transfers(actor_name: str) -> dict[str, Any]:
    """Queue eligible existing films after full history completes, including legacy imports."""
    with get_db() as conn:
        from app.actor_identity import resolve_source_actor
        try:
            actor = resolve_source_actor(conn,name=actor_name)
        except LookupError:
            actor = None
        if not actor or not actor["history_complete"] or not actor["is_subscribed"]:
            return {"success": True, "transfer_queued": 0, "transfer_skipped": 0, "guardrail_skipped": {}}
        codes = _history_transfer_eligible(conn, actor_name)
    try:
        max_push = max(0, int(get_setting("subscription_max_push_per_run", "0") or 0))
    except (TypeError, ValueError):
        max_push = 0
    queued = 0
    duplicates = 0
    capped = 0
    for code in codes:
        if max_push > 0 and queued >= max_push:
            capped += 1
            continue
        job = enqueue_background_job(
            "push_video", {"code": code, "history_actor": actor_name},
            dedupe_key=f"push_video:{code}",
        )
        if job["duplicate"]:
            duplicates += 1
        else:
            queued += 1
    guardrail_skipped = {"max_push_per_run": capped} if capped else {}
    cap_note = f"，防爆仓跳过 {capped} 部（达单轮上限 {max_push}）" if capped else ""
    log_event("INFO", f"演员 [{actor_name}] 全历史转存：排队 {queued} 部，已在队列 {duplicates} 部{cap_note}；其余无磁力、合集、已入库或有本地任务的影片未重复提交", "subscription")
    return {
        "success": True,
        "transfer_queued": queued,
        "transfer_skipped": duplicates,
        "guardrail_skipped": guardrail_skipped,
    }


def _handle_publish_supplement(payload: dict[str, Any]) -> Any:
    from app.supplement_publication import execute
    return execute(str(payload.get('code') or ''), str(payload.get('publication_id') or ''))


def _handle_push_source_supplements(payload: dict[str, Any]) -> Any:
    from app.supplemental_resources import submit
    return submit(
        str(payload.get('code') or ''),
        retry_rejected=bool(payload.get('retry_rejected')),
        confirm_source_change=payload.get('confirm_source_change') is True,
        source_revision=payload.get('source_revision'),
    )


def _handle_check_source_page(payload: dict[str, Any]) -> Any:
    from app.source_review import check_source_page
    return check_source_page(str(payload.get('code') or ''))


def _handle_recheck_source_resources(_payload: dict[str, Any]) -> Any:
    from app.source_review import queue_due_checks
    return queue_due_checks()


def _handle_push_source_resources(payload: dict[str, Any]) -> Any:
    from app.source_resources import submit_resources
    return submit_resources(str(payload.get('code') or ''), retry_failed=True)


def _handle_refresh_source_resources(payload: dict[str, Any]) -> Any:
    from app.source_resources import refresh_sources
    result = refresh_sources(str(payload.get('code') or ''))
    return {**result['source_refresh'], 'known_resource_count': result['resource_count']}


def _handle_retired_xchina(_payload: dict[str, Any]) -> dict[str, Any]:
    return {"success": True, "skipped": True, "message": "xChina 外站功能已停用，历史任务已跳过"}


def _handle_verify_mdc_result(payload: dict[str, Any]) -> Any:
    from app.mdc_verification import read_completed_mdc_nfo, read_local_nfo_text, verify_callback_evidence, verify_codes
    from app.notifier import Notifier
    import os

    code = str(payload.get("code") or "").strip()
    aliases = tuple(str(alias).strip() for alias in (payload.get("aliases") or []) if str(alias).strip())
    with get_db() as conn:
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
    if not video:
        raise ValueError(f"影片 [{code}] 已不存在")
    if video["mdc_status"] not in {"verification_pending", "ready_for_mdc"}:
        return {"success": True, "skipped": True}

    evidence = payload.get("evidence")
    verification = (
        verify_callback_evidence(code, evidence, aliases=aliases)
        if evidence else verify_codes(code, (), "MDC-NG 回调", aliases=aliases)
    )
    task_db = os.environ.get("CNMUSE_MDC_TASK_DB", "")
    output_root = os.environ.get("CNMUSE_MDC_NFO_ROOT", "")
    target_prefix = os.environ.get("CNMUSE_MDC_TARGET_PREFIX", "")
    if all((task_db, output_root, target_prefix)) and verification.status != "conflict":
        # When the true MDC output is available, matching callback fields
        # alone cannot override a missing or conflicting final NFO.
        nfo_text, nfo_path = read_completed_mdc_nfo(
            task_db, output_root, target_prefix, code,
            str(payload.get("callback_at") or ""), aliases=aliases,
        )
        verification = (
            verify_callback_evidence(code, nfo_text, aliases=aliases)
            if nfo_text else verify_codes(code, (), "MDC-NG 输出 NFO", aliases=aliases)
        )
        if nfo_text:
            verification = verification.__class__(
                verification.status, verification.found_codes,
                f"MDC-NG 输出 NFO: {nfo_path}", verification.message,
            )

    if verification.status == "unavailable":
        # Optional local read-only fallback when the callback carries an
        # explicit MDC output path. The helper enforces root containment.
        try:
            nfo_text, nfo_path = read_local_nfo_text(
                get_setting("mdcng_nfo_root", ""), str(payload.get("nfo_path") or "")
            )
        except Exception:
            nfo_text, nfo_path = None, None
        if nfo_text:
            verification = verify_callback_evidence(code, nfo_text, aliases=aliases)
            if verification.status == "verified":
                verification = verification.__class__(verification.status, verification.found_codes, f"本地 NFO: {nfo_path}", verification.message)

    if verification.status == "unavailable":
        return {"success": False, "retryable": True, "retry_after_seconds": 30,
                "error": "MDC-NG 已报告成功，但暂未读到可核验的真实输出 NFO；需人工复核"}
    if verification.status == "conflict":
        with get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='metadata_conflict', updated_at=? WHERE code=? AND mdc_status='verification_pending'", (now_iso(), code))
            conn.commit()
        message = f"[{code}] MDC-NG 回调成功，但 NFO 归属冲突：{verification.message}"
        log_event("ERROR", message, "mdcng")
        Notifier.send_notification(
            title=f"MDC-NG 元数据冲突: [{code}]", content=message,
            cover_url=video["cover_url"], event_type="mdc_metadata_conflict",
            extra={"code": code, "title": video["title"], "actor": video["actor_name"]},
        )
        return {"success": True, "review_required": True}

    with get_db() as conn:
        conn.execute("UPDATE videos SET mdc_status='success', updated_at=? WHERE code=? AND mdc_status='verification_pending'", (now_iso(), code))
        conn.commit()
    log_event("INFO", f"收到并核验 MDC-NG 元数据: [{code}] ({verification.source})", "mdcng")
    Notifier.send_notification(
        title=f"MDC-NG 刮削完成: [{code}]",
        content=f"• 片名: {video['title']}\n• 状态: 已收到并核验 MDC-NG NFO 元数据",
        cover_url=video["cover_url"], event_type="mdc_success",
        extra={"code": code, "title": video["title"], "actor": video["actor_name"]},
    )
    emby_job = enqueue_background_job("emby_refresh", dedupe_key="emby_refresh")
    return {"success": True, "verified": True, "emby_refresh_job": emby_job["id"]}


def _handle_push_video(payload: dict[str, Any]) -> Any:
    # Reuse the single-video transfer service so batch submissions keep the
    # exact same SQLite reservation and remote idempotence guarantees without
    # importing app.api.
    import json
    from fastapi.responses import JSONResponse
    from app.transfer_service import push_video_download

    code = str(payload.get("code") or "").strip()
    if not code:
        raise ValueError("批量转存任务缺少影片番号")
    history_actor = str(payload.get("history_actor") or "").strip()
    if history_actor:
        with get_db() as conn:
            if not _history_transfer_eligible(conn, history_actor, code):
                return {"success": True, "skipped": True}
    if payload.get('expected_magnet'):
        with get_db() as conn:
            row = conn.execute("SELECT magnet FROM videos WHERE code=?", (code,)).fetchone()
        if not row or magnet_identity(row['magnet']) != magnet_identity(payload['expected_magnet']):
            raise ResourceChanged("影片资源已变化，未提交旧转存任务")
    result = push_video_download(code)
    if isinstance(result, JSONResponse):
        decoded = json.loads(bytes(result.body).decode("utf-8"))
        if decoded.get("transfer_outcome") == "local_protected":
            return {"success": True, "skipped": True}
        return decoded
    return result


def _handle_refresh_all_actors(_payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    scraper = MadouScraper()
    actors = _require_success(scraper.fetch_all_actors(), "艺人列表更新失败")
    studios = _require_success(scraper.fetch_all_studios(), "厂牌目录更新失败")
    result = dict(actors)
    result.update({
        "studio_total": int(studios.get("total") or 0),
        "studio_new": int(studios.get("new") or 0),
        "studio_updated": int(studios.get("updated") or 0),
    })
    return result


def _handle_backfill_actor(payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("历史补录任务缺少艺人名称")
    result = _require_success(
        MadouScraper().fetch_actor_videos(name, auto_push=False, backfill_history=True, suppress_item_notify=True),
        "历史补录未完成",
    )
    if payload.get("transfer_history") is True:
        result.update(queue_actor_history_transfers(name))
    from app.notifier import Notifier
    Notifier.send_sync_summary(
        f"艺人 [{name}] 历史补录",
        {
            "actors": [name],
            "new_found": int(result.get("discovered_new") or 0),
            "submitted": int(result.get("transfer_queued") or result.get("pushed_count") or 0),
            "skipped": int(result.get("unchanged_count") or 0),
            "review_required": int(result.get("skipped") or 0),
            "failed": int(result.get("failed_page_count") or 0) + int(result.get("failed_detail_count") or 0),
            "guardrail_skipped": result.get("guardrail_skipped") or {},
        },
        defer=True,
    )
    return result


def _handle_reconcile_subscriptions(payload: dict[str, Any]) -> Any:
    # Persist each actor separately. One failed actor must not lose the
    # remaining actors, and a later schedule can safely re-enqueue it.
    with get_db() as conn:
        names = [row["name"] for row in conn.execute(
            "SELECT name FROM actors WHERE is_subscribed = 1 ORDER BY name"
        ).fetchall()]
    queued = duplicates = 0
    child_ids = []
    for name in names:
        job = enqueue_background_job(
            "reconcile_actor", {"name": name}, dedupe_key=f"reconcile_actor:{name}"
        )
        child_ids.append(job["id"])
        if job["duplicate"]:
            duplicates += 1
        else:
            queued += 1
    if payload.get("_parent_job_id"):
        link_background_job_children(int(payload["_parent_job_id"]), child_ids)
    log_event("INFO", f"订阅全量对账已排队 {queued} 位艺人，已有任务 {duplicates} 位", "subscription")
    return {"success": True, "queued_actors": queued, "duplicate_actors": duplicates}


def _handle_reconcile_actor(payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    name = str(payload.get("name") or "").strip()
    with get_db() as conn:
        from app.actor_identity import resolve_source_actor
        try:
            actor = resolve_source_actor(conn, name=name)
        except LookupError:
            actor = None
    if not actor or not actor["is_subscribed"]:
        return {"success": True, "skipped": True}
    result = _require_success(
        MadouScraper().fetch_actor_videos(name, auto_push=False, reconcile_history=True, suppress_item_notify=True),
        "订阅全量对账未完成",
    )
    result.update(queue_actor_history_transfers(name))
    from app.notifier import Notifier
    Notifier.send_sync_summary(
        f"艺人 [{name}] 全量查漏",
        {
            "actors": [name],
            "new_found": int(result.get("discovered_new") or 0),
            "submitted": int(result.get("transfer_queued") or result.get("pushed_count") or 0),
            "skipped": int(result.get("unchanged_count") or 0),
            "review_required": int(result.get("skipped") or 0),
            "failed": int(result.get("failed_page_count") or 0) + int(result.get("failed_detail_count") or 0),
            "guardrail_skipped": result.get("guardrail_skipped") or {},
        },
        defer=True,
    )
    return result


def _handle_scan_actor(payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("扫描任务缺少艺人名称")
    pages = max(1, min(int(payload.get("max_pages", 5)), 50))
    # This task type deliberately ignores manual/global transfer flags.
    return _require_success(
        MadouScraper().fetch_actor_videos(name, max_pages=pages, auto_push=False),
        "艺人作品扫描失败",
    )


def _handle_sync_actor(payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("同步任务缺少艺人名称")
    pages = max(1, min(int(payload.get("max_pages", get_setting("max_pages_per_actor", "5"))), 50))
    # Only an explicit UI "抓取并转存" action may bypass the global
    # automatic-transfer switch. Scheduled and subscribe-triggered jobs
    # resolve the current setting again at execution time.
    manual_push = payload.get("manual") is True
    automatic = payload.get("automatic") is True or not manual_push
    result = _require_success(
        MadouScraper().fetch_actor_videos(
            name,
            max_pages=pages,
            auto_push=True if manual_push else None,
            suppress_item_notify=automatic,
        ),
        "艺人作品同步失败",
    )
    if automatic:
        from app.notifier import Notifier
        Notifier.send_sync_summary(
            f"艺人 [{name}] 同步",
            {
                "actors": [name],
                "new_found": int(result.get("discovered_new") or 0),
                "submitted": int(result.get("pushed_count") or 0),
                "skipped": int(result.get("unchanged_count") or 0),
                "review_required": int(result.get("skipped") or 0),
                "failed": int(result.get("failed_page_count") or 0) + int(result.get("failed_detail_count") or 0),
                "guardrail_skipped": result.get("guardrail_skipped") or {},
            },
            defer=True,
        )
    return result


def _handle_sync_subscriptions(payload: dict[str, Any]) -> Any:
    from app.scraper import MadouScraper
    pages = max(1, min(int(payload.get("max_pages", get_setting("max_pages_per_actor", "5"))), 50))
    return _require_success(MadouScraper().sync_all_subscribed_actors(max_pages=pages), "关注同步失败")


def _handle_archive_detected_collection(payload: dict[str, Any]) -> Any:
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import release_publish_slot
    from app.notifier import Notifier
    from app.source_resources import assert_collection_review_job

    code = str(payload.get("code") or "").strip()
    with get_db() as conn:
        conn.execute("BEGIN")
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        task = conn.execute(
            """SELECT id, dest_folder, staging_folder
               FROM download_tasks
               WHERE video_code = ? AND status = 'success'
               ORDER BY id DESC LIMIT 1""",
            (code,),
        ).fetchone()
        try:
            binding = assert_collection_review_job(conn, code, payload, archive=True)
        except ValueError as exc:
            raise ResourceChanged(str(exc)) from exc
    if not video:
        raise ValueError(f"影片 [{code}] 已不存在")
    if video["mdc_status"] == "collection_archived":
        return {"success": True, "collection_archived": True, "message": "合集已经归档"}
    if video["mdc_status"] != "collection_review":
        raise ValueError(f"影片 [{code}] 当前不需要合集确认")
    if not task:
        raise ValueError(f"影片 [{code}] 没有可归档的成功转存记录")

    cd2 = CD2Client()
    source_folder = binding['expected_review_source_folder']
    target_folder = binding['expected_review_archive_folder']
    if not source_folder or not target_folder:
        raise ResourceChanged('审核目录缺失，请重新打开审核窗口')

    release_publish_slot(code)
    result = cd2.archive_existing_collection(source_folder, target_folder)
    _require_success(result, "多视频合集归档未完成")
    candidate_count = max(2, int(result.get("candidate_count") or video["collection_count"] or 2))
    now = now_iso()
    with get_db() as conn:
        conn.execute(
            """UPDATE videos
               SET media_type = 'collection', collection_count = ?,
                   download_status = 'success', mdc_status = 'collection_archived', updated_at = ?
               WHERE id = ? AND mdc_status = 'collection_review'""",
            (candidate_count, now, video["id"]),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        conn.execute(
            """UPDATE download_tasks
               SET dest_folder = ?, staging_folder = NULL,
                   downloader = 'cd2_collection_existing', updated_at = ?
               WHERE id = ?""",
            (target_folder, now, task["id"]),
        )
        mark_collection_candidates(
            conn, code,
            [row["candidate_path"] for row in conn.execute(
                "SELECT candidate_path FROM collection_candidates WHERE video_code = ? AND state = 'pending_review'",
                (code,),
            ).fetchall()],
            "archived",
            note="已随整个目录归档为合集",
        )
        from app.source_resources import finish_review
        finish_review(conn, code, archived=True, target_folder=target_folder)
        conn.commit()
    if changed:
        updated_video = dict(video)
        updated_video.update({"media_type": "collection", "collection_count": candidate_count})
        notice = dict(result)
        notice.update({
            "success": True,
            "collection_archived": True,
            "transfer_outcome": "remote_existing_final",
            "dest_folder": target_folder,
        })
        Notifier.send_download_accepted(updated_video, notice)
        log_event(
            "INFO",
            f"[合集归档] [{code}] 已将现有目录移动到独立合集路径，确认 {candidate_count} 个不同主视频",
            "cd2",
        )
    result.update({
        "success": True,
        "collection_archived": True,
        "candidate_count": candidate_count,
        "dest_folder": target_folder,
    })
    return result


def _handle_resolve_collection_main_video(payload: dict[str, Any]) -> Any:
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import mark_publish_started, release_publish_slot, try_acquire_publish_slot
    from app.source_resources import assert_collection_review_job

    code = str(payload.get("code") or "").strip()
    candidate_path = str(payload.get("candidate_path") or "").strip()
    if not code or not candidate_path:
        raise ValueError("主视频确认任务缺少影片或候选路径")
    with get_db() as conn:
        conn.execute("BEGIN")
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        task = conn.execute(
            """SELECT id, dest_folder, staging_folder
               FROM download_tasks
               WHERE video_code = ? AND status = 'success'
               ORDER BY id DESC LIMIT 1""",
            (code,),
        ).fetchone()
        try:
            binding = assert_collection_review_job(conn, code, payload, archive=False)
        except ValueError as exc:
            raise ResourceChanged(str(exc)) from exc
    if not video:
        raise ValueError(f"影片 [{code}] 已不存在")
    if video["mdc_status"] != "collection_review":
        raise ValueError(f"影片 [{code}] 当前不需要主视频确认")
    if not task or not task["staging_folder"] or not task["dest_folder"]:
        raise ValueError(f"影片 [{code}] 缺少独立暂存区或最终目录")

    task = {**dict(task), 'staging_folder': binding['expected_review_source_folder'],
            'dest_folder': binding['expected_review_target_folder']}
    slot = try_acquire_publish_slot(code)
    if not slot.get("acquired"):
        raise PublishSlotBusy(slot)
    cd2 = CD2Client()
    try:
        result = cd2.publish_staged_video(
            task["staging_folder"],
            task["dest_folder"],
            code,
            video["title"],
            selected_path=candidate_path,
        )
    except Exception:
        mark_publish_started(code)
        raise
    if result.get("success"):
        mark_publish_started(code)
    elif result.get("status") in {"waiting", "ambiguous"}:
        release_publish_slot(code)
    else:
        mark_publish_started(code)
    _require_publish_success(result)

    now = now_iso()
    with get_db() as conn:
        conn.execute(
            """UPDATE videos
               SET media_type = 'movie', collection_count = 0,
                   mdc_status = 'ready_for_mdc', updated_at = ?
               WHERE id = ? AND mdc_status = 'collection_review'""",
            (now, video["id"]),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        mark_collection_candidates(
            conn, code, [candidate_path], "published_main",
            note="人工确认主视频，已发布到 MDC-NG 目标目录",
        )
        from app.source_resources import finish_review
        finish_review(conn, code)
        conn.commit()
    if not changed:
        raise RuntimeError("影片审核状态已变化，未覆盖新状态")
    log_event(
        "INFO",
        f"[主视频确认] [{code}] 已发布人工选择的主视频；其余候选保留在暂存区",
        "mdcng",
    )
    return {
        "success": True,
        "main_video_selected": True,
        "main_video": result.get("main_video"),
    }


def _handle_resolve_collection_parts(payload: dict[str, Any]) -> Any:
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import mark_publish_started, release_publish_slot, try_acquire_publish_slot
    from app.source_resources import assert_collection_review_job

    code = str(payload.get("code") or "").strip()
    candidate_paths = [str(path or "").strip() for path in (payload.get("candidate_paths") or [])]
    candidate_paths = list(dict.fromkeys(path for path in candidate_paths if path))
    if not code or len(candidate_paths) < 2:
        raise ValueError("分集确认任务缺少影片或候选顺序")
    with get_db() as conn:
        conn.execute("BEGIN")
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        task = conn.execute(
            """SELECT id, dest_folder, staging_folder
               FROM download_tasks
               WHERE video_code = ? AND status = 'success'
               ORDER BY id DESC LIMIT 1""",
            (code,),
        ).fetchone()
        try:
            binding = assert_collection_review_job(conn, code, payload, archive=False)
        except ValueError as exc:
            raise ResourceChanged(str(exc)) from exc
    if not video:
        raise ValueError(f"影片 [{code}] 已不存在")
    if video["mdc_status"] != "collection_review":
        raise ValueError(f"影片 [{code}] 当前不需要分集确认")
    if not task or not task["staging_folder"] or not task["dest_folder"]:
        raise ValueError(f"影片 [{code}] 缺少独立暂存区或最终目录")

    task = {**dict(task), 'staging_folder': binding['expected_review_source_folder'],
            'dest_folder': binding['expected_review_target_folder']}
    slot = try_acquire_publish_slot(code)
    if not slot.get("acquired"):
        raise PublishSlotBusy(slot)
    cd2 = CD2Client()
    try:
        result = cd2.publish_staged_parts(
            task["staging_folder"],
            task["dest_folder"],
            code,
            video["title"],
            candidate_paths,
            part_suffix_template=get_setting("mdcng_part_suffix_template", "-cd{part}"),
            strict_selection=True,
        )
    except Exception:
        mark_publish_started(code)
        raise
    if result.get("success"):
        mark_publish_started(code)
    elif result.get("status") in {"waiting", "ambiguous"}:
        release_publish_slot(code)
    else:
        mark_publish_started(code)
    _require_publish_success(result)

    part_count = int(result.get("part_count") or len(candidate_paths))
    now = now_iso()
    with get_db() as conn:
        conn.execute(
            """UPDATE videos
               SET media_type = 'movie', collection_count = 0,
                   mdc_status = 'ready_for_mdc', updated_at = ?
               WHERE id = ? AND mdc_status = 'collection_review'""",
            (now, video["id"]),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        mark_collection_candidates(
            conn, code, candidate_paths, "published_part",
            part_numbers={path: index for index, path in enumerate(candidate_paths, 1)},
            note="人工确认分集，已发布到 MDC-NG 目标目录",
        )
        from app.source_resources import finish_review
        finish_review(conn, code)
        conn.commit()
    if not changed:
        raise RuntimeError("影片审核状态已变化，未覆盖新状态")
    log_event(
        "INFO",
        f"[分集确认] [{code}] 已按 CD1–CD{part_count} 发布 {part_count} 个视频；其他候选保留在暂存区",
        "mdcng",
    )
    return {
        "success": True,
        "multipart_published": True,
        "part_count": part_count,
        "parts": result.get("parts") or [],
    }


def _handle_publish_assigned_collection(payload: dict[str, Any], *, is_parts: bool) -> Any:
    # A shared torrent is already in CD2. This path publishes only the
    # explicitly grouped file(s) from the source staging folder to the
    # target CNMuse record; it must never call AddOfflineFiles again.
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import mark_publish_started, release_publish_slot, try_acquire_publish_slot
    from app.collection_resources import (
        assert_retained_target,
        candidate_source,
        shared_candidate_evidence,
        shared_confirmation_snapshot,
    )

    source_code = str(payload.get("source_code") or "").strip()
    target_code = str(payload.get("target_code") or "").strip()
    candidate_ids = sorted({int(item) for item in (payload.get("candidate_ids") or []) if int(item) > 0})
    candidate_paths = [str(item or "").strip() for item in (payload.get("candidate_paths") or []) if str(item or "").strip()]
    candidate_paths = list(dict.fromkeys(candidate_paths))
    if not source_code or not target_code or not candidate_ids or len(candidate_ids) != len(candidate_paths):
        raise ValueError("共享资源发布任务参数无效")
    if not is_parts and len(candidate_paths) != 1:
        raise ValueError("共享资源单片发布必须只有一个候选")
    if is_parts and len(candidate_paths) < 2:
        raise ValueError("共享资源分集发布至少需要两个候选")

    with get_db() as conn:
        conn.execute('BEGIN')
        source = candidate_source(conn, source_code, payload.get('resource_id') or 0)
        source_video, source_task = source.video, source.task
        target_video = conn.execute("SELECT * FROM videos WHERE code = ?", (target_code,)).fetchone()
        assert_retained_target(conn, source, target_code)
        if payload.get('source_task_id') and (not source_task or source_task['id'] != payload['source_task_id']):
            raise ResourceChanged('候选对应资源已变化，请重新打开共享审核')
        if target_video and 'target_magnet' in payload and magnet_identity(target_video['magnet'] or '') != magnet_identity(payload['target_magnet'] or ''):
            raise ResourceChanged('目标影片磁链已变化，请重新核查分组')
        if 'shared_binding' in payload:
            approved = shared_confirmation_snapshot(conn, source_code, payload.get('resource_id') or 0, target_code)
            if (approved['blocked_reason'] or approved['binding'] != payload['shared_binding']
                    or any(approved['candidate_reasons'].get(item_id) for item_id in candidate_ids)):
                raise ResourceChanged('共享审核对应的来源或目标资源已变化，未移动候选文件')
        placeholders = ",".join("?" for _ in candidate_ids)
        candidates = conn.execute(
            f"""SELECT id, candidate_path, size, state, assigned_code
                FROM {source.table}
                WHERE {source.scope} AND id IN ({placeholders})""",
            [source.key, *candidate_ids],
        ).fetchall()
        if 'approved_shared_candidates' in payload:
            approved_by_id = {item['id']: item for item in payload['approved_shared_candidates']}
            if (len(approved_by_id) != len(candidate_ids)
                    or any(shared_candidate_evidence(row) != approved_by_id.get(row['id']) for row in candidates)):
                raise ResourceChanged('共享审核候选内容或归属已变化，未移动候选文件')
    if not source_video or not target_video:
        raise ValueError("共享资源来源或目标影片已不存在")
    if not source_task or not source_task["staging_folder"]:
        raise ValueError("共享资源来源暂存目录不可用，未移动候选文件")
    if len(candidates) != len(candidate_ids) or any(
        row["state"] != "assigned_pending" or row["assigned_code"] != target_code
        for row in candidates
    ):
        raise ValueError("共享资源候选分组已变化，请重新审核后发布")
    if {row['candidate_path'] for row in candidates} != set(candidate_paths):
        raise ResourceChanged('候选路径与已保存分组不一致，未移动文件')
    if target_video["in_emby"]:
        raise ValueError("目标影片已经入库 Emby，未覆盖已有媒体")

    cd2 = CD2Client()
    with get_db() as conn:
        target_task = conn.execute(
            """SELECT dest_folder FROM download_tasks
               WHERE video_code = ? AND status = 'success'
               ORDER BY id DESC LIMIT 1""", (target_code,),
        ).fetchone()
    target_folder = str((target_task["dest_folder"] if target_task else "") or "").strip()
    if payload.get('shared_binding'):
        target_folder = str(payload['shared_binding'].get('expected_target_dest_folder') or target_folder).strip()
    if not target_folder:
        target_folder = cd2.format_dest_folder(
            get_setting("cd2_dest_folder", "/115/麻豆影视/{actor}/[{code}] {title}"),
            actor=target_video["actor_name"] or "未分类",
            code=target_code,
            title=target_video["title"],
        )

    slot = try_acquire_publish_slot(target_code)
    if not slot.get("acquired"):
        raise PublishSlotBusy(slot)
    try:
        if not is_parts:
            result = cd2.publish_staged_video(
                source_task["staging_folder"], target_folder, target_code,
                target_video["title"], selected_path=candidate_paths[0],
            )
        else:
            result = cd2.publish_staged_parts(
                source_task["staging_folder"], target_folder, target_code,
                target_video["title"], candidate_paths,
                part_suffix_template=get_setting("mdcng_part_suffix_template", "-cd{part}"),
            )
    except Exception:
        mark_publish_started(target_code)
        raise
    if result.get("success"):
        mark_publish_started(target_code)
    elif result.get("status") in {"waiting", "ambiguous"}:
        release_publish_slot(target_code)
    else:
        mark_publish_started(target_code)
    _require_publish_success(result)

    now = now_iso()
    source_magnet = str((target_video['magnet'] if payload.get('shared_binding') else source_task["magnet"] or source_video["magnet"]) or "").strip()
    with get_db() as conn:
        conn.execute(
            """UPDATE videos
               SET download_status = 'success', mdc_status = 'ready_for_mdc',
                   media_type = 'movie', collection_count = 0, updated_at = ?
               WHERE code = ?""",
            (now, target_code),
        )
        # This is an audit record for a file-level handoff, not a new CD2
        # submission. staging_folder is intentionally NULL after publish.
        if not (payload.get('shared_binding') and source_code == target_code and not source.resource_id):
            conn.execute(
                """INSERT INTO download_tasks
                   (video_id, video_code, video_title, actor_name, magnet,
                    dest_folder, staging_folder, downloader, status, external_task_id,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, 'shared_resource_publish', 'success', NULL, ?, ?)
                """,
                (target_video["id"], target_code, target_video["title"], target_video["actor_name"],
                 source_magnet, target_folder, now, now),
            )
        # A direct approval for the originating film keeps its accepted
        # staging task as the current generation so leftovers stay reachable.
        if payload.get('shared_binding'):
            from app.source_resources import finish_review
            finish_review(conn, target_code)
        state = "published_part" if is_parts else "published_main"
        part_numbers = {path: index for index, path in enumerate(candidate_paths, 1)} if state == "published_part" else {}
        for row in candidates:
            conn.execute(
                f"""UPDATE {source.table}
                   SET state = ?, part_number = ?, note = ?, updated_at = ?
                   WHERE id = ?""",
                (state, part_numbers.get(row["candidate_path"]),
                 f"已从共享资源 [{source_code}] 发布到 [{target_code}]；未重新提交磁链",
                 now, row["id"]),
            )
        conn.commit()
    log_event(
        "INFO",
        f"[共享资源发布] [{source_code}] -> [{target_code}] 已发布 {len(candidate_paths)} 个候选；未重复提交磁链",
        "mdcng",
    )
    return {
        "success": True,
        "shared_resource_publish": True,
        "source_code": source_code,
        "target_code": target_code,
        "candidate_count": len(candidate_paths),
        "part_count": len(candidate_paths) if is_parts else 1,
        "dest_folder": target_folder,
        "transfer_outcome": "shared_resource_reused",
    }


def _handle_publish_assigned_collection_main(payload: dict[str, Any]) -> Any:
    return _handle_publish_assigned_collection(payload, is_parts=False)


def _handle_publish_assigned_collection_parts(payload: dict[str, Any]) -> Any:
    return _handle_publish_assigned_collection(payload, is_parts=True)


def _handle_repair_mdc_code_only(payload: dict[str, Any]) -> Any:
    # Operator-only, one existing failed film. No torrent submission, cleanup,
    # NFO rewrite or global filename setting. The queued manual job reserves
    # priority over the auto bridge while the same persistent publish gate
    # still serializes the actual watcher mutation.
    from app.cd2_client import CD2Client
    from app.mdc_publish_gate import (
        mark_publish_started, release_publish_slot, try_acquire_publish_slot,
    )

    code = str(payload.get("code") or "").strip().lower()
    expected_name = str(payload.get("expected_name") or "")
    expected_size = payload.get("expected_size")
    if (not mdc_safe_stem(code) or not expected_name
            or len(expected_name) > 255 or "/" in expected_name
            or "\\" in expected_name or "\x00" in expected_name
            or type(expected_size) is not int or expected_size < 100 * 1024 * 1024):
        raise ValueError("单片试修参数无效")
    with get_db() as conn:
        video = conn.execute("SELECT * FROM videos WHERE lower(code)=?", (code,)).fetchone()
        task = conn.execute(
            """SELECT dest_folder FROM download_tasks
               WHERE lower(video_code)=? AND status='success'
               ORDER BY id DESC LIMIT 1""", (code,),
        ).fetchone()
    if (not video or video["mdc_status"] != "failed"
            or video["download_status"] != "success" or video["in_emby"]
            or video["media_type"] not in (None, "movie")
            or not task or not task["dest_folder"]):
        raise ValueError("影片状态或转存记录已变化，未执行单片试修")
    cd2 = CD2Client()
    inspected = cd2.inspect_main_video_candidates(task["dest_folder"])
    _require_publish_success(inspected)
    candidates = inspected.get("candidates") or []
    if (len(candidates) != 1 or inspected.get("duplicate_candidates")
            or candidates[0]["path"] != expected_name
            or candidates[0]["size"] != expected_size):
        raise PublishResultError("ambiguous")
    slot = try_acquire_publish_slot(code, repair_failed_video=True)
    if not slot.get("acquired"):
        if slot.get("reason") == "state_changed":
            raise ValueError("影片状态已变化，未执行单片试修")
        raise PublishSlotBusy(slot)
    try:
        result = cd2.prepare_main_video_for_mdc(
            task["dest_folder"], code, video["title"],
            selected_path=expected_name, code_only_filename=True,
            require_single_candidate=True, expected_size=expected_size,
        )
    except Exception:
        # A CD2 RPC may have changed the watched file before raising.
        mark_publish_started(code)
        raise
    if result.get("success"):
        mark_publish_started(code)
    elif result.get("status") in {"waiting", "ambiguous"}:
        # The pre-publication check found no safe mutation. Roll back our
        # status reservation only while *our* slot and ready state remain.
        # A real callback may already have changed either one.
        with get_db() as conn:
            conn.execute(
                """UPDATE videos SET mdc_status='failed', updated_at=?
                   WHERE id=? AND mdc_status='ready_for_mdc'
                     AND EXISTS (SELECT 1 FROM mdc_publish_gate
                                 WHERE id=1 AND lower(owner_code)=?)""",
                (now_iso(), video["id"], code),
            )
        release_publish_slot(code)
    else:
        mark_publish_started(code)
    _require_publish_success(result)
    # Webhook may have already updated this row; do not overwrite an MDC
    # failure or metadata conflict with a late "ready" transition.
    with get_db() as conn:
        current = conn.execute("SELECT mdc_status FROM videos WHERE id=?", (video["id"],)).fetchone()
    if current["mdc_status"] == "ready_for_mdc":
        log_event("INFO", f"[单片试修] [{code}] 已规范主视频，等待 MDC-NG 独立刮削和回调", "mdcng")
    else:
        log_event("INFO", f"[单片试修] [{code}] 发布完成；MDC-NG 已更新状态，未覆盖回调结果", "mdcng")
    return {"success": True, "main_video_selected": True}


def _handle_organize_or_fallback(payload: dict[str, Any], *, is_fallback: bool) -> Any:
    from app.cd2_client import CD2Client
    from app.notifier import Notifier
    code = str(payload.get("code") or "").strip()
    with get_db() as conn:
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        from app.source_resources import batch_for
        batch = batch_for(conn, code)
        if batch and batch['state'] == 'review':
            raise ValueError('该影片有多磁链资源待统一确认，请先打开候选审核')
    if not video:
        raise ValueError(f"影片 [{code}] 已不存在")
    if is_fallback and video["mdc_status"] != "failed":
        return {"success": True, "message": "影片已有更新状态，跳过过期兜底任务"}
    cd2 = CD2Client()
    recorded_task = None
    if not is_fallback:
        with get_db() as conn:
            recorded_task = conn.execute(
                """SELECT id, dest_folder, staging_folder
                   FROM download_tasks
                   WHERE video_code = ? AND status = 'success'
                   ORDER BY id DESC LIMIT 1""",
                (code,),
            ).fetchone()
    target_folder = (
        recorded_task["dest_folder"]
        if recorded_task and recorded_task["dest_folder"]
        else cd2.format_dest_folder(
            actor=video["actor_name"] or "未分类", code=code, title=video["title"]
        )
    )
    staged_publish = bool(recorded_task and recorded_task["staging_folder"])
    if staged_publish:
        from app.mdc_publish_gate import (
            mark_publish_started,
            release_publish_slot,
            try_acquire_publish_slot,
        )
        slot = try_acquire_publish_slot(code)
        if not slot.get("acquired"):
            owner = slot.get("owner_code") or "上一部影片"
            return {
                "success": False,
                "status": "locked",
                "message": f"串行发布锁正在等待 [{owner}] 完成，当前影片尚未发布",
            }
        try:
            result = cd2.publish_staged_video(
                recorded_task["staging_folder"], target_folder, code, video["title"]
            )
        except Exception:
            mark_publish_started(code)
            raise
        if result.get("success"):
            mark_publish_started(code)
        elif result.get("status") in ("waiting", "ambiguous"):
            release_publish_slot(code)
        else:
            mark_publish_started(code)
    else:
        result = cd2.clean_and_organize_folder(
            target_folder=target_folder,
            code=code,
            title=video["title"],
            cover_url=video["cover_url"] or "",
            actor=video["actor_name"] or "",
            publish_time=video["publish_time"] or "",
            category=video["category"] or "",
            detail_url=video["detail_url"] or "",
        )
    if staged_publish and result.get("reason") == "multiple_main_videos":
        from app.database import record_collection_review
        candidate_count = max(2, int(result.get("candidate_count") or 2))
        with get_db() as conn:
            changed = record_collection_review(conn, code, candidate_count)
        if changed:
            Notifier.send_collection_review(dict(video), candidate_count)
        log_event(
            "WARNING",
            f"[主视频预处理] [{code}] 检测到 {candidate_count} 个不同主视频，已暂停发布并等待合集确认",
            "mdcng",
        )
        return {
            "success": True,
            "review_required": True,
            "candidate_count": candidate_count,
            "duplicate_candidates": int(result.get("duplicate_candidates") or 0),
        }
    _require_success(result, "未确认主视频就绪")
    if staged_publish:
        with get_db() as conn:
            conn.execute(
                "UPDATE videos SET mdc_status = 'ready_for_mdc' WHERE id = ?",
                (video["id"],),
            )
            conn.commit()
        log_event(
            "INFO",
            f"[主视频预处理] [{code}] 已从任务 #{recorded_task['id']} 暂存区发布并读回确认，等待 MDC-NG 刮削",
            "mdcng",
        )
    if is_fallback:
        with get_db() as conn:
            conn.execute(
                "UPDATE videos SET mdc_status = 'fallback_cleaned' WHERE id = ? AND mdc_status = 'failed'",
                (video["id"],),
            )
            changed = conn.execute("SELECT changes()").fetchone()[0]
            conn.commit()
        if changed:
            Notifier.send_notification(
                title=f"MDC-NG 失败，CNMuse 已完成洗版兜底: [{code}]",
                content=f"• 片名: {video['title']}\n• 主视频: {result.get('main_video')}",
                cover_url=video["cover_url"],
                event_type="mdc_fallback",
                extra={"code": code, "title": video["title"]},
            )
    elif not staged_publish:
        enqueue_background_job("emby_refresh", dedupe_key="emby_refresh")
    return result


def _handle_organize_video(payload: dict[str, Any]) -> Any:
    return _handle_organize_or_fallback(payload, is_fallback=False)


def _handle_mdc_fallback(payload: dict[str, Any]) -> Any:
    return _handle_organize_or_fallback(payload, is_fallback=True)


def _handle_organize_all(_payload: dict[str, Any]) -> Any:
    from app.cd2_client import CD2Client
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM videos WHERE download_status = 'success' ORDER BY id").fetchall()
    cd2 = CD2Client()
    completed = 0
    failed = 0
    for video in rows:
        try:
            target_folder = cd2.format_dest_folder(
                actor=video["actor_name"] or "未分类", code=video["code"], title=video["title"]
            )
            result = cd2.clean_and_organize_folder(
                target_folder=target_folder,
                code=video["code"],
                title=video["title"],
                cover_url=video["cover_url"] or "",
                actor=video["actor_name"] or "",
                publish_time=video["publish_time"] or "",
                category=video["category"] or "",
                detail_url=video["detail_url"] or "",
            )
            completed += bool(result.get("success"))
            failed += not bool(result.get("success"))
        except Exception as exc:
            failed += 1
            log_event("WARNING", f"批量整理影片 [{video['code']}] 异常: {type(exc).__name__}", "jobs")
    if completed:
        enqueue_background_job("emby_refresh", dedupe_key="emby_refresh")
    return {"success": failed == 0, "completed": completed, "failed": failed}


def _handle_emby_refresh(_payload: dict[str, Any]) -> Any:
    from app.emby_client import EmbyClient
    client = EmbyClient()
    if not client.is_configured():
        return {"success": True, "message": "Emby 未启用，跳过刷新"}
    return _require_success(client.refresh_library(), "Emby 刷新失败")


def _handle_emby_sync(_payload: dict[str, Any]) -> Any:
    from app.emby_client import EmbyClient
    result = _require_success(EmbyClient().sync_all_library_items(), "Emby 完整比对失败")
    from app.mdc_reconciliation import reconcile_mdc_states
    audit = reconcile_mdc_states()
    return {**result, "mdc_reconciled": audit["mdc_reconciled"]}


JOB_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "publish_supplement": _handle_publish_supplement,
    "push_source_supplements": _handle_push_source_supplements,
    "check_source_page": _handle_check_source_page,
    "recheck_source_resources": _handle_recheck_source_resources,
    "push_source_resources": _handle_push_source_resources,
    "refresh_source_resources": _handle_refresh_source_resources,
    "xchina_source_notice": _handle_retired_xchina,
    "xchina_source_probe": _handle_retired_xchina,
    "xchina_profile": _handle_retired_xchina,
    "xchina_scan_page": _handle_retired_xchina,
    "xchina_screenshot": _handle_retired_xchina,
    "cache_xchina_screenshots": _handle_retired_xchina,
    "verify_mdc_result": _handle_verify_mdc_result,
    "push_video": _handle_push_video,
    "refresh_all_actors": _handle_refresh_all_actors,
    "backfill_actor": _handle_backfill_actor,
    "reconcile_subscriptions": _handle_reconcile_subscriptions,
    "reconcile_actor": _handle_reconcile_actor,
    "scan_actor": _handle_scan_actor,
    "sync_actor": _handle_sync_actor,
    "sync_subscriptions": _handle_sync_subscriptions,
    "archive_detected_collection": _handle_archive_detected_collection,
    "resolve_collection_main_video": _handle_resolve_collection_main_video,
    "resolve_collection_parts": _handle_resolve_collection_parts,
    "publish_assigned_collection_main": _handle_publish_assigned_collection_main,
    "publish_assigned_collection_parts": _handle_publish_assigned_collection_parts,
    "repair_mdc_code_only": _handle_repair_mdc_code_only,
    "organize_video": _handle_organize_video,
    "mdc_fallback": _handle_mdc_fallback,
    "organize_all": _handle_organize_all,
    "emby_refresh": _handle_emby_refresh,
    "emby_sync": _handle_emby_sync,
}


def execute_background_job(job_type: str, payload: dict[str, Any]) -> Any:
    handler = JOB_HANDLERS.get(job_type)
    if handler is None:
        raise ValueError(f"未知后台任务类型: {job_type}")
    return handler(payload)


def process_one_background_job() -> dict[str, Any] | None:
    """Keep execution serial even while the scheduler is being reconfigured."""
    if not _PROCESS_LOCK.acquire(blocking=False):
        return None
    try:
        return _process_claimed_background_job()
    finally:
        _PROCESS_LOCK.release()


def _process_claimed_background_job() -> dict[str, Any] | None:
    job = claim_background_job()
    if not job:
        return None
    job_id = int(job["id"])
    job_type = str(job["job_type"])
    log_event("INFO", f"后台任务 #{job_id} 开始: {job_type}", "jobs")
    try:
        payload = dict(job.get("payload") or {})
        from app.resource_replacement import assert_job_resource_current
        with get_db() as conn:
            assert_job_resource_current(conn, job)
            if payload.get('expected_task_id'):
                row = conn.execute("SELECT id FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (payload.get('code'),)).fetchone()
                if not row or row['id'] != payload['expected_task_id']:
                    raise ResourceChanged("候选对应资源已变化，请从当前影片重新发起审核")
        if job_type == "reconcile_subscriptions":
            # Internal identity, never trust a caller-provided parent id.
            payload["_parent_job_id"] = job_id
        result = execute_background_job(job_type, payload)
        if isinstance(result, dict) and result.get("retryable"):
            attempts = int(job.get("attempts") or 0)
            max_attempts = int(job.get("max_attempts") or 1)
            if attempts < max_attempts:
                next_at = defer_background_job(job_id, int(result.get("retry_after_seconds") or 30), consume_attempt=True)
                log_event("INFO", f"后台任务 #{job_id} 暂时不可核验，稍后自动重试（第 {attempts}/{max_attempts} 次）", "jobs")
                return {"id": job_id, "success": False, "deferred": True, "available_at": next_at}
            reason = str(result.get("error") or "任务重试次数已用尽，请人工核查")
            finish_background_job(job_id, False, error=reason)
            log_event("WARNING", f"后台任务 #{job_id} 失败: {job_type} ({reason})", "jobs")
            return {"id": job_id, "success": False, "error": reason}
        _require_success(result, "任务未成功完成，请核查外部服务状态")
        compact = _compact_result(result)
        finish_background_job(job_id, True, result=compact)
        log_event("INFO", f"后台任务 #{job_id} 完成: {job_type}", "jobs")
        return {"id": job_id, "success": True, "result": compact}
    except PublishSlotBusy as exc:
        next_at = defer_background_job(job_id, exc.delay_seconds)
        log_event("INFO", f"后台任务 #{job_id} 等待 MDC 串行发布锁，稍后自动检查", "jobs")
        return {"id": job_id, "success": False, "deferred": True, "available_at": next_at}
    except PublishResultError as exc:
        messages = {
            "ambiguous": "目标或候选文件状态不确定，请在 CD2 核查后重试",
            "waiting": "源文件尚未就绪，请核查离线下载状态后重试",
            "retry": "CD2 连接或文件读取失败，请核查后重试",
            "unknown": "外部发布未成功，请核查 CD2 目标文件后重试",
        }
        reason = messages[exc.status]
        finish_background_job(job_id, False, error=reason)
        log_event("ERROR", f"后台任务 #{job_id} 失败: {job_type} ({reason})", "jobs")
        return {"id": job_id, "success": False, "error": reason}
    except PartialJobError as exc:
        # A partial scrape is safe to retry after review because database writes
        # are upserts, but external CD2 work is never replayed automatically.
        reason = f"{type(exc).__name__}：已导入部分作品，请核查后重试"
        compact = _compact_result(exc.result)
        finish_background_job(job_id, False, result=compact, error=reason)
        log_event("WARNING", f"后台任务 #{job_id} 部分完成: {job_type} ({reason})", "jobs")
        return {"id": job_id, "success": False, "partial": True, "result": compact, "error": reason}
    except ResourceChanged:
        reason = "影片资源已经更换；旧任务不能继续，请从当前影片重新发起操作"
        finish_background_job(job_id, False, error=reason)
        log_event("WARNING", f"后台任务 #{job_id} 已拦截旧资源操作: {job_type}", "jobs")
        return {"id": job_id, "success": False, "error": reason}
    except Exception as exc:
        # Never persist raw request URLs or credentials from third-party exceptions.
        reason = f"{type(exc).__name__}：请核查外部服务与目标文件状态"
        finish_background_job(job_id, False, error=reason)
        log_event("ERROR", f"后台任务 #{job_id} 失败: {job_type} ({reason})", "jobs")
        return {"id": job_id, "success": False, "error": reason}
