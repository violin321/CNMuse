"""Tests for marking shared-magnet duplicate entries as covered by an existing film."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from fastapi import HTTPException

from app import database as db
from app.api import (
    MarkDuplicateModel,
    mark_video_duplicate_covered,
    unmark_video_duplicate_covered,
)
from app.workbench import list_workbench, workbench_detail


class DuplicateCoveredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = db.DB_PATH
        db.DB_PATH = str(Path(self.tmp.name) / "cnmuse.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db)
        db.init_db()

    def _add_video(self, code, *, title="片名", magnet="", in_emby=0, download_status="pending", mdc_status="none"):
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos(code, title, actor_name, detail_url, magnet, download_status, mdc_status, media_type, in_emby, created_at, updated_at)
                   VALUES(?, ?, '米菲兔', ?, ?, ?, ?, 'movie', ?, ?, ?)""",
                (code, title, f"https://madouqu.com/video/{code}/", magnet, download_status, mdc_status, in_emby, now, now),
            )
            conn.commit()

    def test_mark_and_unmark_duplicate_covered_updates_workbench_and_clears_reminders(self):
        mag = "magnet:?xt=urn:btih:05d9676d5b82694af61c2e9d109101f26c355886"
        self._add_video("tx839", title="骚妻NTR醉酒出轨", magnet=mag, in_emby=1, download_status="success", mdc_status="success")
        self._add_video("xjx-0119", title="XJX-0119 朋友妻醉酒欺", magnet=mag, in_emby=0, download_status="failed", mdc_status="none")

        before = workbench_detail("xjx-0119")
        self.assertEqual(before["video"]["stage"], "shared")
        self.assertEqual([c["code"] for c in before["covered_by_candidates"]], ["tx839"])

        res = mark_video_duplicate_covered("xjx-0119", MarkDuplicateModel(covered_by_code="tx839"))
        self.assertTrue(res["success"])
        self.assertEqual(res["covered_by_code"], "tx839")

        after = workbench_detail("xjx-0119")
        self.assertEqual(after["video"]["stage"], "duplicate_covered")
        self.assertEqual(after["video"]["group"], "done")
        self.assertEqual(after["video"]["in_emby"], 0)
        self.assertEqual(after["video"]["duplicate_of_code"], "tx839")
        self.assertIn("tx839", after["video"]["reason"])
        self.assertEqual(after["covered_by_candidates"], [])

        # Cleared from pending, resources, and issues reminders even though download_status='failed'
        pending = list_workbench(scope="all", stage="pending", q="", actor="", page=1, limit=50)
        self.assertNotIn("xjx-0119", [i["code"] for i in pending["items"]])
        issues = list_workbench(scope="all", stage="all", q="", actor="", page=1, limit=50, reminder="issues")
        self.assertNotIn("xjx-0119", [i["code"] for i in issues["items"]])
        resources = list_workbench(scope="all", stage="all", q="", actor="", page=1, limit=50, reminder="resources")
        self.assertNotIn("xjx-0119", [i["code"] for i in resources["items"]])

        # Reversible via unmark
        undone = unmark_video_duplicate_covered("xjx-0119")
        self.assertTrue(undone["success"])
        restored = workbench_detail("xjx-0119")
        self.assertEqual(restored["video"]["stage"], "shared")
        self.assertEqual(restored["video"]["duplicate_of_code"], "")

    def test_mark_duplicate_enforces_safety_guards(self):
        mag1 = "magnet:?xt=urn:btih:05d9676d5b82694af61c2e9d109101f26c355886"
        mag2 = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
        self._add_video("tx839", magnet=mag1, in_emby=1, download_status="success", mdc_status="success")
        self._add_video("xjx-0119", magnet=mag1, in_emby=0)
        self._add_video("uncollected", magnet=mag1, in_emby=0, mdc_status="none")
        self._add_video("other-mag", magnet=mag2, in_emby=1, download_status="success", mdc_status="success")

        # Cannot mark an already-in-Emby film as duplicate
        with self.assertRaises(HTTPException) as ctx:
            mark_video_duplicate_covered("tx839", MarkDuplicateModel(covered_by_code="other-mag"))
        self.assertEqual(ctx.exception.status_code, 409)

        # Cannot cover with an uncollected film
        with self.assertRaises(HTTPException) as ctx:
            mark_video_duplicate_covered("xjx-0119", MarkDuplicateModel(covered_by_code="uncollected"))
        self.assertEqual(ctx.exception.status_code, 409)

        # Cannot cover with a different magnet film
        with self.assertRaises(HTTPException) as ctx:
            mark_video_duplicate_covered("xjx-0119", MarkDuplicateModel(covered_by_code="other-mag"))
        self.assertEqual(ctx.exception.status_code, 409)

        # Cannot mark while an active job exists
        db.enqueue_background_job("push_video", {"code": "xjx-0119"}, dedupe_key="push_video:xjx-0119")
        with self.assertRaises(HTTPException) as ctx:
            mark_video_duplicate_covered("xjx-0119", MarkDuplicateModel(covered_by_code="tx839"))
        self.assertEqual(ctx.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
