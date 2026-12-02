"""Deterministic timing regressions. Paused timers, isolated DB, no network."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, Mock
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from app import database as db, scheduler as scheduling
from app.mdc_publish_gate import try_acquire_publish_slot, mark_publish_started, release_publish_slot, next_publish_check_delay


class SchedulerDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, "DB_PATH", os.path.join(self.temp.name, "test.db"))
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.addCleanup(self.temp.cleanup)
        db.init_db()
        self.now = datetime(2026, 9, 23, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.clock = patch.object(scheduling, "_schedule_now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
        self.scheduler.start(paused=True)
        self.addCleanup(lambda: self.scheduler.shutdown(wait=True))
        self.scheduler_patch = patch.object(scheduling, "_scheduler", self.scheduler)
        self.scheduler_patch.start()
        self.addCleanup(self.scheduler_patch.stop)

    def completed(self, job_type="sync_subscriptions", ago=1, success=True, aware=False):
        job = db.enqueue_background_job(job_type, dedupe_key=job_type)
        with db.get_db() as conn:
            stamp = self.now - timedelta(hours=ago)
            if not aware:
                stamp = stamp.replace(tzinfo=None)
            conn.execute("UPDATE background_jobs SET status=?, finished_at=?, updated_at=? WHERE id=?",
                         ("success" if success else "failed", stamp.isoformat(), stamp.isoformat(), job["id"]))
        return job["id"]

    def test_restart_keeps_completion_plus_interval(self):
        self.completed(ago=1)
        scheduling.start_scheduler()
        expected = self.now + timedelta(hours=3)
        self.assertEqual(self.scheduler.get_job("job_sync_subscriptions").next_run_time, expected)
        self.clock.return_value = self.now + timedelta(minutes=10)
        scheduling.start_scheduler()
        self.assertEqual(self.scheduler.get_job("job_sync_subscriptions").next_run_time, expected)

    def test_never_run_and_overdue_are_due_now(self):
        self.assertEqual(scheduling.periodic_next_run("reconcile_subscriptions", 86400), self.now)
        self.completed("reconcile_subscriptions", ago=30)
        self.assertEqual(scheduling.periodic_next_run("reconcile_subscriptions", 86400), self.now)
        scheduling.job_reconcile_subscriptions()
        scheduling.job_reconcile_subscriptions()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE status='queued'").fetchone()[0], 1)

    def test_running_or_queued_is_not_duplicated(self):
        self.completed(ago=10)
        db.enqueue_background_job("sync_subscriptions", dedupe_key="sync_subscriptions")
        scheduling.job_sync_subscriptions()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE status='queued'").fetchone()[0], 1)
        self.assertEqual(scheduling.periodic_next_run("sync_subscriptions", 14400), self.now + timedelta(seconds=30))

    def test_failure_gets_normal_interval_not_instant_retry(self):
        self.completed(ago=1, success=False)
        self.assertEqual(scheduling.periodic_next_run("sync_subscriptions", 14400), self.now + timedelta(hours=3))
        scheduling.job_sync_subscriptions()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE status='queued'").fetchone()[0], 0)

    def test_interval_edit_recomputes_from_completion_not_settings_save(self):
        self.completed(ago=2, aware=True)
        db.set_setting("video_sync_interval_hours", "3")
        scheduling.start_scheduler()
        self.assertEqual(self.scheduler.get_job("job_sync_subscriptions").next_run_time, self.now + timedelta(hours=1))
        db.set_setting("video_sync_interval_hours", "1")
        scheduling.start_scheduler()
        self.assertEqual(self.scheduler.get_job("job_sync_subscriptions").next_run_time, self.now)

    def test_completion_hook_refreshes_deadline_after_commit(self):
        scheduling.start_scheduler()
        job = db.enqueue_background_job("sync_subscriptions", dedupe_key="sync_subscriptions")
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET status='running' WHERE id=?", (job['id'],))
        db.finish_background_job(job['id'], True)
        with db.get_db() as conn:
            stamp = conn.execute("SELECT finished_at FROM background_jobs WHERE id=?", (job['id'],)).fetchone()[0]
        expected = datetime.fromisoformat(stamp).replace(tzinfo=self.now.tzinfo) + timedelta(hours=4)
        self.assertEqual(self.scheduler.get_job("job_sync_subscriptions").next_run_time, max(self.now, expected))

    def test_disabled_periodic_jobs_do_not_catch_up_or_remove_worker(self):
        scheduling.start_scheduler()
        db.set_setting("scheduler_enabled", "false")
        scheduling.start_scheduler()
        scheduling.job_sync_subscriptions()
        self.assertIsNone(self.scheduler.get_job("job_sync_subscriptions"))
        self.assertIsNotNone(self.scheduler.get_job("job_background_worker"))
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0], 0)

    def seed_gate(self, elapsed=55):
        now = self.now.replace(tzinfo=None)
        with db.get_db() as conn:
            for code in ('tx27','tx28'):
                conn.execute("INSERT INTO videos(code,title,detail_url,mdc_status) VALUES(?,?,?,'pending')", (code,'test','https://example.test/'+code))
        self.assertTrue(try_acquire_publish_slot('tx27', now=now-timedelta(seconds=elapsed))['acquired'])
        mark_publish_started('tx27', now=now-timedelta(seconds=elapsed))
        return now

    def test_callback_wakes_at_five_seconds_not_next_minute(self):
        now = self.seed_gate()
        release_publish_slot('tx27', now=now)
        wake = self.scheduler.get_job('job_mdc_publish_wakeup')
        self.assertEqual(wake.next_run_time, self.now + timedelta(seconds=5))
        self.assertEqual(try_acquire_publish_slot('tx28', now=now)['reason'], 'cooldown')
        self.assertTrue(try_acquire_publish_slot('tx28', now=now+timedelta(seconds=5))['acquired'])

    def test_late_callback_never_releases_another_owner_or_schedules_wake(self):
        now = self.seed_gate()
        self.assertFalse(release_publish_slot('tx28', now=now))
        self.assertIsNone(self.scheduler.get_job('job_mdc_publish_wakeup'))
        self.assertEqual(try_acquire_publish_slot('tx28', now=now)['owner_code'], 'tx27')

    def test_cooldown_remaining_rounds_up_not_down(self):
        now = self.seed_gate(elapsed=54.8)
        release_publish_slot('tx27', now=now, notify=False)
        self.assertEqual(try_acquire_publish_slot('tx28', now=now)['remaining_seconds'], 6)
        self.assertFalse(try_acquire_publish_slot('tx28', now=now+timedelta(seconds=5))['acquired'])

    def test_coalesced_wake_never_postpones_earlier_deadline(self):
        scheduling.request_publish_wakeup(5)
        scheduling.request_publish_wakeup(30)
        self.assertEqual(self.scheduler.get_job('job_mdc_publish_wakeup').next_run_time, self.now+timedelta(seconds=5))
        scheduling.request_publish_wakeup(2)
        self.assertEqual(self.scheduler.get_job('job_mdc_publish_wakeup').next_run_time, self.now+timedelta(seconds=2))

    def test_read_only_empty_candidate_probe_does_not_wake_in_a_loop(self):
        now = self.seed_gate()
        release_publish_slot('tx27', now=now, notify=False)
        self.assertIsNone(self.scheduler.get_job('job_mdc_publish_wakeup'))

    def test_manual_gate_wait_is_brought_forward_without_retrying_other_jobs(self):
        now = self.seed_gate()
        ids = []
        for kind in ('resolve_collection_parts','refresh_all_actors'):
            job = db.enqueue_background_job(kind)
            ids.append(job['id'])
            with db.get_db() as conn:
                conn.execute("UPDATE background_jobs SET available_at=? WHERE id=?", ((now+timedelta(seconds=90)).isoformat(), job['id']))
        release_publish_slot('tx27', now=now)
        with db.get_db() as conn:
            rows = conn.execute("SELECT status,available_at FROM background_jobs ORDER BY id").fetchall()
        self.assertEqual([r['status'] for r in rows], ['queued','queued'])
        self.assertEqual(rows[0]['available_at'], (now+timedelta(seconds=5)).isoformat())
        self.assertEqual(rows[1]['available_at'], (now+timedelta(seconds=90)).isoformat())

    def test_bridge_wake_and_interval_cannot_run_two_scans(self):
        db.set_setting('mdcng_enabled','true')
        # A callback arrives while the first scan runs: retain one signal and
        # re-arm at completion, rather than repeatedly polling the busy lock.
        with patch('app.mdc_bridge.MDCBridge.scan_and_auto_bridge',
                   side_effect=lambda: scheduling.job_mdc_auto_bridge()) as scan:
            scheduling.job_mdc_auto_bridge()
        scan.assert_called_once()
        self.assertEqual(self.scheduler.get_job('job_mdc_publish_wakeup').next_run_time,
                         self.now+timedelta(seconds=0.1))
        self.assertFalse(scheduling._bridge_wakeup_pending)

    def test_persisted_gate_recovers_cooldown_and_active_timeout_deadline(self):
        now = self.seed_gate()
        self.assertEqual(next_publish_check_delay(now=now), 845)
        release_publish_slot('tx27', now=now, notify=False)
        self.assertEqual(next_publish_check_delay(now=now), 5)
        self.assertEqual(next_publish_check_delay(now=now+timedelta(seconds=6)), 0)

    def test_settings_reload_restores_persisted_wake_without_resetting_cooldown(self):
        now = self.seed_gate()
        release_publish_slot('tx27', now=now, notify=False)
        with patch('app.mdc_publish_gate._now', return_value=now):
            scheduling.start_scheduler()
        self.assertEqual(self.scheduler.get_job('job_mdc_publish_wakeup').next_run_time, self.now+timedelta(seconds=5))

    def test_reconcile_waits_for_children_then_anchors_to_last_child_completion(self):
        parent = self.completed('reconcile_subscriptions', ago=30)
        child = db.enqueue_background_job('reconcile_actor', {'name':'test'}, dedupe_key='reconcile_actor:test')
        with db.get_db() as conn:
            conn.execute('INSERT INTO background_job_children VALUES(?,?)', (parent, child['id']))
        self.assertEqual(scheduling.periodic_next_run('reconcile_subscriptions',86400), self.now+timedelta(seconds=30))
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET status='success',finished_at=? WHERE id=?",
                         ((self.now-timedelta(hours=1)).isoformat(),child['id']))
        self.assertEqual(scheduling.periodic_next_run('reconcile_subscriptions',86400), self.now+timedelta(hours=23))

    def test_reconcile_dispatch_links_existing_children_and_ignores_forged_parent(self):
        from app.jobs import process_one_background_job
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(name,tag_url,is_subscribed) VALUES('actor','https://example.test/tag',1)")
        parent = db.enqueue_background_job('reconcile_subscriptions', {'_parent_job_id':999999})
        result = process_one_background_job()
        self.assertTrue(result['success'])
        with db.get_db() as conn:
            links=conn.execute('SELECT parent_job_id,child_job_id FROM background_job_children').fetchall()
            child=conn.execute("SELECT id FROM background_jobs WHERE job_type='reconcile_actor'").fetchone()[0]
        self.assertEqual([tuple(row) for row in links],[(parent['id'],child)])
        self.assertEqual(scheduling.periodic_next_run('reconcile_subscriptions',86400),self.now+timedelta(seconds=30))
