from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from datetime import datetime, timedelta
import os
import threading
from zoneinfo import ZoneInfo
from typing import Dict, Any, Optional

from app.clock import now_local
from app.coordination import BRIDGE_LOCK, register_publish_wakeup
from app.database import (
    enqueue_background_job,
    get_db,
    get_setting,
    log_event,
    register_job_finished_hook,
)

_scheduler: Optional[BackgroundScheduler] = None
_lock = threading.RLock()
_bridge_lock = BRIDGE_LOCK
_bridge_wakeup_pending = False

# The persisted terminal job timestamp is the clock, not process startup.
_PERIODIC = {
    "job_update_actors": ("refresh_all_actors", "actor_update_interval_hours", 24, 3600),
    "job_sync_subscriptions": ("sync_subscriptions", "video_sync_interval_hours", 4, 3600),
    "job_reconcile_subscriptions": ("reconcile_subscriptions", "subscription_reconcile_interval_hours", 24, 3600),
    "job_emby_reconcile": ("emby_sync", "emby_sync_interval_minutes", 10, 60),
    "job_source_recheck": ("recheck_source_resources", "source_recheck_interval_hours", 4, 3600),
}


def _setting_int(key: str, default: int, minimum: int = 1, maximum: int = 24 * 30) -> int:
    try:
        value = int(get_setting(key, str(default)))
    except (TypeError, ValueError):
        log_event("ERROR", f"设置 {key} 无效，已回退到 {default}", "scheduler")
        return default
    return max(minimum, min(value, maximum))


def _schedule_now():
    return now_local()


def periodic_next_run(job_type, interval_seconds, *, now=None):
    """Anchor to terminal completion (including failure); never to startup.

    A failure waits a full configured period rather than retrying external
    effects in a tight loop. Queued/running work is checked but never duplicated.
    """
    now = now or _schedule_now()
    with get_db() as conn:
        active = conn.execute(
            "SELECT 1 FROM background_jobs WHERE job_type=? AND status IN ('queued','running') LIMIT 1",
            (job_type,),
        ).fetchone()
        row = conn.execute(
            """SELECT id, COALESCE(finished_at, updated_at) AS completed_at FROM background_jobs
               WHERE job_type=? AND status IN ('success','failed')
               ORDER BY julianday(COALESCE(finished_at, updated_at)) DESC, id DESC LIMIT 1""",
            (job_type,),
        ).fetchone()
        children = conn.execute(
            """SELECT j.status, COALESCE(j.finished_at,j.updated_at) AS completed_at
               FROM background_job_children link JOIN background_jobs j ON j.id=link.child_job_id
               WHERE link.parent_job_id=?""", (row["id"],)
        ).fetchall() if row and job_type == "reconcile_subscriptions" else []
    if active or any(child["status"] in {"queued", "running"} for child in children):
        return now + timedelta(seconds=30)
    completed = []
    for item in ([row] if row else []) + list(children):
        try:
            finished = datetime.fromisoformat(item["completed_at"])
            completed.append(finished.replace(tzinfo=now.tzinfo) if finished.tzinfo is None else finished)
        except (TypeError, ValueError):
            pass
    if completed:
        return max(now, max(completed) + timedelta(seconds=interval_seconds))
    # First run or overdue: catch up once; dedupe prevents a restart burst.
    return now


def _period_seconds(scheduler_id):
    _job_type, key, default, unit = _PERIODIC[scheduler_id]
    value = _setting_int(key, default, 5 if unit == 60 else 1, 1440 if unit == 60 else 720)
    return value * unit


def _refresh_periodic_deadline(scheduler_id):
    scheduler = _scheduler
    if scheduler is None or not scheduler.running:
        return
    with _lock:
        if scheduler.get_job(scheduler_id):
            scheduler.modify_job(scheduler_id, next_run_time=periodic_next_run(
                _PERIODIC[scheduler_id][0], _period_seconds(scheduler_id)))


def background_job_finished(job_type):
    """Called only after the terminal state is committed, including manual runs."""
    if job_type == "reconcile_actor":
        _refresh_periodic_deadline("job_reconcile_subscriptions")
        return
    for scheduler_id, spec in _PERIODIC.items():
        if spec[0] == job_type:
            _refresh_periodic_deadline(scheduler_id)
            break


def _enqueue_periodic(scheduler_id, payload=None):
    if get_setting("scheduler_enabled", "true").lower() != "true":
        return
    if scheduler_id == "job_emby_reconcile" and not _emby_auto_sync_ready():
        return
    job_type = _PERIODIC[scheduler_id][0]
    now = _schedule_now()
    due = periodic_next_run(job_type, _period_seconds(scheduler_id), now=now)
    if due > now:
        _refresh_periodic_deadline(scheduler_id)
        return
    queued = enqueue_background_job(job_type, payload, dedupe_key=job_type)
    _refresh_periodic_deadline(scheduler_id)
    if not queued["duplicate"]:
        log_event("INFO", f"[定时任务] {job_type} 已到期，任务 #{queued['id']} 已排队", "scheduler")


def job_update_actors():
    _enqueue_periodic("job_update_actors")


def job_source_recheck():
    if get_setting('source_recheck_enabled','true').lower() == 'true':
        _enqueue_periodic('job_source_recheck')


def job_sync_emby():
    _enqueue_periodic("job_emby_reconcile")


def _emby_auto_sync_ready() -> bool:
    # Keep the two switches explicit: the integration must be enabled first,
    # then its periodic reconciliation can be enabled independently. Older
    # releases ignored emby_enabled, which made the console state misleading.
    if get_setting("emby_enabled", "false").lower() != "true":
        return False
    if get_setting("emby_auto_sync", "true").lower() != "true":
        return False
    return bool(
        str(get_setting("emby_server_url", "")).strip()
        and str(get_setting("emby_api_key", "")).strip()
    )


def job_sync_subscriptions():
    pages = _setting_int("max_pages_per_actor", 5, 1, 50)
    _enqueue_periodic("job_sync_subscriptions", {"max_pages": pages})


def job_reconcile_subscriptions():
    _enqueue_periodic("job_reconcile_subscriptions")


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    with _lock:
        if _scheduler is None:
            _scheduler = BackgroundScheduler(timezone=os.getenv("TZ", "Asia/Shanghai"))
        return _scheduler


def request_publish_wakeup(delay_seconds=0):
    """Coalesced one-shot wake, independent of the 60s discovery safety net.

    Never create/start a scheduler from an HTTP callback or a test. Actual
    publication still acquires the SQLite gate. An earlier pending wake wins.
    """
    scheduler = _scheduler
    if scheduler is None or not scheduler.running:
        return
    when = _schedule_now() + timedelta(seconds=max(0.1, float(delay_seconds)))
    with _lock:
        existing = scheduler.get_job("job_mdc_publish_wakeup")
        if existing and existing.next_run_time and existing.next_run_time <= when:
            return
        scheduler.add_job(job_publish_wakeup, trigger="date", run_date=when,
                          id="job_mdc_publish_wakeup", name="MDC 发布到期唤醒",
                          # A wake can arrive while a previous wake is still
                          # probing CD2. Permit a second lightweight dispatcher
                          # to re-arm; _bridge_lock keeps actual scans serial.
                          replace_existing=True, coalesce=True, max_instances=2,
                          misfire_grace_time=30)


def _dispatch_publish_wakeup(delay_seconds=0):
    return request_publish_wakeup(delay_seconds)


def _dispatch_job_finished(job_type):
    return background_job_finished(job_type)


register_publish_wakeup(_dispatch_publish_wakeup)
register_job_finished_hook(_dispatch_job_finished)


def job_publish_wakeup():
    # Keep long manual work on the normal worker, not this short wake timer.
    # Advancing its next tick preserves its max_instances and process lock.
    scheduler = _scheduler
    with _lock:
        if scheduler is not None and scheduler.running and scheduler.get_job("job_background_worker"):
            scheduler.modify_job("job_background_worker", next_run_time=_schedule_now())
    job_mdc_auto_bridge()


def job_mdc_auto_bridge():
    global _bridge_wakeup_pending
    enabled = get_setting("mdcng_enabled", "false").lower() == "true"
    auto_trigger = get_setting("mdcng_auto_trigger", "true").lower() == "true"
    scheduled = get_setting("scheduler_enabled", "true").lower() == "true"
    if not (enabled and auto_trigger and scheduled):
        return
    with _lock:
        if not _bridge_lock.acquire(blocking=False):
            # One pending signal, not a one-second retry loop while a slow CD2
            # directory probe runs. The running scan re-arms after completion.
            _bridge_wakeup_pending = True
            return
    try:
        from app.mdc_bridge import MDCBridge
        MDCBridge().scan_and_auto_bridge()
    except Exception as exc:
        log_event("DEBUG", f"主视频预处理巡检异常: {type(exc).__name__}", "mdcng")
    finally:
        with _lock:
            _bridge_lock.release()
            if _bridge_wakeup_pending:
                _bridge_wakeup_pending = False
                request_publish_wakeup()


def job_process_queue():
    try:
        job_notification_delivery()
    except Exception:
        pass
    try:
        from app.jobs import process_one_background_job
        process_one_background_job()
    except Exception as exc:
        log_event("ERROR", f"后台任务队列巡检异常: {type(exc).__name__}", "jobs")


def job_notification_delivery():
    try:
        from app.notification_delivery import process_due_deliveries
        process_due_deliveries(limit=20)
    except Exception as exc:
        log_event("WARNING", f"通知外发队列巡检异常: {type(exc).__name__}", "notifier")


def request_delivery_wakeup(delay_seconds: float = 0) -> None:
    """Wake the lightweight notification delivery worker promptly after enqueueing."""
    try:
        scheduler = get_scheduler()
        if not scheduler.running:
            return
        run_at = datetime.now() + timedelta(seconds=max(0, delay_seconds))
        scheduler.add_job(
            job_notification_delivery,
            trigger=DateTrigger(run_date=run_at),
            id="job_notification_delivery_wakeup",
            name="即时通知外发唤醒",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
    except Exception:
        pass


def _add_worker(scheduler: BackgroundScheduler) -> None:
    scheduler.add_job(
        job_process_queue,
        # Long CD2/MDC operations can occupy the sole worker for minutes.
        # Polling faster only multiplies APScheduler max_instances warnings;
        # the publish gate, not this idle poll, dominates real wait time.
        trigger=IntervalTrigger(seconds=5),
        id="job_background_worker",
        name="持久化后台任务队列",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )


from app.notification_delivery import register_delivery_wakeup as _register_delivery_wakeup
_register_delivery_wakeup(request_delivery_wakeup)


def start_scheduler():
    with _lock:
        _configure_scheduler()


def _configure_scheduler():
    scheduler = get_scheduler()
    enabled = get_setting("scheduler_enabled", "true").lower() == "true"
    actor_hours = _setting_int("actor_update_interval_hours", 24)
    video_hours = _setting_int("video_sync_interval_hours", 4)
    reconcile_hours = _setting_int("subscription_reconcile_interval_hours", 24)
    emby_minutes = _setting_int("emby_sync_interval_minutes", 10, 5, 24 * 60)
    source_recheck_enabled = get_setting('source_recheck_enabled','true').lower() == 'true'
    emby_scheduled = _emby_auto_sync_ready()

    # Reconfigure timers, not running workers. Stable ids plus the worker and
    # bridge locks preserve single-flight execution during a settings save.
    _add_worker(scheduler)
    for job_id in (*_PERIODIC, "job_mdc_auto_bridge"):
        if (not enabled or (job_id == "job_emby_reconcile" and not emby_scheduled)
                or (job_id == 'job_source_recheck' and not source_recheck_enabled)) and scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

    if enabled:
        if source_recheck_enabled:
            scheduler.add_job(job_source_recheck,trigger=IntervalTrigger(hours=_setting_int('source_recheck_interval_hours',4)),
                id='job_source_recheck',next_run_time=periodic_next_run('recheck_source_resources',_period_seconds('job_source_recheck')),
                name='旧页面源链滚动复查',replace_existing=True,coalesce=True,max_instances=1)
        scheduler.add_job(
            job_update_actors,
            trigger=IntervalTrigger(hours=actor_hours),
            id="job_update_actors",
            next_run_time=periodic_next_run(_PERIODIC["job_update_actors"][0], _period_seconds("job_update_actors")),
            name="定时更新演员与厂牌目录",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            job_mdc_auto_bridge,
            trigger=IntervalTrigger(seconds=60),
            id="job_mdc_auto_bridge",
            name="MDC-NG 主视频安全预处理",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        if emby_scheduled:
            scheduler.add_job(
                job_sync_emby,
                trigger=IntervalTrigger(minutes=emby_minutes),
                id="job_emby_reconcile",
                next_run_time=periodic_next_run(_PERIODIC["job_emby_reconcile"][0], _period_seconds("job_emby_reconcile")),
                name="定期完整比对 Emby 入库状态",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        scheduler.add_job(
            job_sync_subscriptions,
            trigger=IntervalTrigger(hours=video_hours),
            id="job_sync_subscriptions",
            next_run_time=periodic_next_run(_PERIODIC["job_sync_subscriptions"][0], _period_seconds("job_sync_subscriptions")),
            name="定时检查订阅演员并推送下载",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            job_reconcile_subscriptions,
            trigger=IntervalTrigger(hours=reconcile_hours),
            id="job_reconcile_subscriptions",
            next_run_time=periodic_next_run(_PERIODIC["job_reconcile_subscriptions"][0], _period_seconds("job_reconcile_subscriptions")),
            name="订阅艺人定期全量查漏",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    if not scheduler.running:
        scheduler.start()
    if enabled:
        from app.mdc_publish_gate import next_publish_check_delay
        request_publish_wakeup(next_publish_check_delay())
        log_event(
            "INFO",
            f"定时调度器已启动/重载 (演员: {actor_hours}小时, 关注: {video_hours}小时, 订阅全量对账: {reconcile_hours}小时, "
            f"Emby: {'每' + str(emby_minutes) + '分钟' if emby_scheduled else '关闭'})",
            "scheduler",
        )
    else:
        log_event("INFO", "周期调度已禁用；手动任务队列仍保持可恢复运行", "scheduler")


def stop_scheduler():
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
        _scheduler = None


def get_scheduler_status() -> Dict[str, Any]:
    scheduler = get_scheduler()
    jobs = []
    if scheduler.running:
        for job in scheduler.get_jobs():
            jobs.append({
                "id": job.id,
                "name": job.name,
                "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
            })

    last_runs: Dict[str, Any] = {}
    scheduled_job_types = {
        "job_update_actors": "refresh_all_actors",
        "job_sync_subscriptions": "sync_subscriptions",
        "job_reconcile_subscriptions": "reconcile_subscriptions",
        "job_emby_reconcile": "emby_sync",
        "job_source_recheck": "recheck_source_resources",
    }
    with get_db() as conn:
        for scheduler_id, job_type in scheduled_job_types.items():
            row = conn.execute(
                """SELECT id, status, started_at, finished_at, updated_at, error_message
                   FROM background_jobs
                   WHERE job_type = ? AND status IN ('success', 'failed')
                   ORDER BY COALESCE(finished_at, updated_at) DESC, id DESC
                   LIMIT 1""",
                (job_type,),
            ).fetchone()
            last_runs[scheduler_id] = dict(row) if row else None
    return {
        "running": scheduler.running,
        "enabled": get_setting("scheduler_enabled", "true").lower() == "true",
        "jobs": jobs,
        "last_runs": last_runs,
        "current_time": datetime.now().isoformat(),
    }
