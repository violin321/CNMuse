"""Phase 1 hygiene regressions: optional FlareSolverr setting, sidecar shim, CLI lock, OpenAPI warnings."""
import fcntl
import os
import tempfile
import unittest
import warnings
from pathlib import Path

from app import database as db
from app.settings_validation import validate_settings_update


class Phase1HygieneTests(unittest.TestCase):
    def test_flaresolverr_url_is_optional_and_validated(self):
        allowed = set(db.DEFAULT_SETTINGS.keys())
        base = dict(db.DEFAULT_SETTINGS)
        cleared = validate_settings_update(base, {"flaresolverr_url": ""}, allowed, db.SECRET_SETTING_KEYS)
        self.assertEqual(cleared["flaresolverr_url"], "")
        saved = validate_settings_update(
            base,
            {"flaresolverr_url": "http://flaresolverr:8191/v1/"},
            allowed,
            db.SECRET_SETTING_KEYS,
        )
        self.assertEqual(saved["flaresolverr_url"], "http://flaresolverr:8191/v1")
        with self.assertRaises(ValueError):
            validate_settings_update(
                base,
                {"flaresolverr_url": "http://user:pass@flaresolverr:8191/v1"},
                allowed,
                db.SECRET_SETTING_KEYS,
            )

    def test_ngi_gateway_moved_to_sidecars_with_compat_shim(self):
        from app import ngi_gateway as shim
        from sidecars import ngi_gateway as canonical

        self.assertIs(shim.GatewayServer, canonical.GatewayServer)
        self.assertIs(shim.main, canonical.main)

    def test_run_cli_respects_worker_lock(self):
        import run as run_cli

        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = str(Path(tmp) / "cnmuse.db")
            try:
                lock_path = Path(tmp) / ".cnmuse-worker.lock"
                with open(lock_path, "a+b") as held:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        with self.assertRaises(RuntimeError):
                            with run_cli._exclusive_worker_lock():
                                pass
                    finally:
                        fcntl.flock(held, fcntl.LOCK_UN)
                with run_cli._exclusive_worker_lock():
                    self.assertTrue(lock_path.exists())
            finally:
                db.DB_PATH = old_path

    def test_retired_xchina_job_cannot_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = str(Path(tmp) / "cnmuse.db")
            try:
                db.init_db()
                job = db.enqueue_background_job("xchina_screenshot", {"actor_id": 1})
                claimed = db.claim_background_job()
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["id"], job["id"])
                db.finish_background_job(job["id"], False, error="old failure")
                with self.assertRaisesRegex(ValueError, "已停用"):
                    db.retry_background_job(job["id"])
            finally:
                db.DB_PATH = old_path

    def test_openapi_schema_has_no_duplicate_operation_id_warnings(self):
        from app.api import app

        app.openapi_schema = None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            app.openapi()
        dup_warnings = [w for w in caught if "Duplicate Operation ID" in str(w.message)]
        self.assertEqual(dup_warnings, [])


if __name__ == "__main__":
    unittest.main()
