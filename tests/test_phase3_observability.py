"""Phase 3 tests: NGi workbench projection, staging_probes backoff, explicit manual_review reasons."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.mdc_bridge import MDCBridge
from app.workbench import list_workbench, workbench_detail


class Phase3ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = db.DB_PATH
        db.DB_PATH = str(Path(self.tmp.name) / "cnmuse.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db)
        db.init_db()
        MDCBridge._last_checked_id = 0
        MDCBridge._last_gate_notice = None

    def _add_video_and_task(
        self,
        code="TX-500",
        *,
        mdc_status="pending",
        download_status="success",
        media_type="movie",
        in_emby=0,
    ):
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            cur = conn.execute(
                """INSERT INTO videos(code, title, actor_name, detail_url, magnet, download_status, mdc_status, media_type, in_emby, created_at, updated_at)
                   VALUES(?, ?, '艺人A', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    code,
                    f"片名 {code}",
                    f"https://madouqu.com/video/{code.lower()}/",
                    f"magnet:?xt=urn:btih:{code.encode().hex().ljust(40, '0')[:40]}",
                    download_status,
                    mdc_status,
                    media_type,
                    in_emby,
                    now,
                    now,
                ),
            )
            vid = cur.lastrowid
            tcur = conn.execute(
                """INSERT INTO download_tasks(video_code, video_title, actor_name, magnet, dest_folder, staging_folder, status, created_at, updated_at)
                   VALUES(?, ?, '艺人A', ?, ?, ?, 'success', ?, ?)""",
                (
                    code,
                    f"片名 {code}",
                    f"magnet:?xt=urn:btih:{code.encode().hex().ljust(40, '0')[:40]}",
                    f"/115/watch/艺人A/[{code}] 片名",
                    f"/115/staging/{code}",
                    now,
                    now,
                ),
            )
            tid = tcur.lastrowid
            conn.commit()
        return vid, tid

    def _add_ngi_row(self, vid, tid, code, state, *, job_id=None, error=""):
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO ngi_publications(video_id, task_id, code, source, size, snapshot, state, job_id, error, created_at, updated_at)
                   VALUES(?, ?, ?, ?, 500000000, '{}', ?, ?, ?, ?, ?)""",
                (vid, tid, code, f"/staging/{code}/{code}.mp4", state, job_id, error, now, now),
            )
            conn.commit()

    def test_ngi_processing_and_uncertain_surface_in_workbench(self):
        v1, t1 = self._add_video_and_task("TX-501", mdc_status="pending")
        self._add_ngi_row(v1, t1, "TX-501", "queued", job_id="job-ngi-1")

        v2, t2 = self._add_video_and_task("TX-502", mdc_status="pending")
        self._add_ngi_row(v2, t2, "TX-502", "uncertain", error="enqueue_result_unknown_no_replay")

        v3, t3 = self._add_video_and_task("TX-503", mdc_status="metadata_conflict")
        self._add_ngi_row(v3, t3, "TX-503", "blocked", job_id="job-ngi-3", error="native_job_failed")

        snap = list_workbench(scope="all", stage="all", q="", actor="", page=1, limit=50)
        by_code = {item["code"]: item for item in snap["items"]}

        # Active NGi publication must NOT be misclassified as awaiting_file
        self.assertEqual(by_code["TX-501"]["stage"], "ngi_processing")
        self.assertEqual(by_code["TX-501"]["group"], "processing")

        # Uncertain NGi submission must surface in attention & issues reminder
        self.assertEqual(by_code["TX-502"]["stage"], "ngi_uncertain")
        self.assertEqual(by_code["TX-502"]["group"], "attention")
        self.assertIn("enqueue_result_unknown_no_replay", by_code["TX-502"]["reason"])

        # Blocked NGi error is surfaced in metadata_conflict reason + detail
        self.assertEqual(by_code["TX-503"]["stage"], "metadata_conflict")
        self.assertIn("native_job_failed", by_code["TX-503"]["reason"])

        issues = list_workbench(scope="all", stage="all", q="", actor="", page=1, limit=50, reminder="issues")
        issue_codes = {item["code"] for item in issues["items"]}
        self.assertIn("TX-502", issue_codes)
        self.assertIn("TX-503", issue_codes)

        detail = workbench_detail("TX-503")
        self.assertEqual(detail["ngi_publication"]["job_id"], "job-ngi-3")
        self.assertEqual(detail["ngi_publication"]["error"], "native_job_failed")

    def test_staging_probes_record_evidence_and_backoff_dead_tasks(self):
        vid, tid = self._add_video_and_task("TX-600", mdc_status="pending")
        t0 = datetime(2026, 12, 6, 12, 0, 0)

        with db.get_db() as conn:
            p1 = db.record_staging_probe(conn, vid, tid, dir_readable=True, candidate_count=0, probe_status="waiting", now=t0)
            p2 = db.record_staging_probe(conn, vid, tid, dir_readable=True, candidate_count=0, probe_status="waiting", now=t0 + timedelta(minutes=1))
            p3 = db.record_staging_probe(conn, vid, tid, dir_readable=True, candidate_count=0, probe_status="waiting", now=t0 + timedelta(minutes=2))
            conn.commit()
        self.assertIsNone(p1["next_probe_at"])
        self.assertIsNone(p2["next_probe_at"])
        self.assertEqual(p3["consecutive_empty"], 3)
        self.assertIsNotNone(p3["next_probe_at"])

        # Backed-off video with future next_probe_at is skipped by MDCBridge rotation
        future = (datetime.now() + timedelta(hours=1)).isoformat()
        with db.get_db() as conn:
            conn.execute("UPDATE staging_probes SET next_probe_at = ? WHERE video_id = ?", (future, vid))
            conn.commit()

        with patch("app.ngi_pipeline.advance", return_value=False), \
             patch("app.cd2_client.CD2Client.publish_staged_video") as pub:
            MDCBridge().scan_and_auto_bridge()
        pub.assert_not_called()

        # Evidence is surfaced on awaiting_file reason and detail payload
        detail = workbench_detail("TX-600")
        self.assertEqual(detail["video"]["stage"], "awaiting_file")
        self.assertIn("连续空目录 3 次", detail["video"]["reason"])
        self.assertEqual(detail["staging_probe"]["consecutive_empty"], 3)

        # Once a ready video is observed, consecutive_empty & next_probe_at reset
        with db.get_db() as conn:
            p_ready = db.record_staging_probe(conn, vid, tid, dir_readable=True, candidate_count=1, probe_status="ready")
            conn.commit()
        self.assertEqual(p_ready["consecutive_empty"], 0)
        self.assertIsNone(p_ready["next_probe_at"])

    def test_manual_review_exposes_explicit_diagnostic_reasons(self):
        self._add_video_and_task("TX-701", mdc_status="pending", media_type="collection")
        self._add_video_and_task("TX-702", mdc_status="weird_legacy_state")

        d1 = workbench_detail("TX-701")["video"]
        self.assertEqual(d1["stage"], "manual_review")
        self.assertEqual(d1["manual_reason"], "unarchived_collection")
        self.assertEqual(d1["recommended_action"], "archive")

        d2 = workbench_detail("TX-702")["video"]
        self.assertEqual(d2["stage"], "manual_review")
        self.assertEqual(d2["manual_reason"], "unknown_mdc_status")
        self.assertEqual(d2["recommended_action"], "status")


if __name__ == "__main__":
    unittest.main()
