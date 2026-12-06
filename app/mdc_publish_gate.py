"""Persistent single-flight gate for publishing videos into MDC-NG's watch tree.

MDC-NG may reuse one FlareSolverr browser session across scraper workers. Releasing
multiple files at once can therefore make parallel provider requests observe the
same page. This gate is stored in SQLite so scheduler runs, background jobs, and
container restarts cannot publish a second video while the first is still being
scraped.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import sqlite3
import math
from typing import Any

from app import database as db


_ACTIVE_MDC_STATUSES = {"pending", "ready_for_mdc"}


def _now(value: datetime | None = None) -> datetime:
    return value or datetime.now()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _seconds_setting(key: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(db.get_setting(key, str(default)))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(value, maximum))


def try_acquire_publish_slot(code: str, *, now: datetime | None = None, repair_failed_video: bool = False) -> dict[str, Any]:
    """Atomically acquire the one global MDC publish slot.

    A completed/failed owner is cleared automatically. An abandoned owner can be
    replaced after a conservative timeout so a process crash does not stop the
    pipeline forever. The cooldown is measured from the last confirmed/uncertain
    filesystem publication, not from the webhook, so a very fast callback cannot
    immediately start a new FlareSolverr request.
    """
    code = str(code or "").strip().lower()
    if not code:
        raise ValueError("MDC 发布锁缺少影片番号")

    current = _now(now)
    current_text = current.isoformat()
    cooldown = _seconds_setting("mdcng_publish_cooldown_seconds", 60, 30, 3600)
    stale_after = _seconds_setting("mdcng_publish_lock_timeout_seconds", 900, 120, 86400)

    conn = sqlite3.connect(db.DB_PATH, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("BEGIN IMMEDIATE")
        from app.ngi_pipeline import owns_current
        video = conn.execute('SELECT id FROM videos WHERE lower(code)=? LIMIT 1', (code,)).fetchone()
        if video and owns_current(conn, video['id']):
            raise ValueError('当前资源已由原生 URL 队列接管，请核查其提交记录；未向目录监控重复发布')
        gate = conn.execute("SELECT * FROM mdc_publish_gate WHERE id = 1").fetchone()
        if gate is None:
            conn.execute(
                "INSERT INTO mdc_publish_gate (id, updated_at) VALUES (1, ?)",
                (current_text,),
            )
            gate = conn.execute("SELECT * FROM mdc_publish_gate WHERE id = 1").fetchone()

        owner = str(gate["owner_code"] or "").strip().lower()
        stale_owner = ""
        if owner:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ngi_publications'").fetchone():
                native = conn.execute("""SELECT 1 FROM ngi_publications WHERE lower(code)=?
                    AND state NOT IN ('verified','blocked') LIMIT 1""", (owner,)).fetchone()
                if native:
                    conn.execute('COMMIT')
                    return {'acquired': False, 'reason': 'active', 'owner_code': owner,
                            'owner_status': 'native_queue', 'remaining_seconds': 30}
            row = conn.execute(
                "SELECT mdc_status FROM videos WHERE LOWER(code) = ? LIMIT 1", (owner,)
            ).fetchone()
            owner_status = str(row["mdc_status"] or "") if row else ""
            acquired_at = _parse_time(gate["acquired_at"])
            age = (current - acquired_at).total_seconds() if acquired_at else float("inf")
            if owner_status not in _ACTIVE_MDC_STATUSES:
                conn.execute(
                    "UPDATE mdc_publish_gate SET owner_code = NULL, acquired_at = NULL, updated_at = ? WHERE id = 1",
                    (current_text,),
                )
                owner = ""
            elif age < stale_after:
                conn.execute("COMMIT")
                return {
                    "acquired": False,
                    "reason": "active",
                    "owner_code": owner,
                    "owner_status": owner_status,
                    "remaining_seconds": max(1, math.ceil(stale_after - age)),
                }
            else:
                stale_owner = owner
                owner = ""

        last_published = _parse_time(gate["last_published_at"])
        if last_published:
            elapsed = (current - last_published).total_seconds()
            if elapsed < cooldown:
                conn.execute("COMMIT")
                return {
                    "acquired": False,
                    "reason": "cooldown",
                    "owner_code": "",
                    "remaining_seconds": max(1, math.ceil(cooldown - elapsed)),
                }

        if repair_failed_video:
            # Reserve the slot and transition the failed film in one SQLite
            # transaction. Otherwise a second publisher could discard an owner
            # whose film still looks failed between acquisition and rename.
            conn.execute(
                """UPDATE videos SET mdc_status='ready_for_mdc', updated_at=?
                   WHERE lower(code)=? AND mdc_status='failed'""",
                (current_text, code),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                conn.execute("COMMIT")
                return {"acquired": False, "reason": "state_changed"}
        conn.execute(
            """UPDATE mdc_publish_gate
               SET owner_code = ?, acquired_at = ?, updated_at = ?
               WHERE id = 1""",
            (code, current_text, current_text),
        )
        conn.execute("COMMIT")
        return {
            "acquired": True,
            "reason": "acquired",
            "owner_code": code,
            "stale_owner": stale_owner,
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def next_publish_check_delay(*, now: datetime | None = None) -> float:
    """Recover a wake deadline from persistent state after startup/reload.

    This is only a hint to the scheduler, never permission to publish. The
    transactional acquisition below/above remains the source of truth.
    """
    current = _now(now)
    with db.get_db() as conn:
        gate = conn.execute("SELECT * FROM mdc_publish_gate WHERE id=1").fetchone()
        if not gate:
            return 0
        owner = str(gate["owner_code"] or "").lower()
        row = conn.execute("SELECT mdc_status FROM videos WHERE LOWER(code)=? LIMIT 1", (owner,)).fetchone() if owner else None
    cooldown = _seconds_setting("mdcng_publish_cooldown_seconds", 60, 30, 3600)
    last_published = _parse_time(gate["last_published_at"])
    delay = max(0, cooldown - (current - last_published).total_seconds()) if last_published else 0
    if row and row["mdc_status"] in _ACTIVE_MDC_STATUSES:
        acquired = _parse_time(gate["acquired_at"])
        timeout = _seconds_setting("mdcng_publish_lock_timeout_seconds", 900, 120, 86400)
        if acquired:
            delay = max(delay, timeout - (current - acquired).total_seconds())
    return max(0, delay)


def mark_publish_started(code: str, *, now: datetime | None = None) -> bool:
    """Record that the watched tree may now contain this video's main file."""
    code = str(code or "").strip().lower()
    stamp = _now(now).isoformat()
    with db.get_db() as conn:
        conn.execute(
            """UPDATE mdc_publish_gate
               SET last_published_at = ?, updated_at = ?
               WHERE id = 1 AND LOWER(owner_code) = ?""",
            (stamp, stamp, code),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
    return bool(changed)


def release_publish_slot(code: str, *, now: datetime | None = None, notify: bool = True) -> bool:
    """Release only the matching owner; an old callback cannot unlock a newer job."""
    code = str(code or "").strip().lower()
    current = _now(now)
    stamp = current.isoformat()
    with db.get_db() as conn:
        conn.execute(
            """UPDATE mdc_publish_gate
               SET owner_code = NULL, acquired_at = NULL, updated_at = ?
               WHERE id = 1 AND LOWER(owner_code) = ?""",
            (stamp, code),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        row = conn.execute("SELECT last_published_at FROM mdc_publish_gate WHERE id=1").fetchone()
        conn.commit()
    if changed and notify:
        # Every operation below is advisory. A committed release must not turn
        # into an HTTP failure if waking a timer/deferred job happens to fail.
        try:
            last_published = _parse_time(row[0]) if row else None
            cooldown = _seconds_setting("mdcng_publish_cooldown_seconds", 60, 30, 3600)
            delay = max(0, cooldown - (current - last_published).total_seconds()) if last_published else 0
            # Bring only pre-publication manual waits forward, never a running
            # job or an operation that has already reached an external service.
            due = (current + timedelta(seconds=delay)).isoformat()
            with db.get_db() as conn:
                conn.execute(
                    """UPDATE background_jobs SET available_at=?
                       WHERE status='queued' AND available_at>?
                         AND job_type IN ('resolve_collection_main_video','resolve_collection_parts','repair_mdc_code_only','organize_video')""",
                    (due, due),
                )
            from app.coordination import request_publish_wakeup
            request_publish_wakeup(delay)
        except Exception:
            db.log_event("WARNING", "发布锁已释放；即时唤醒失败，等待常规巡检", "mdcng")
    return bool(changed)


def get_publish_gate_state() -> dict[str, Any]:
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM mdc_publish_gate WHERE id = 1").fetchone()
    return dict(row) if row else {}
