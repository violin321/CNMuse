"""Phase 2 tests for the unified file-attribution adapter and API endpoints."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import api
from app import database as db
from app.file_attribution import (
    UNIFIED_ROLES,
    map_supplement_role_to_decision,
    suggest_ignore_candidate,
)


class FileAttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = str(Path(self.tmp.name) / "cnmuse.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db_path)
        db.init_db()
        self.client = TestClient(api.app, client=("127.0.0.1", 50000))

    def _insert_video(self, code="TX-100", title="测试正片", magnet="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                      download_status="success", mdc_status="success", in_emby=0):
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            cur = conn.execute(
                """INSERT INTO videos(code, title, actor_name, detail_url, magnet, download_status, mdc_status, in_emby, created_at, updated_at)
                   VALUES(?, ?, '艺人A', ?, ?, ?, ?, ?, ?, ?)""",
                (code, title, f"https://madouqu.com/video/{code.lower()}/", magnet, download_status, mdc_status, in_emby, now, now),
            )
            vid = cur.lastrowid
            conn.commit()
        return vid

    def _insert_task(self, code="TX-100", magnet="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                     staging="/115/staging/TX-100", dest="/115/watch/艺人A/[TX-100] 测试正片", status="success"):
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            cur = conn.execute(
                """INSERT INTO download_tasks(video_code, video_title, actor_name, magnet, dest_folder, staging_folder, status, created_at, updated_at)
                   VALUES(?, '测试正片', '艺人A', ?, ?, ?, ?, ?, ?)""",
                (code, magnet, dest, staging, status, now, now),
            )
            tid = cur.lastrowid
            conn.commit()
        return tid

    def test_suggest_ignore_heuristic_is_conservative(self):
        self.assertTrue(suggest_ignore_candidate("TX-100_sample.mp4", "TX-100_sample.mp4", 400_000_000, [1_000_000_000])[0])
        self.assertTrue(suggest_ignore_candidate("精彩预告片.mp4", "精彩预告片.mp4", 200_000_000, [1_000_000_000])[0])
        self.assertTrue(suggest_ignore_candidate("clip.mp4", "clip.mp4", 110 * 1024 * 1024, [1_200 * 1024 * 1024])[0])
        # Normal main videos should NOT be flagged
        self.assertFalse(suggest_ignore_candidate("TX-100.mp4", "TX-100.mp4", 1_200 * 1024 * 1024, [1_200 * 1024 * 1024])[0])
        # Short standalone film without much larger sibling should NOT be flagged
        self.assertFalse(suggest_ignore_candidate("short.mp4", "short.mp4", 120 * 1024 * 1024, [130 * 1024 * 1024])[0])

    def test_supplement_role_mapping(self):
        self.assertEqual(map_supplement_role_to_decision("alternative"), "alternative")
        self.assertEqual(map_supplement_role_to_decision("part"), "parts")
        self.assertEqual(map_supplement_role_to_decision("collection"), "collection")
        self.assertEqual(map_supplement_role_to_decision("defer"), "deferred")
        self.assertEqual(map_supplement_role_to_decision("ignore", ignore_kind="duplicate"), "duplicate")
        self.assertEqual(map_supplement_role_to_decision("ignore", ignore_kind="unrelated"), "unrelated")
        with self.assertRaises(ValueError):
            map_supplement_role_to_decision("main")

    def test_get_attribution_is_strictly_readonly_and_aggregates_leftovers(self):
        vid = self._insert_video(code="TX-200", mdc_status="success", in_emby=1)
        self._insert_task(code="TX-200", staging="/115/staging/TX-200", dest="/115/watch/艺人A/[TX-200] 测试正片")
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO collection_candidates(video_id, video_code, candidate_path, name, size, state, first_seen_at, last_seen_at, updated_at)
                   VALUES(?, 'TX-200', 'TX-200_sample.mp4', 'TX-200_sample.mp4', ?, 'pending_review', ?, ?, ?),
                         (?, 'TX-200', 'TX-200_bonus.mp4', 'TX-200_bonus.mp4', ?, 'pending_review', ?, ?, ?)""",
                (vid, 110 * 1024 * 1024, now, now, now, vid, 900 * 1024 * 1024, now, now, now),
            )
            conn.commit()

        # Verify GET never calls CD2 RPC methods
        with patch("app.cd2_client.CD2Client.inspect_main_video_candidates", side_effect=AssertionError("no CD2 RPC on GET")):
            res = self.client.get("/api/videos/TX-200/attribution")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(len(body["roles"]), len(UNIFIED_ROLES))
        self.assertEqual(body["default_section"], "shared_and_leftovers")
        self.assertEqual(body["counts"]["shared_and_leftovers"], 2)
        self.assertEqual(body["counts"]["suggested_ignore"], 1)
        cands = body["sections"]["shared_and_leftovers"]["candidates"]
        sample = next(c for c in cands if c["name"] == "TX-200_sample.mp4")
        bonus = next(c for c in cands if c["name"] == "TX-200_bonus.mp4")
        self.assertTrue(sample["suggested_ignore"])
        self.assertFalse(bonus["suggested_ignore"])

        # Batch ignore selected candidates explicitly
        apply_res = self.client.post(
            "/api/videos/TX-200/attribution/apply",
            json={
                "operation": "leftover_ignore",
                "ignore_items": [
                    {"source_code": "TX-200", "resource_id": 0, "candidate_id": sample["id"]},
                ],
            },
        )
        self.assertEqual(apply_res.status_code, 200, apply_res.text)
        self.assertEqual(apply_res.json()["ignored_count"], 1)

        # Re-read workspace: ignored candidate disappears, remaining stays
        after = self.client.get("/api/videos/TX-200/attribution").json()
        self.assertEqual(after["counts"]["shared_and_leftovers"], 1)
        self.assertEqual(after["sections"]["shared_and_leftovers"]["candidates"][0]["name"], "TX-200_bonus.mp4")

    def test_collection_resolve_enforces_revision_guard(self):
        self._insert_video(code="TX-300", mdc_status="collection_review")
        tid = self._insert_task(code="TX-300", staging="/115/staging/TX-300", dest="/115/watch/艺人A/[TX-300] 测试正片")
        from app.source_resources import collection_review_snapshot

        with db.get_db() as conn:
            state = collection_review_snapshot(conn, "TX-300")
            rev = "a" * 64
            snap = {
                "success": True,
                "code": "TX-300",
                "title": "测试正片",
                "source_folder": "/115/staging/TX-300",
                "target_folder": "/115/watch/艺人A/[TX-300] 测试正片",
                "collection_folder": "/115/col/艺人A/[TX-300] 测试正片",
                "candidate_count": 2,
                "candidates": [
                    {"path": "a.mp4", "name": "a.mp4", "size": 900_000_000},
                    {"path": "b.mp4", "name": "b.mp4", "size": 800_000_000},
                ],
                "resources": [],
                "source_revision": state["source_revision"],
                "review_revision": rev,
                "resources_ready": True,
                "needs_refresh": False,
                "resource_warnings": [],
            }
            now = datetime.now().isoformat()
            conn.execute(
                """INSERT INTO collection_review_snapshots(video_code, task_id, source_revision, snapshot_json, updated_at)
                   VALUES('TX-300', ?, ?, ?, ?)""",
                (tid, state["source_revision"], json.dumps(snap, ensure_ascii=False), now),
            )
            conn.commit()

        # Stale revision rejected with 409
        bad = self.client.post(
            "/api/videos/TX-300/attribution/apply",
            json={
                "operation": "collection_resolve",
                "role": "main",
                "review_revision": "b" * 64,
                "candidate_path": "a.mp4",
            },
        )
        self.assertEqual(bad.status_code, 409)

        # Exact revision succeeds and queues resolve_collection_main_video
        ok = self.client.post(
            "/api/videos/TX-300/attribution/apply",
            json={
                "operation": "collection_resolve",
                "role": "main",
                "review_revision": rev,
                "candidate_path": "a.mp4",
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["queued"])


if __name__ == "__main__":
    unittest.main()
