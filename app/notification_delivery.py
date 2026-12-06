"""Outbox notification delivery queue, backoff retries, and delivery status lookup.

Dependencies flow strictly downward (to ``database`` and ``notification_channels``).
``notifications``, ``notifier``, and ``scheduler`` register their callbacks at
import time so no mutual import cycles are introduced.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import re
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional

from app.database import DEFAULT_SETTINGS, get_db
from app.notification_channels import (
    DEFAULT_NEW_CHANNEL_EVENTS,
    EVENT_GROUPS,
    SUPPORTED_CHANNELS,
    event_group_for,
    matching_channels_for_event,
    resolve_notification_channels,
    validate_notification_channels_json,
)

RETRY_BACKOFF_SECONDS = (30, 120, 600)
MAX_DELIVERY_ATTEMPTS = len(RETRY_BACKOFF_SECONDS)

_SAFE_EXTRA_KEYS = frozenset({
    "code",
    "title",
    "actor",
    "actor_name",
    "category",
    "publish_time",
    "dest_folder",
    "detail_url",
    "overview",
    "transfer_label",
    "subscription_range",
    "history_mode",
    "sync_mode",
    "summary_stats",
    "candidate_count",
    "media_type",
    "username",
})

_delivery_lock = threading.Lock()
_channel_sender: Optional[Callable[..., Dict[str, Any]]] = None
_notice_recorder: Optional[Callable[..., Optional[int]]] = None
_delivery_wakeup: Optional[Callable[..., None]] = None


def register_channel_sender(fn: Callable[..., Dict[str, Any]]) -> None:
    global _channel_sender
    _channel_sender = fn


def register_notice_recorder(fn: Callable[..., Optional[int]]) -> None:
    global _notice_recorder
    _notice_recorder = fn


def register_delivery_wakeup(fn: Callable[..., None]) -> None:
    global _delivery_wakeup
    _delivery_wakeup = fn


def trigger_delivery_wakeup(delay_seconds: float = 0) -> None:
    if _delivery_wakeup is not None:
        try:
            _delivery_wakeup(delay_seconds=delay_seconds)
        except Exception:
            pass


def _sanitize_text(value: Any, limit: int) -> str:
    text = str(value or "")
    text = re.sub(r"(?i)(authorization|api[_-]?key|token|password|secret)\s*[:=]\s*[^\s,;]+", r"\1=[已隐藏]", text)
    text = re.sub(r"https?://[^\s<>@]+:[^\s<>@]+@[^\s<>]+", "[链接已省略]", text)
    return text[:limit]


def _safe_http_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text.startswith(("https://", "http://")):
        return ""
    host_part = text.split("/", 3)[2] if len(text.split("/", 3)) > 2 else ""
    if "@" in host_part:
        return ""
    if re.search(r"(?i)(token|key|secret|password)=", text):
        return ""
    return text[:1024]


def _sanitize_extra(extra: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    if not isinstance(extra, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    for key, val in extra.items():
        if key not in _SAFE_EXTRA_KEYS or val is None:
            continue
        if key == "detail_url":
            safe_url = _safe_http_url(val)
            if safe_url:
                cleaned[key] = safe_url
        elif isinstance(val, (int, float, bool)):
            cleaned[key] = val
        elif isinstance(val, dict):
            cleaned[key] = {
                str(k)[:40]: (_sanitize_text(v, 200) if isinstance(v, str) else v)
                for k, v in list(val.items())[:20]
                if isinstance(v, (str, int, float, bool))
            }
        else:
            cleaned[key] = _sanitize_text(val, 2000)
    return cleaned


def _read_settings_from_conn(conn) -> dict[str, str]:
    merged = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value FROM system_settings").fetchall():
        merged[row["key"]] = row["value"]
    return merged


def _record_notice_row(conn, title: str, content: str, *, event_type: str = "info", code: str = "", job_id: Optional[int] = None, dedupe_key: Optional[str] = None) -> Optional[int]:
    if _notice_recorder is not None:
        return _notice_recorder(
            conn,
            title,
            content,
            event_type=event_type,
            code=code,
            job_id=job_id,
            dedupe_key=dedupe_key,
        )
    level = (
        "error" if event_type in {"error", "mdc_failed", "mdc_metadata_conflict", "job_failed", "delivery_failed"}
        else "warning" if event_type in {"warning", "mdc_fallback", "collection_review", "resource_update", "source_error", "job_review"}
        else "success" if event_type in {"success", "download_push", "mdc_success", "clean_organize", "collection_archive", "emby_imported"}
        else "info"
    )
    cursor = conn.execute(
        """INSERT INTO app_notifications
           (event_type, level, title, content, video_code, job_id, dedupe_key, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dedupe_key) DO NOTHING""",
        (
            str(event_type)[:80],
            level,
            _sanitize_text(title, 300),
            _sanitize_text(content, 6000),
            str(code or "")[:100],
            job_id if type(job_id) is int and job_id > 0 else None,
            dedupe_key,
            datetime.now().isoformat(),
        ),
    )
    return cursor.lastrowid if cursor.rowcount else None


def enqueue_deliveries(
    conn,
    notification_id: int,
    *,
    event_type: str,
    title: str,
    content: str,
    cover_url: Optional[str] = None,
    extra: Optional[Mapping[str, Any]] = None,
    settings: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> List[int]:
    """Insert pending outbox rows for all matching enabled channels."""
    if not notification_id or event_group_for(event_type) is None:
        return []
    active_settings = settings if settings is not None else _read_settings_from_conn(conn)
    channels = matching_channels_for_event(event_type, active_settings)
    if not channels:
        return []

    ts = (now or datetime.now()).isoformat()
    safe_title = _sanitize_text(title, 300)
    safe_content = _sanitize_text(content, 6000)
    safe_cover = _safe_http_url(cover_url)
    extra_json = json.dumps(_sanitize_extra(extra), ensure_ascii=False, separators=(",", ":"))

    delivery_ids: List[int] = []
    for channel in channels:
        cursor = conn.execute(
            """INSERT INTO notification_deliveries
               (notification_id, channel, event_type, title, content, cover_url, extra_json,
                status, attempt, max_attempts, next_retry_at, last_error, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, '', ?, ?)
               ON CONFLICT(notification_id, channel) DO NOTHING""",
            (
                int(notification_id),
                channel,
                str(event_type)[:80],
                safe_title,
                safe_content,
                safe_cover,
                extra_json,
                MAX_DELIVERY_ATTEMPTS,
                ts,
                ts,
                ts,
            ),
        )
        if cursor.rowcount and cursor.lastrowid:
            delivery_ids.append(int(cursor.lastrowid))
    return delivery_ids


def deliveries_for_notifications(conn, notification_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
    """Fetch bounded delivery status summaries for a page of in-app notifications."""
    if not notification_ids:
        return {}
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_deliveries'"
    ).fetchone():
        return {}
    slots = ",".join("?" for _ in notification_ids)
    rows = conn.execute(
        f"""SELECT id, notification_id, channel, status, attempt, max_attempts, last_error, sent_at, next_retry_at
            FROM notification_deliveries
            WHERE notification_id IN ({slots})
            ORDER BY id ASC""",
        notification_ids,
    ).fetchall()
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        nid = int(item.pop("notification_id"))
        item["last_error"] = _sanitize_text(item.get("last_error") or "", 200)
        grouped.setdefault(nid, []).append(item)
    return grouped


def process_due_deliveries(
    *,
    limit: int = 20,
    delivery_ids: Optional[List[int]] = None,
    now: Optional[datetime] = None,
    sender: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deliver due outbox rows with single-flight locking and 30s/120s/600s backoff."""
    active_sender = sender or _channel_sender
    if active_sender is None:
        return {"processed": 0, "sent": 0, "failed": 0, "results": []}

    if not _delivery_lock.acquire(blocking=False):
        return {"processed": 0, "sent": 0, "failed": 0, "results": [], "busy": True}
    try:
        current = now or datetime.now()
        now_iso = current.isoformat()
        with get_db() as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_deliveries'"
            ).fetchone():
                return {"processed": 0, "sent": 0, "failed": 0, "results": []}
            if delivery_ids:
                slots = ",".join("?" for _ in delivery_ids)
                rows = conn.execute(
                    f"""SELECT * FROM notification_deliveries
                        WHERE status='pending' AND id IN ({slots})
                        ORDER BY id ASC LIMIT ?""",
                    [*delivery_ids, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM notification_deliveries
                       WHERE status='pending' AND next_retry_at <= ?
                       ORDER BY next_retry_at ASC, id ASC LIMIT ?""",
                    (now_iso, limit),
                ).fetchall()
            pending = [dict(r) for r in rows]

        sent_count = 0
        failed_count = 0
        results: List[Dict[str, Any]] = []
        min_retry_delay: Optional[int] = None

        for row in pending:
            try:
                extra = json.loads(row.get("extra_json") or "{}")
                if not isinstance(extra, dict):
                    extra = {}
            except ValueError:
                extra = {}

            res = active_sender(
                row["channel"],
                row["title"],
                row["content"],
                cover_url=row.get("cover_url") or None,
                event_type=row["event_type"],
                extra=extra,
            )
            results.append({"id": row["id"], "channel": row["channel"], **res})
            next_attempt = int(row.get("attempt") or 0) + 1
            max_attempts = max(1, int(row.get("max_attempts") or MAX_DELIVERY_ATTEMPTS))
            updated_iso = current.isoformat()

            with get_db() as conn:
                if res.get("success"):
                    sent_count += 1
                    conn.execute(
                        """UPDATE notification_deliveries
                           SET status='sent', attempt=?, last_error='', sent_at=?, updated_at=?
                           WHERE id=?""",
                        (next_attempt, updated_iso, updated_iso, row["id"]),
                    )
                else:
                    failed_count += 1
                    reason = _sanitize_text(res.get("error") or "发送失败", 240)
                    if next_attempt < max_attempts:
                        delay = RETRY_BACKOFF_SECONDS[min(next_attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                        retry_at = (current + timedelta(seconds=delay)).isoformat()
                        if min_retry_delay is None or delay < min_retry_delay:
                            min_retry_delay = delay
                        conn.execute(
                            """UPDATE notification_deliveries
                               SET status='pending', attempt=?, next_retry_at=?, last_error=?, updated_at=?
                               WHERE id=?""",
                            (next_attempt, retry_at, reason, updated_iso, row["id"]),
                        )
                    else:
                        conn.execute(
                            """UPDATE notification_deliveries
                               SET status='failed', attempt=?, last_error=?, updated_at=?
                               WHERE id=?""",
                            (next_attempt, reason, updated_iso, row["id"]),
                        )
                    retry_note = (
                        f"已安排自动重试（第 {next_attempt}/{max_attempts} 次失败）。"
                        if next_attempt < max_attempts
                        else f"已重试 {max_attempts} 次仍失败，可在通知中心手动重发。"
                    )
                    _record_notice_row(
                        conn,
                        "外部通知发送失败",
                        f"通知渠道：{row['channel']}\n原因：{reason}\n{retry_note}\n原消息已保留在站内通知中。",
                        event_type="delivery_failed",
                        code=str(extra.get("code") or ""),
                        dedupe_key=f"delivery-failed:{row['id']}",
                    )
                conn.commit()

        if min_retry_delay is not None:
            trigger_delivery_wakeup(delay_seconds=min_retry_delay)

        return {
            "processed": len(pending),
            "sent": sent_count,
            "failed": failed_count,
            "results": results,
        }
    finally:
        _delivery_lock.release()


def dispatch_notification(
    title: str,
    content: str,
    *,
    cover_url: Optional[str] = None,
    event_type: str = "info",
    extra: Optional[Mapping[str, Any]] = None,
    code: str = "",
    job_id: Optional[int] = None,
    dedupe_key: Optional[str] = None,
    defer: bool = False,
) -> Dict[str, Any]:
    """Persist an in-app notification and route external deliveries via outbox."""
    video_code = code or str((extra or {}).get("code") or "")
    notification_id: Optional[int] = None
    delivery_ids: List[int] = []
    deduped = False
    store_failed = False
    try:
        with get_db() as conn:
            existed_before = False
            if dedupe_key:
                existed_before = bool(
                    conn.execute(
                        "SELECT 1 FROM app_notifications WHERE dedupe_key = ?",
                        (dedupe_key,),
                    ).fetchone()
                )
            notification_id = _record_notice_row(
                conn,
                title,
                content,
                event_type=event_type,
                code=video_code,
                job_id=job_id,
                dedupe_key=dedupe_key,
            )
            if notification_id is None:
                if existed_before:
                    deduped = True
                else:
                    store_failed = True
            else:
                delivery_ids = enqueue_deliveries(
                    conn,
                    notification_id,
                    event_type=event_type,
                    title=title,
                    content=content,
                    cover_url=cover_url,
                    extra=extra,
                )
            conn.commit()
    except Exception:
        logging.getLogger(__name__).warning("通知入队保存失败；原操作结果保留")
        return {"success": False, "error": "通知保存失败", "delivery_ids": []}

    if deduped:
        return {"success": True, "deduped": True, "notification_id": None, "delivery_ids": []}
    if store_failed:
        return {"success": False, "error": "站内消息保存失败", "notification_id": None, "delivery_ids": []}
    if not delivery_ids:
        return {"success": False, "error": "通知未启用或当前事件未订阅外部通道", "notification_id": notification_id, "delivery_ids": []}

    if defer:
        trigger_delivery_wakeup(delay_seconds=0)
        return {
            "success": True,
            "deferred": True,
            "notification_id": notification_id,
            "delivery_ids": delivery_ids,
        }

    run_res = process_due_deliveries(delivery_ids=delivery_ids)
    results = run_res.get("results") or []
    all_ok = bool(results) and all(item.get("success") for item in results)
    first_error = next((item.get("error") for item in results if not item.get("success")), "")
    return {
        "success": all_ok,
        "notification_id": notification_id,
        "delivery_ids": delivery_ids,
        "results": results,
        "message": "通知已由服务端接收" if all_ok else "",
        "error": first_error if not all_ok else "",
    }


def retry_delivery(delivery_id: int) -> Dict[str, Any]:
    """Reset a failed outbox delivery to pending and wake the delivery worker."""
    now_iso = datetime.now().isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, channel, status FROM notification_deliveries WHERE id = ?",
            (int(delivery_id),),
        ).fetchone()
        if not row:
            raise LookupError("未找到对应的通知投递记录")
        if row["status"] != "failed":
            raise ValueError("仅失败状态的通知投递允许手动重发")
        conn.execute(
            """UPDATE notification_deliveries
               SET status='pending', attempt=0, next_retry_at=?, last_error='', updated_at=?
               WHERE id=? AND status='failed'""",
            (now_iso, now_iso, int(delivery_id)),
        )
        conn.commit()
    trigger_delivery_wakeup(delay_seconds=0)
    return {"success": True, "id": int(delivery_id), "channel": row["channel"], "status": "pending"}
