"""Phase 4 regression tests: versioned schema migrations, dependency decoupling, and pure helpers."""
import ast
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch
import warnings
from zoneinfo import ZoneInfo

from app import clock, coordination, database as db, jobs, media_rules, schema
from app.cd2_client import CD2Client


def _app_import_graph() -> dict[str, set[str]]:
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    modules = sorted(p.stem for p in app_dir.glob("*.py"))
    edges = {m: set() for m in modules}
    for path in sorted(app_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        mod = path.stem
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("app."):
                        target = alias.name.split(".")[1]
                        if target in edges and target != mod:
                            edges[mod].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.module and node.module.startswith("app."):
                    target = node.module.split(".")[1]
                    if target in edges and target != mod:
                        edges[mod].add(target)
                elif node.module == "app":
                    for alias in node.names:
                        if alias.name in edges and alias.name != mod:
                            edges[mod].add(alias.name)
                elif node.level == 1:
                    if node.module:
                        target = node.module.split(".")[0]
                        if target in edges and target != mod:
                            edges[mod].add(target)
                    else:
                        for alias in node.names:
                            if alias.name in edges and alias.name != mod:
                                edges[mod].add(alias.name)
    return edges


class Phase4ArchitectureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "phase4.db")

    def tearDown(self):
        db.DB_PATH = self.old_db
        self.tmp.cleanup()

    def test_schema_migrations_apply_once_and_skip_on_reboot(self):
        db.init_db()
        with db.get_db() as conn:
            # Empty DB: only non-video migration (4) is stamped; video backfills wait for rows.
            applied_empty = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
            self.assertEqual(applied_empty, {4})
            conn.execute(
                """INSERT INTO videos (code, title, detail_url, actor_name, category, magnet)
                   VALUES ('mig01', '某艺人88部作品合集', 'https://example.test/mig01/',
                           '测试艺人', '测试厂牌', 'magnet:?xt=urn:btih:1111111111111111111111111111111111111111&amp;dn=Pack')"""
            )
            conn.execute("INSERT OR IGNORE INTO system_settings(key, value) VALUES ('mdcng_ssh_host', 'legacy')")
        db.init_db()
        with db.get_db() as conn:
            applied_all = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
            self.assertEqual(applied_all, {1, 2, 3, 4})
            video = conn.execute("SELECT media_type, collection_count, magnet FROM videos WHERE code='mig01'").fetchone()
            self.assertEqual(video["media_type"], "collection")
            self.assertEqual(video["collection_count"], 88)
            self.assertNotIn("&amp;", video["magnet"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM video_source_links").fetchone()[0], 1)

        # Subsequent init_db() must NOT re-run already-applied data backfills.
        with patch.object(
            schema, "SCHEMA_MIGRATIONS",
            tuple(
                (v, name, (lambda _conn: (_ for _ in ()).throw(AssertionError(f"migration {v} re-ran"))), req)
                for v, name, _fn, req in schema.SCHEMA_MIGRATIONS
            ),
        ):
            db.init_db()

    def test_import_graph_eliminates_database_jobs_and_lock_cycles(self):
        edges = _app_import_graph()

        # Leaf modules have zero internal app dependencies.
        for leaf in ("coordination", "clock", "media_rules"):
            self.assertEqual(edges[leaf], set(), f"{leaf} should be a pure leaf module")

        # database.py has zero reverse imports into upper business modules.
        forbidden_db_targets = {
            "collection_resources", "ngi_pipeline", "notifications",
            "resource_replacement", "scheduler", "source_resources",
            "source_review", "supplement_publication", "api", "jobs",
        }
        self.assertEqual(edges["database"] & forbidden_db_targets, set())

        # jobs.py no longer imports app.api or forms cycles with replacement/publication.
        self.assertNotIn("api", edges["jobs"])
        self.assertNotIn("jobs", edges["resource_replacement"])
        self.assertNotIn("jobs", edges["supplement_publication"])

        # No cross-module scheduler._bridge_lock or scheduler wakeup reverse imports.
        self.assertNotIn("scheduler", edges["resource_replacement"])
        self.assertNotIn("scheduler", edges["supplement_publication"])
        self.assertNotIn("scheduler", edges["mdc_bridge"])
        self.assertNotIn("scheduler", edges["mdc_publish_gate"])

        # Pure rule consumers no longer depend on CD2Client.
        self.assertNotIn("cd2_client", edges["intake_projection"])
        self.assertNotIn("cd2_client", edges["collection_resources"])

        # Mutual 2-cycles dropped from 22 (baseline) to <= 7.
        mutual = [
            (a, b) for a in sorted(edges) for b in sorted(edges[a])
            if a < b and a in edges[b]
        ]
        self.assertLessEqual(len(mutual), 7, f"Unexpected mutual cycles: {mutual}")

    def test_locks_and_publish_slot_busy_are_shared_via_coordination(self):
        from app import scheduler
        self.assertIs(scheduler._bridge_lock, coordination.BRIDGE_LOCK)
        self.assertIs(jobs._PROCESS_LOCK, coordination.PROCESS_LOCK)
        self.assertIs(jobs.PublishSlotBusy, coordination.PublishSlotBusy)

        busy = coordination.PublishSlotBusy({"reason": "cooldown", "remaining_seconds": 20})
        self.assertEqual(busy.reason, "cooldown")
        self.assertEqual(busy.delay_seconds, 21)

    def test_job_handler_registry_covers_core_jobs_and_rejects_unknown(self):
        required = {
            "push_video", "verify_mdc_result", "organize_video", "mdc_fallback",
            "organize_all", "emby_refresh", "emby_sync", "publish_supplement",
            "push_source_supplements", "check_source_page", "recheck_source_resources",
            "push_source_resources", "refresh_source_resources",
            "resolve_collection_main_video", "resolve_collection_parts",
            "archive_detected_collection", "publish_assigned_collection_main",
            "publish_assigned_collection_parts", "repair_mdc_code_only",
            "refresh_all_actors", "backfill_actor", "reconcile_subscriptions",
            "reconcile_actor", "scan_actor", "sync_actor", "sync_subscriptions",
        }
        self.assertTrue(required.issubset(set(jobs.JOB_HANDLERS)))
        with self.assertRaises(ValueError):
            jobs.execute_background_job("nonexistent_job_type", {})

    def test_media_rules_and_clock_helpers(self):
        magnet = "magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&dn=Test%20Clip"
        self.assertEqual(media_rules.magnet_identity(magnet), CD2Client.magnet_identity(magnet))
        self.assertEqual(media_rules.normalize_download_link(magnet), CD2Client.normalize_download_link(magnet))
        self.assertEqual(media_rules.mdc_safe_stem("md0123"), CD2Client._mdc_safe_stem("md0123"))
        self.assertEqual(media_rules.part_letter(27), CD2Client._part_letter(27))
        self.assertEqual(media_rules.format_part_suffix("-cd{part}", 2), CD2Client._format_part_suffix("-cd{part}", 2))

        tz = ZoneInfo("Asia/Shanghai")
        naive = clock.parse_iso("2026-12-06T12:00:00", tz=tz)
        utc = clock.parse_iso("2026-12-06T04:00:00Z", tz=tz)
        self.assertIsNotNone(naive)
        self.assertEqual(naive, utc)
        self.assertIsNone(clock.parse_iso("not-a-date"))

    def test_split_routers_preserve_routes_and_clean_openapi(self):
        from app.api import app
        app.openapi_schema = None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            schema_doc = app.openapi()
        paths = set(schema_doc.get("paths") or {})
        for expected in (
            "/healthz",
            "/api/version",
            "/api/notifications",
            "/api/tasks",
            "/api/jobs",
            "/api/logs",
            "/api/emby/status",
            "/api/mcp/info",
            "/api/videos/{code}/source-resources",
            "/api/videos/{code}/supplement-publications",
            "/api/videos/{code}/attribution",
        ):
            self.assertIn(expected, paths)

        dup_warnings = [w for w in caught if "Duplicate Operation ID" in str(w.message)]
        self.assertEqual(dup_warnings, [])


if __name__ == "__main__":
    unittest.main()
