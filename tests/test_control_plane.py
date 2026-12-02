"""Offline regression checks: isolated SQLite, mocked external services, no real pushes."""
import os
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import database as db
from app.api import app
from app.emby_client import EmbyClient
from app.image_proxy import fetch_cover_as_jpeg, canonical_cover_url
from app.mdc_bridge import MDCBridge
from app.mdc_publish_gate import mark_publish_started, try_acquire_publish_slot
from app.notifier import Notifier
from app.security import clear_login_rate_limits


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        # API settings writes must never start real timers in an offline fixture.
        scheduler_patch = patch("app.api.start_scheduler")
        scheduler_patch.start()
        self.addCleanup(scheduler_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        self.client = TestClient(app)
        self.env = patch.dict(os.environ, {
            "CNMUSE_USERNAME": "tester", "CNMUSE_PASSWORD": "a-long-test-password",
            "CNMUSE_WEBHOOK_TOKEN": "a-private-webhook-token",
        })
        self.env.start()
        clear_login_rate_limits()

    def login(self, client=None, username="tester", password="a-long-test-password"):
        client = client or self.client
        page = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        response = client.post("/login", data={
            "username": username, "password": password, "csrf_token": csrf, "next": "/",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        return client

    def tearDown(self):
        self.env.stop()
        self.client.close()
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def add_video(self, code="tx9999", mdc_status="none", in_emby=0):
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos (code,title,detail_url,mdc_status,in_emby) VALUES (?,?,?,?,?)",
                         (code, "测试片", f"https://example.test/video/{code}/", mdc_status, in_emby))
            conn.commit()

    def test_html_assets_are_versioned_with_current_release(self):
        login_html = self.client.get("/login").text
        self.assertIn(f"/static/login.css?v={app.version}", login_html)
        self.assertIn(f"/static/login.js?v={app.version}", login_html)
        self.assertNotIn("{{ASSET_VERSION}}", login_html)

        self.login()
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(f"/static/app.css?v={app.version}", home.text)
        self.assertIn(f"/static/app.js?v={app.version}", home.text)
        self.assertNotIn("{{ASSET_VERSION}}", home.text)
        self.assertEqual(home.headers["cache-control"], "no-cache, no-store, must-revalidate")

    def test_version_metadata_is_authenticated_and_consistent(self):
        self.assertEqual(self.client.get("/api/version").status_code, 401)
        self.login()
        response = self.client.get("/api/version")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["name"], "CNMuse")
        self.assertEqual(payload["version"], app.version)
        self.assertTrue(payload["channel"])
        self.assertTrue(payload["build"])

    def test_manual_video_status_correction_is_consistent_and_audited(self):
        self.add_video(code="txstatus", mdc_status="none", in_emby=0)
        self.login()

        response = self.client.patch(
            "/api/videos/txstatus/status",
            json={"pipeline_state": "in_emby", "note": "人工确认已入库"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["pipeline_state"], "in_emby")
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT download_status, mdc_status, in_emby FROM videos WHERE code = 'txstatus'"
            ).fetchone()
            log = conn.execute(
                "SELECT message FROM system_logs WHERE message LIKE '%txstatus%' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(dict(video), {
            "download_status": "success", "mdc_status": "success", "in_emby": 1,
        })
        self.assertIn("手动修正影片状态", log["message"])
        self.assertIn("人工确认已入库", log["message"])

        response = self.client.patch(
            "/api/videos/txstatus/status",
            json={"pipeline_state": "transfer_failed"},
        )
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT download_status, mdc_status, in_emby FROM videos WHERE code = 'txstatus'"
            ).fetchone()
        self.assertEqual(dict(video), {
            "download_status": "failed", "mdc_status": "none", "in_emby": 0,
        })

    def test_scheduler_status_exposes_last_completed_runs(self):
        self.login()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO background_jobs
                   (job_type, payload, status, dedupe_key, attempts, max_attempts,
                    created_at, updated_at, started_at, finished_at)
                   VALUES ('sync_subscriptions', '{}', 'success', 'sync_subscriptions', 1, 1,
                           '2026-09-20T08:00:00', '2026-09-20T08:01:00',
                           '2026-09-20T08:00:10', '2026-09-20T08:01:00')"""
            )
            conn.commit()
        payload = self.client.get("/api/stats").json()
        last_run = payload["scheduler"]["last_runs"]["job_sync_subscriptions"]
        self.assertEqual(last_run["status"], "success")
        self.assertEqual(last_run["finished_at"], "2026-09-20T08:01:00")

    def test_browser_login_session_and_logout(self):
        anonymous_home = self.client.get("/", follow_redirects=False)
        self.assertEqual(anonymous_home.status_code, 303)
        self.assertTrue(anonymous_home.headers["location"].startswith("/login"))
        self.assertEqual(self.client.get("/login").status_code, 200)

        login_html = self.client.get("/login").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        rejected = self.client.post("/login", data={
            "username": "tester", "password": "wrong-password", "next": "/", "csrf_token": csrf,
        }, follow_redirects=False)
        self.assertEqual(rejected.status_code, 303)
        self.assertIn("error=credentials", rejected.headers["location"])

        browser = TestClient(app)
        login_html = browser.get("/login").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        accepted = browser.post("/login", data={
            "username": "tester", "password": "a-long-test-password", "next": "/api/stats", "csrf_token": csrf,
        }, follow_redirects=False)
        self.assertEqual(accepted.status_code, 303)
        self.assertEqual(accepted.headers["location"], "/api/stats")
        self.assertIn("cnmuse_session=", accepted.headers["set-cookie"])
        self.assertIn("HttpOnly", accepted.headers["set-cookie"])
        self.assertEqual(browser.get("/api/settings").status_code, 200)

        browser.cookies.set("cnmuse_session", "v1.9999999999.invalid")
        self.assertEqual(browser.get("/api/settings").status_code, 401)
        browser.cookies.clear()
        login_html = browser.get("/login").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        browser.post("/login", data={
            "username": "tester", "password": "a-long-test-password", "next": "/", "csrf_token": csrf,
        }, follow_redirects=False)
        signed_out = browser.post("/logout", follow_redirects=False)
        self.assertEqual(signed_out.status_code, 303)
        self.assertEqual(signed_out.headers["location"], "/login")
        self.assertEqual(browser.get("/api/settings").status_code, 401)
        browser.close()

    def test_account_credentials_are_hashed_and_rotate_all_sessions(self):
        browser = TestClient(app)
        login_html = browser.get("/login").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        accepted = browser.post("/login", data={
            "username": "tester", "password": "a-long-test-password", "next": "/", "csrf_token": csrf,
        }, follow_redirects=False)
        self.assertEqual(accepted.status_code, 303)
        account = browser.get("/api/account").json()
        self.assertEqual(account["username"], "tester")
        self.assertEqual(account["credential_source"], "environment")

        rejected = browser.post("/api/account/credentials", json={
            "current_password": "wrong-current-password",
            "new_username": "new-admin",
            "new_password": "a-new-password-that-is-long",
            "confirm_password": "a-new-password-that-is-long",
        })
        self.assertEqual(rejected.status_code, 403)

        updated = browser.post("/api/account/credentials", json={
            "current_password": "a-long-test-password",
            "new_username": "new-admin",
            "new_password": "a-new-password-that-is-long",
            "confirm_password": "a-new-password-that-is-long",
        })
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(updated.json()["reauthenticate"])
        with db.get_db() as conn:
            stored = conn.execute("SELECT username,password_hash,session_version FROM auth_credentials WHERE id=1").fetchone()
        self.assertEqual(stored["username"], "new-admin")
        self.assertTrue(stored["password_hash"].startswith("pbkdf2_sha256$"))
        self.assertNotIn("a-new-password-that-is-long", stored["password_hash"])
        self.assertEqual(stored["session_version"], 1)

        self.assertEqual(browser.get("/api/settings").status_code, 401)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.assertEqual(
            self.client.get("/api/settings", auth=("new-admin", "a-new-password-that-is-long")).status_code,
            401,
        )
        self.login(self.client, "new-admin", "a-new-password-that-is-long")
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        browser.close()

    def test_login_rejects_unsafe_next_and_missing_form_token(self):
        login_html = self.client.get("/login").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_html).group(1)
        response = self.client.post("/login", data={
            "username": "tester", "password": "a-long-test-password", "next": "//attacker.example", "csrf_token": csrf,
        }, follow_redirects=False)
        self.assertEqual(response.headers["location"], "/")
        browser = TestClient(app)
        denied = browser.post("/login", data={
            "username": "tester", "password": "a-long-test-password",
        }, headers={"Origin": "https://attacker.example"}, follow_redirects=False)
        self.assertEqual(denied.status_code, 303)
        self.assertIn("error=expired", denied.headers["location"])
        browser.close()

    def test_control_auth_and_settings_secret_redaction(self):
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.login()
        self.assertEqual(self.client.post("/api/actors/refresh-all",
            headers={"Origin": "https://attacker.example"}).status_code, 403)
        with patch.dict(os.environ, {"CNMUSE_USERNAME": "", "CNMUSE_PASSWORD": ""}):
            self.assertEqual(self.client.get("/api/settings").status_code, 503)
        db.set_setting("telegram_bot_token", "secret-token")
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["telegram_bot_token"], "")
        self.assertTrue(response.json()["telegram_bot_token_configured"])
        response = self.client.post("/api/settings",
                                    json={"settings": {**response.json(), "request_delay": "2.0", "mdcng_ssh_password": "must-ignore"}})
        self.assertEqual(response.status_code, 422)
        response = self.client.post("/api/settings", json={"settings": {"request_delay": "2.0"}})
        self.assertTrue(response.json()["success"])
        self.assertEqual(db.get_setting("telegram_bot_token"), "secret-token")
        self.assertEqual(db.get_setting("mdcng_ssh_password", ""), "")

    def test_webhook_requires_token_known_video_and_explicit_status(self):
        self.add_video()
        self.assertEqual(self.client.post("/api/webhook/mdcng", json={"code": "tx9999", "status": "success"}).status_code, 401)
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        self.assertEqual(self.client.post("/api/webhook/mdcng", headers=headers, json={"code": "tx9999"}).status_code, 422)
        self.assertEqual(self.client.post("/api/webhook/mdcng", headers=headers, json={"code": "tx0000", "status": "success"}).status_code, 404)
        with patch.object(Notifier, "send_notification", return_value={"success": True}) as notify:
            response = self.client.post("/api/webhook/mdcng", headers=headers, json={"code": "TX-9999", "status": "success"})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json().get("duplicate", False))
            self.assertTrue(self.client.post("/api/webhook/mdcng", headers=headers,
                                             json={"code": "tx9999", "status": "success"}).json()["duplicate"])
            failure = self.client.post("/api/webhook/mdcng", headers=headers,
                                      json={"code": "tx9999", "status": "failed"})
            self.assertFalse(failure.json()["duplicate"])
            notify.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], "failed")

    def test_awaiting_file_stats_and_filter_use_pipeline_state(self):
        self.add_video(code="tx1001", mdc_status="pending")
        self.add_video(code="tx1002", mdc_status="ready_for_mdc")
        self.add_video(code="tx1003", mdc_status="success")
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='success' WHERE code IN ('tx1001','tx1002','tx1003')")
            conn.execute(
                """INSERT INTO download_tasks
                   (video_code, video_title, magnet, status, created_at, updated_at)
                   VALUES ('tx1001', '测试片', 'magnet:?xt=urn:btih:test', 'success',
                           '2026-09-19T10:00:00', '2026-09-19T10:00:00')"""
            )
            conn.commit()

        self.login()
        stats = self.client.get("/api/stats")
        self.assertEqual(stats.status_code, 200)
        self.assertEqual(stats.json()["awaiting_file_videos"], 1)
        self.assertEqual(stats.json()["oldest_awaiting_file_at"], "2026-09-19T10:00:00")

        response = self.client.get("/api/videos?pipeline_status=awaiting_file")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["pipeline_status"], "awaiting_file")
        self.assertEqual(payload["videos"][0]["code"], "tx1001")
        self.assertEqual(payload["videos"][0]["cd2_submitted_at"], "2026-09-19T10:00:00")

    def test_subscription_pending_tracks_every_unfinished_stage_with_date_scope(self):
        with db.get_db() as conn:
            conn.executemany(
                """INSERT INTO actors
                   (name, tag_url, is_subscribed, subscription_start_date)
                   VALUES (?, ?, ?, ?)""",
                [
                    ("边界艺人", "https://example.test/tag/boundary", 1, "2026-09-10"),
                    ("全历史艺人", "https://example.test/tag/all", 1, "all"),
                    ("未关注艺人", "https://example.test/tag/off", 0, None),
                ],
            )
            actor_ids = {
                row["name"]: row["id"]
                for row in conn.execute("SELECT id, name FROM actors").fetchall()
            }

            videos = [
                ("tx2000", "范围前", "2026-09-09", "pending", "none", 0),
                ("tx2001", "边界当天", "2026-09-10", "pending", "none", 0),
                ("tx2002", "转存失败", "2026-09-11", "failed", "none", 0),
                ("tx2003", "多艺人全历史命中", "2026-09-09", "success", "pending", 0),
                ("tx2004", "待刮削", "2026-09-12", "success", "ready_for_mdc", 0),
                ("tx2005", "刮削失败", "2026-09-13", "success", "failed", 0),
                ("tx2006", "待 Emby", "2026-09-14", "success", "success", 0),
                ("tx2007", "待核验", "2026-09-15", "success", "unexpected", 0),
                ("tx2008", "已入库", "2026-09-16", "success", "success", 1),
                ("tx2009", "发布日期缺失", None, "pending", "none", 0),
            ]
            video_ids = {}
            for code, title, publish_time, download_status, mdc_status, in_emby in videos:
                cursor = conn.execute(
                    """INSERT INTO videos
                       (code, title, detail_url, publish_time, download_status, mdc_status, in_emby)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (code, title, f"https://example.test/video/{code}/", publish_time,
                     download_status, mdc_status, in_emby),
                )
                video_ids[code] = cursor.lastrowid

            for code in ("tx2000", "tx2001", "tx2002", "tx2003", "tx2004", "tx2005", "tx2006", "tx2007", "tx2008", "tx2009"):
                conn.execute(
                    "INSERT INTO video_actors(video_id, actor_id, is_primary) VALUES (?, ?, 1)",
                    (video_ids[code], actor_ids["边界艺人"]),
                )
            # tx2003 is outside the dated actor's range, but a second subscribed
            # actor covers all history. This verifies multi-actor ownership.
            conn.execute(
                "INSERT INTO video_actors(video_id, actor_id, is_primary) VALUES (?, ?, 0)",
                (video_ids["tx2003"], actor_ids["全历史艺人"]),
            )
            conn.commit()

        self.login()
        stats = self.client.get("/api/stats")
        self.assertEqual(stats.status_code, 200)
        payload = stats.json()
        self.assertEqual(payload["subscription_pending_videos"], 8)
        self.assertEqual(payload["subscription_pending_actor_count"], 2)
        self.assertEqual(payload["subscription_pending_not_submitted"], 3)
        self.assertEqual(payload["subscription_pending_awaiting_transfer"], 2)
        self.assertEqual(payload["subscription_pending_transfer_failed"], 1)
        self.assertEqual(payload["subscription_pending_awaiting_file"], 1)
        self.assertEqual(payload["subscription_pending_awaiting_mdc"], 1)
        self.assertEqual(payload["subscription_pending_mdc_failed"], 1)
        self.assertEqual(payload["subscription_pending_awaiting_emby"], 1)
        self.assertEqual(payload["subscription_pending_review"], 1)
        self.assertEqual(payload["subscription_pending_unknown_publish_time"], 1)
        self.assertEqual(payload["oldest_subscription_pending_publish_time"], "2026-09-09")

        response = self.client.get("/api/videos?pipeline_status=subscription_pending&limit=100")
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["total"], 8)
        self.assertEqual(result["pipeline_status"], "subscription_pending")
        for stage in (
            'awaiting_transfer', 'transfer_failed', 'awaiting_file', 'awaiting_mdc',
            'mdc_failed', 'awaiting_emby', 'review',
        ):
            stage_result = self.client.get(
                '/api/videos', params={'pipeline_status': 'subscription_pending', 'subscription_stage': stage}
            )
            self.assertEqual(stage_result.status_code, 200)
            stage_videos = stage_result.json()['videos']
            self.assertTrue(stage_videos)
            self.assertTrue(all(v['subscription_stage'] == stage and v['subscription_expected'] and not v['in_emby'] for v in stage_videos))
        for stage in (
            'awaiting_transfer', 'transfer_failed', 'awaiting_file', 'awaiting_mdc',
            'mdc_failed', 'awaiting_emby', 'review',
        ):
            self.assertEqual(
                self.client.get('/api/videos', params={
                    'pipeline_status': 'subscription_pending', 'subscription_stage': stage,
                }).json()['total'],
                payload['subscription_pending_' + stage],
            )
        by_code = {video["code"]: video for video in result["videos"]}
        self.assertNotIn("tx2000", by_code)
        self.assertNotIn("tx2008", by_code)
        self.assertEqual(by_code["tx2001"]["subscription_stage"], "awaiting_transfer")
        self.assertEqual(by_code["tx2002"]["subscription_stage"], "transfer_failed")
        self.assertEqual(by_code["tx2003"]["subscription_stage"], "awaiting_file")
        self.assertEqual(by_code["tx2004"]["subscription_stage"], "awaiting_mdc")
        self.assertEqual(by_code["tx2005"]["subscription_stage"], "mdc_failed")
        self.assertEqual(by_code["tx2006"]["subscription_stage"], "awaiting_emby")
        self.assertEqual(by_code["tx2007"]["subscription_stage"], "review")
        self.assertEqual(by_code["tx2009"]["subscription_stage"], "awaiting_transfer")
        self.assertEqual(
            by_code["tx2003"]["subscription_actors"],
            [{"name": "全历史艺人", "start_date": "all"}],
        )

    def test_mdcng_webhook_releases_matching_publish_gate_owner(self):
        self.add_video(mdc_status="pending")
        self.assertTrue(try_acquire_publish_slot("tx9999")["acquired"])
        self.assertTrue(mark_publish_started("tx9999"))

        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}):
            response = self.client.post(
                "/api/webhook/mdcng",
                headers=headers,
                json={"code": "TX-9999", "status": "success"},
            )

        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            gate = conn.execute(
                "SELECT owner_code, last_published_at FROM mdc_publish_gate WHERE id = 1"
            ).fetchone()
            status = conn.execute(
                "SELECT mdc_status FROM videos WHERE code = 'tx9999'"
            ).fetchone()[0]
        self.assertIsNone(gate["owner_code"])
        self.assertIsNotNone(gate["last_published_at"])
        self.assertEqual(status, "verification_pending")

    def test_short_mdc_code_review_saves_safe_manual_mapping_without_guessing(self):
        self.add_video("m70", mdc_status="failed")
        with db.get_db() as conn:
            conn.execute(
                "UPDATE videos SET download_status='success', detail_url=? WHERE code='m70'",
                ("https://madouqu.com/video/m70/",),
            )
            conn.commit()

        self.login()
        response = self.client.post(
            "/api/videos/m70/mdc-short-code-review",
            json={"parser_code": "M-070", "note": "M70 详情页映射"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("不要只用解析番号自动搜索", response.json()["handoff_text"])
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT code, mdc_parser_code, mdc_override_url, mdc_status FROM videos WHERE code='m70'"
            ).fetchone()
        self.assertEqual(row["code"], "m70")
        self.assertEqual(row["mdc_parser_code"], "M-070")
        self.assertEqual(row["mdc_override_url"], "https://madouqu.com/video/m70/")
        self.assertEqual(row["mdc_status"], "failed")

        waiting = self.client.post(
            "/api/videos/m70/mdc-short-code-review",
            json={
                "parser_code": "M-070",
                "override_url": "https://madouqu.com/video/m70/",
                "mark_waiting": True,
            },
        )
        self.assertEqual(waiting.status_code, 200)
        with db.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT mdc_status FROM videos WHERE code='m70'").fetchone()[0],
                "ready_for_mdc",
            )

    def test_short_mdc_code_review_rejects_unsafe_inputs(self):
        self.add_video("m70", mdc_status="failed")
        with db.get_db() as conn:
            conn.execute(
                "UPDATE videos SET download_status='success', detail_url=? WHERE code='m70'",
                ("https://madouqu.com/video/m70/",),
            )
            conn.commit()
        self.login()

        invalid_code = self.client.post(
            "/api/videos/m70/mdc-short-code-review",
            json={"parser_code": "M070", "override_url": "https://madouqu.com/video/m70/"},
        )
        self.assertEqual(invalid_code.status_code, 422)
        invalid_url = self.client.post(
            "/api/videos/m70/mdc-short-code-review",
            json={"parser_code": "M-070", "override_url": "https://example.test/search?q=m70"},
        )
        self.assertEqual(invalid_url.status_code, 422)

    def test_mdcng_short_parser_alias_callback_matches_original_code(self):
        self.add_video("m70", mdc_status="pending")
        with db.get_db() as conn:
            conn.execute(
                """UPDATE videos
                   SET download_status='success', detail_url=?, mdc_parser_code=?, mdc_override_url=?
                   WHERE code='m70'""",
                (
                    "https://madouqu.com/video/m70/",
                    "M-070",
                    "https://madouqu.com/video/m70/",
                ),
            )
            conn.commit()

        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}):
            response = self.client.post(
                "/api/webhook/mdcng",
                headers=headers,
                json={
                    "number": "M-070",
                    "status": "success",
                    "metadata": {
                        "num": "M-070",
                        "website": "https://madouqu.com/video/m70/",
                    },
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["verified"])
        with db.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT mdc_status FROM videos WHERE code='m70'").fetchone()[0],
                "success",
            )

    def test_mdcng_short_parser_alias_requires_unique_detail_url(self):
        self.add_video("m70", mdc_status="pending")
        self.add_video("m071", mdc_status="pending")
        with db.get_db() as conn:
            conn.executemany(
                """UPDATE videos
                   SET download_status='success', mdc_parser_code=?, mdc_override_url=?
                   WHERE code=?""",
                [
                    ("M-070", "https://madouqu.com/video/m70/", "m70"),
                    ("M-070", "https://madouqu.com/video/m071/", "m071"),
                ],
            )
            conn.commit()

        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        ambiguous = self.client.post(
            "/api/webhook/mdcng",
            headers=headers,
            json={"number": "M-070", "status": "failed"},
        )
        self.assertEqual(ambiguous.status_code, 409)
        with db.get_db() as conn:
            statuses = dict(conn.execute("SELECT code, mdc_status FROM videos ORDER BY code"))
        self.assertEqual(statuses, {"m70": "pending", "m071": "pending"})

        unique = self.client.post(
            "/api/webhook/mdcng",
            headers=headers,
            json={
                "number": "M-070",
                "status": "failed",
                "website": "https://madouqu.com/video/m071/",
            },
        )
        self.assertEqual(unique.status_code, 200)
        with db.get_db() as conn:
            statuses = dict(conn.execute("SELECT code, mdc_status FROM videos ORDER BY code"))
        self.assertEqual(statuses, {"m70": "pending", "m071": "failed"})

    def test_mdcng_short_bracketed_failure_is_recorded_without_cleanup(self):
        self.add_video("tx27", mdc_status="pending")
        self.assertTrue(try_acquire_publish_slot("tx27")["acquired"])
        mark_publish_started("tx27")
        response = self.client.post("/api/webhook/mdcng", headers={
            "X-CNMuse-Webhook-Token": "a-private-webhook-token",
        }, params={"number": "[TX27] 测试标题", "event": "failed"})
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx27'").fetchone()[0], "failed")
            self.assertIsNone(conn.execute("SELECT owner_code FROM mdc_publish_gate WHERE id=1").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='mdc_fallback'").fetchone()[0], 0)

    def test_mdcng_conflicting_source_and_metadata_never_acknowledge_other_video(self):
        self.add_video("jdsy-561", mdc_status="pending")
        self.add_video("jdsy-461", mdc_status="pending")
        self.assertTrue(try_acquire_publish_slot("jdsy-561")["acquired"])
        response = self.client.post("/api/webhook/mdcng", headers={
            "X-CNMuse-Webhook-Token": "a-private-webhook-token",
        }, json={"number": "JDSY-461", "event": "finished", "source_path": "/watch/[jdsy-561] 测试.mp4"})
        self.assertEqual(response.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT owner_code FROM mdc_publish_gate WHERE id=1").fetchone()[0], "jdsy-561")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM videos WHERE mdc_status='pending'").fetchone()[0], 2)

    def test_mdcng_path_only_single_digit_code_and_parts_are_not_truncated(self):
        self.add_video("tx1", mdc_status="pending")
        self.add_video("jdsy-280-2", mdc_status="pending")
        db.set_setting("mdcng_fallback_clean", "false")
        for code in ("tx1", "jdsy-280-2"):
            with self.subTest(code=code):
                response = self.client.post("/api/webhook/mdcng", headers={
                    "X-CNMuse-Webhook-Token": "a-private-webhook-token",
                }, json={"source_path": f"/watch/[{code}] 测试.mp4", "event": "failed"})
                self.assertEqual(response.status_code, 200)
                with db.get_db() as conn:
                    self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code=?", (code,)).fetchone()[0], "failed")

    def test_mdcng_incidental_code_in_title_is_not_an_identity(self):
        self.add_video("tx27")
        response = self.client.post("/api/webhook/mdcng", headers={
            "X-CNMuse-Webhook-Token": "a-private-webhook-token",
        }, json={"number": "其他作品也提到 tx27", "event": "failed"})
        self.assertEqual(response.status_code, 422)

    def test_mdcng_native_body_can_use_url_number_and_finished_event(self):
        self.add_video()
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}) as notify:
            response = self.client.post(
                "/api/webhook/mdcng?number=TX-9999&event=finished",
                headers=headers,
                json={"event": "finished", "data": {"title": "MDC-NG 默认测试标题"}},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertTrue(response.json()["verification_pending"])
        notify.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0],
                "verification_pending",
            )
            self.assertEqual(
                conn.execute("SELECT job_type FROM background_jobs WHERE dedupe_key='verify_mdc:tx9999'").fetchone()[0],
                "verify_mdc_result",
            )

    def test_mdcng_explicit_matching_metadata_can_close_protection(self):
        self.add_video(mdc_status="pending")
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}) as notify:
            response = self.client.post(
                "/api/webhook/mdcng",
                headers=headers,
                json={"code": "TX-9999", "status": "success",
                      "metadata": {"num": "TX-9999", "title": "测试片"}},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("verified"))
        notify.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], "success")

    def test_mdcng_matching_callback_waits_for_output_when_integrated(self):
        self.add_video(mdc_status="pending")
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.dict(os.environ, {
            "CNMUSE_MDC_TASK_DB": "/app/mdc_tasks/mdc_ng.db",
            "CNMUSE_MDC_NFO_ROOT": "/app/mdc_output",
            "CNMUSE_MDC_TARGET_PREFIX": "/CloudNAS/CloudDrive/媒体库/sex/madou",
        }), patch.object(Notifier, "send_notification", return_value={"success": True}) as notify:
            response = self.client.post("/api/webhook/mdcng", headers=headers, json={
                "code": "tx9999", "status": "success", "metadata": {"num": "tx9999"},
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["verification_pending"])
        notify.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], "verification_pending")

    def test_mdcng_conflicting_metadata_is_blocked(self):
        self.add_video(mdc_status="pending")
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}) as notify:
            response = self.client.post(
                "/api/webhook/mdcng",
                headers=headers,
                json={"code": "TX-9999", "status": "success",
                      "metadata": {"num": "TX-4938", "title": "错误作品"}},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("review_required"))
        notify.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], "metadata_conflict")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='emby_refresh'").fetchone()[0], 0)

    def test_mdcng_nested_native_payload_is_supported(self):
        self.add_video()
        headers = {"X-CNMuse-Webhook-Token": "a-private-webhook-token"}
        with patch.object(Notifier, "send_notification", return_value={"success": True}):
            response = self.client.post(
                "/api/webhook/mdcng",
                headers=headers,
                json={"event": "finished", "data": {"number": "TX-9999", "title": "测试片"}},
            )
        self.assertEqual(response.status_code, 200)

    def test_failed_fallback_does_not_mark_cleaned(self):
        self.add_video()
        with patch("app.cd2_client.CD2Client.clean_and_organize_folder", return_value={"success": False, "error": "not ready"}):
            response = self.client.post("/api/webhook/mdcng", headers={"X-CNMuse-Webhook-Token": "a-private-webhook-token"},
                                        json={"code": "tx9999", "status": "failed"})
        self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], "failed")

    def test_emby_pagination_and_stale_flag_reconciliation(self):
        self.add_video("tx1000", in_emby=1)
        self.add_video("tx2000", in_emby=0)
        db.set_setting("emby_api_key", "key")
        first = Mock(status_code=200)
        first.json.return_value = {"Items": [{"Id": str(i), "Name": "other"} for i in range(500)], "TotalRecordCount": 501}
        second = Mock(status_code=200)
        second.json.return_value = {"Items": [{"Id": "final", "Name": "tx2000"}], "TotalRecordCount": 501}
        with patch("app.emby_client.requests.get", side_effect=[first, second]) as get:
            result = EmbyClient().sync_all_library_items()
        self.assertTrue(result["success"])
        self.assertEqual(get.call_count, 2)
        with db.get_db() as conn:
            rows = conn.execute("SELECT code, in_emby FROM videos ORDER BY code").fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [("tx1000", 0), ("tx2000", 1)])

    def test_emby_reconcile_matches_unique_mdc_parser_alias(self):
        self.add_video("m70", in_emby=0)
        with db.get_db() as conn:
            conn.execute(
                "UPDATE videos SET mdc_parser_code=? WHERE code=?",
                ("M-070", "m70"),
            )
            conn.commit()
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {
            "Items": [{
                "Id": "emby-m70",
                "Name": "M-070 测试片",
                "OriginalTitle": "M-070 测试片",
                "Path": "/media/strm/sex/madou/演员/M-070/M-070.strm",
            }],
            "TotalRecordCount": 1,
        }
        with patch("app.emby_client.requests.get", return_value=response):
            result = EmbyClient().sync_all_library_items()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched_count"], 1)
        with db.get_db() as conn:
            self.assertEqual(
                tuple(conn.execute(
                    "SELECT in_emby, emby_item_id FROM videos WHERE code='m70'"
                ).fetchone()),
                (1, "emby-m70"),
            )

    def test_emby_reconcile_collapses_explicit_cd2_companion(self):
        self.add_video("xb4224", in_emby=0)
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {
            "Items": [
                {
                    "Id": "xb4224-main",
                    "Name": "XB-4224 好利来员工打烊后的调教时间",
                    "Path": "/media/珊迪/XB-4224/XB-4224.strm",
                },
                {
                    "Id": "xb4224-cd2",
                    "Name": "XB-4224 好利来员工打烊后的调教时间 CD2",
                    "Path": "/media/珊迪/XB-4224/XB-4224-cd2.strm",
                },
            ],
            "TotalRecordCount": 2,
        }
        with patch("app.emby_client.requests.get", return_value=response):
            result = EmbyClient().sync_all_library_items()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched_count"], 1)
        with db.get_db() as conn:
            self.assertEqual(
                tuple(conn.execute(
                    "SELECT in_emby, emby_item_id FROM videos WHERE code='xb4224'"
                ).fetchone()),
                (1, "xb4224-main"),
            )

    def test_emby_reconcile_rejects_shared_mdc_parser_alias(self):
        self.add_video("m70", in_emby=1)
        self.add_video("m071", in_emby=1)
        with db.get_db() as conn:
            conn.executemany(
                "UPDATE videos SET mdc_parser_code=? WHERE code=?",
                [("M-070", "m70"), ("M-070", "m071")],
            )
            conn.commit()
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {
            "Items": [{
                "Id": "ambiguous-m70",
                "Name": "M-070 测试片",
                "Path": "/media/strm/sex/madou/演员/M-070/M-070.strm",
            }],
            "TotalRecordCount": 1,
        }
        with patch("app.emby_client.requests.get", return_value=response):
            result = EmbyClient().sync_all_library_items()
        self.assertTrue(result["success"])
        self.assertEqual(result["matched_count"], 0)
        with db.get_db() as conn:
            self.assertEqual(
                [tuple(row) for row in conn.execute(
                    "SELECT code, in_emby, emby_item_id FROM videos ORDER BY code"
                )],
                [("m071", 0, None), ("m70", 0, None)],
            )

    def test_emby_single_lookup_requires_exact_identity(self):
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {"Items": [
            {"Id": "wrong", "Name": "TX-884", "Path": "/movies/TX-884/TX-884.strm"},
            {"Id": "right", "Name": "TX-88 标题", "Path": "/movies/TX-88/TX-88.strm"},
        ]}
        with patch("app.emby_client.requests.get", return_value=response):
            result = EmbyClient().check_item_in_library("TX-88")
        self.assertEqual(result["item_id"], "right")
        response.json.return_value = {"Items": response.json.return_value["Items"][:1]}
        with patch("app.emby_client.requests.get", return_value=response):
            self.assertEqual(EmbyClient().check_item_in_library("tx88"), {"in_library": False})

    def test_emby_conflicting_identity_does_not_match_either_code(self):
        self.add_video("tx88", in_emby=1)
        self.add_video("tx884", in_emby=1)
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {"Items": [{
            "Id": "ambiguous", "Name": "TX-88 标题", "Path": "/movies/TX-884/TX-884.strm",
        }], "TotalRecordCount": 1}
        with patch("app.emby_client.requests.get", return_value=response):
            self.assertEqual(EmbyClient().check_item_in_library("TX-88"), {"in_library": False})
        # The full reconcile must not assign this item to either code.
        with patch("app.emby_client.requests.get", return_value=response):
            result = EmbyClient().sync_all_library_items()
        self.assertTrue(result["success"])
        with db.get_db() as conn:
            self.assertEqual([tuple(r) for r in conn.execute(
                "SELECT code, in_emby FROM videos WHERE code IN ('tx88','tx884') ORDER BY code"
            )], [("tx88", 0), ("tx884", 0)])

    def test_emby_long_code_cannot_match_short_code(self):
        self.add_video("tx123456", in_emby=1)
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {"Items": [{
            "Id": "long", "Name": "TX-1234567", "Path": "/movies/TX-1234567/TX-1234567.strm",
        }], "TotalRecordCount": 1}
        with patch("app.emby_client.requests.get", return_value=response):
            self.assertTrue(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT in_emby FROM videos WHERE code='tx123456'").fetchone()[0], 0)

    def test_emby_numeric_prefix_does_not_claim_an_unprefixed_work(self):
        self.add_video("cm105", in_emby=0)
        self.add_video("91cm105", in_emby=0)
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {"Items": [{
            "Id": "cm", "Name": "91CM-105 标题", "Path": "/movies/91CM-105/91CM-105.strm",
        }], "TotalRecordCount": 1}
        with patch("app.emby_client.requests.get", return_value=response):
            self.assertTrue(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT in_emby FROM videos WHERE code='cm105'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT in_emby FROM videos WHERE code='91cm105'").fetchone()[0], 1)

    def test_emby_parts_and_title_tokens_do_not_hide_main_identity(self):
        self.add_video("tx1622", in_emby=0)
        self.add_video("tx667", in_emby=0)
        db.set_setting("emby_api_key", "key")
        response = Mock(status_code=200)
        response.json.return_value = {"Items": [
            {"Id": "part", "Name": "TX-1622 标题 cd1", "Path": "/movies/TX-1622/TX-1622-cd1.strm"},
            {"Id": "title", "Name": "TX-667 标题 A2", "Path": "/movies/TX-667/TX-667.strm"},
        ], "TotalRecordCount": 2}
        with patch("app.emby_client.requests.get", return_value=response):
            self.assertTrue(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT code, in_emby FROM videos ORDER BY code"
            )], [("tx1622", 1), ("tx667", 1)])

    def test_emby_failed_page_preserves_existing_status(self):
        self.add_video("tx1000", in_emby=1)
        db.set_setting("emby_api_key", "key")
        first = Mock(status_code=200)
        first.json.return_value = {"Items": [{"Id": str(i), "Name": "other"} for i in range(500)], "TotalRecordCount": 501}
        with patch("app.emby_client.requests.get", side_effect=[first, Mock(status_code=503)]):
            self.assertFalse(EmbyClient().sync_all_library_items()["success"])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT in_emby FROM videos").fetchone()[0], 1)

    def test_telegram_checks_reply_and_does_not_split_html_caption(self):
        db.update_settings({"webhook_enabled": "true", "webhook_type": "telegram",
                            "telegram_bot_token": "fake-token", "telegram_chat_id": "123"})
        success = Mock(status_code=200)
        success.json.return_value = {"ok": True}
        success.raise_for_status.return_value = None
        with patch("app.notifier.requests.post", return_value=success) as post:
            result = Notifier.send_notification("长消息", "正文", cover_url="https://example.test/cover.jpg",
                event_type="download_push", extra={"overview": "测试" * 800})
        self.assertTrue(result["success"])
        self.assertEqual(post.call_count, 2)
        caption = post.call_args_list[0].kwargs["json"]["caption"]
        self.assertEqual(caption.count("<b>"), caption.count("</b>"))
        self.assertNotIn("<blockquote>", caption)
        failure = Mock(status_code=200)
        failure.json.return_value = {"ok": False}
        failure.raise_for_status.return_value = None
        with patch("app.notifier.requests.post", return_value=failure):
            self.assertFalse(Notifier.send_test_notification()["success"])

    def test_telegram_uses_cached_cover_when_remote_fetch_fails(self):
        from app.cover_cache import cache_path, write_cached_cover
        db.update_settings({"webhook_enabled": "true", "webhook_type": "telegram",
                            "telegram_bot_token": "fake-token", "telegram_chat_id": "123"})
        cover_url = "https://legacy-cover.example/cover.png"
        covers_dir = os.path.join(self.temp.name, "covers")
        write_cached_cover(cache_path(covers_dir, cover_url), b"\xff\xd8cached-cover\xff\xd9")

        remote_failure = Mock(status_code=400)
        remote_failure.json.return_value = {
            "ok": False, "description": "Bad Request: failed to get HTTP URL content",
        }
        upload_success = Mock(status_code=200)
        upload_success.json.return_value = {"ok": True}
        upload_success.raise_for_status.return_value = None

        with patch.object(db, "DATA_DIR", self.temp.name), \
             patch("app.notifier.requests.post", side_effect=[remote_failure, upload_success]) as post:
            result = Notifier.send_notification(
                "缓存封面测试", "状态：成功", cover_url=cover_url, event_type="mdc_success",
                extra={"title": "缓存封面测试", "code": "tx9999"},
            )
        self.assertTrue(result["success"])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["photo"], cover_url)
        uploaded = post.call_args_list[1].kwargs
        self.assertEqual(uploaded["files"]["photo"][0], "cover.jpg")
        self.assertTrue(uploaded["files"]["photo"][1].startswith(b"\xff\xd8"))
        self.assertIsNone(uploaded["json"])

    def test_local_only_mode_and_query_only_webhook(self):
        self.add_video()
        with patch.dict(os.environ, {"CNMUSE_USERNAME": "", "CNMUSE_PASSWORD": ""}):
            local = TestClient(app, client=("127.0.0.1", 49999))
            self.assertEqual(local.get("/api/settings").status_code, 200)
            local.close()
        with patch.object(Notifier, "send_notification", return_value={"success": True}):
            response = self.client.post(
                "/api/webhook/mdcng?token=a-private-webhook-token&number=tx9999&status=success"
            )
        self.assertEqual(response.status_code, 200)

    def test_all_notification_channels_reject_http_failure(self):
        import requests
        db.set_setting("webhook_enabled", "true")
        configs = {
            "bark": {"bark_key": "fake"},
            "wecom": {"webhook_url": "https://example.test/webhook"},
            "telegram": {"telegram_bot_token": "fake", "telegram_chat_id": "123"},
            "feishu": {"feishu_webhook_url": "https://example.test/webhook"},
            "dingtalk": {"dingtalk_access_token": "https://example.test/webhook"},
            "serverchan": {"serverchan_sendkey": "fake"},
            "generic": {"webhook_url": "https://example.test/webhook"},
        }
        response = Mock(status_code=500)
        response.raise_for_status.side_effect = requests.HTTPError("simulated HTTP failure")
        for channel, config in configs.items():
            with self.subTest(channel=channel):
                db.update_settings({"webhook_type": channel, **config})
                with patch("app.notifier.requests.post", return_value=response):
                    self.assertFalse(Notifier.send_test_notification()["success"])

    def test_emby_reconcile_uses_configured_interval(self):
        from app.scheduler import start_scheduler
        db.update_settings({
            "scheduler_enabled": "true",
            "emby_enabled": "true",
            "emby_auto_sync": "true",
            "emby_api_key": "configured-key",
            "emby_server_url": "http://emby.test",
            "emby_sync_interval_minutes": "45",
        })
        scheduler = Mock()
        scheduler.running = True
        with patch("app.scheduler.get_scheduler", return_value=scheduler):
            start_scheduler()
        job_calls = {call.kwargs["id"]: call for call in scheduler.add_job.call_args_list}
        self.assertIn("job_emby_reconcile", job_calls)
        emby_call = job_calls["job_emby_reconcile"]
        self.assertEqual(emby_call.kwargs["trigger"].interval.total_seconds(), 45 * 60)
        self.assertEqual(emby_call.args[0].__name__, "job_sync_emby")

    def test_emby_disabled_removes_periodic_reconciliation(self):
        from app.scheduler import start_scheduler
        db.update_settings({
            "scheduler_enabled": "true",
            "emby_enabled": "false",
            "emby_auto_sync": "true",
            "emby_api_key": "configured-key",
            "emby_server_url": "http://emby.test",
        })
        scheduler = Mock()
        scheduler.running = True
        with patch("app.scheduler.get_scheduler", return_value=scheduler):
            start_scheduler()
        job_ids = {call.kwargs["id"] for call in scheduler.add_job.call_args_list}
        self.assertNotIn("job_emby_reconcile", job_ids)

    def test_subscribed_reconcile_uses_configured_interval(self):
        from app.scheduler import start_scheduler
        db.update_settings({"scheduler_enabled": "true", "subscription_reconcile_interval_hours": "36"})
        scheduler = Mock()
        scheduler.running = True
        with patch("app.scheduler.get_scheduler", return_value=scheduler):
            start_scheduler()
        job_calls = {call.kwargs["id"]: call for call in scheduler.add_job.call_args_list}
        reconcile = job_calls["job_reconcile_subscriptions"]
        self.assertEqual(reconcile.kwargs["trigger"].interval.total_seconds(), 36 * 3600)
        self.assertEqual(reconcile.args[0].__name__, "job_reconcile_subscriptions")

    def test_disabling_scheduler_removes_existing_jobs(self):
        from app.scheduler import start_scheduler
        db.set_setting("scheduler_enabled", "false")
        scheduler = Mock()
        with patch("app.scheduler.get_scheduler", return_value=scheduler):
            start_scheduler()
        scheduler.remove_all_jobs.assert_not_called()
        self.assertEqual({c.args[0] for c in scheduler.remove_job.call_args_list}, {
            "job_update_actors", "job_sync_subscriptions", "job_reconcile_subscriptions",
            "job_emby_reconcile", "job_mdc_auto_bridge", "job_xchina_screenshot_cache", "job_source_recheck",
        })
        self.assertEqual(scheduler.add_job.call_count, 1)
        self.assertEqual(scheduler.add_job.call_args.kwargs["id"], "job_background_worker")

    def test_legacy_cover_origin_rewrites_only_the_known_upload_path(self):
        legacy = "https://md.hm1225.cyou/wp-content/uploads/2023/09/picture.png"
        self.assertEqual(canonical_cover_url(legacy),
                         "https://madouqu.com/wp-content/uploads/2023/09/picture.png")
        self.assertEqual(canonical_cover_url("https://md.hm1225.cyou/other/picture.png"),
                         "https://md.hm1225.cyou/other/picture.png")
        with self.assertRaises(ValueError):
            canonical_cover_url("https://127.0.0.1/wp-content/uploads/secret.png")

    def test_cover_rejects_internal_url_before_network(self):
        with self.assertRaises(ValueError):
            fetch_cover_as_jpeg("http://127.0.0.1:8000/api/settings")
        with self.assertRaises(ValueError):
            fetch_cover_as_jpeg("https://madouqu.com@127.0.0.1/cover.jpg")

    def test_bridge_only_sets_ready_when_main_video_confirmed(self):
        self.add_video()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='success', mdc_status='pending' WHERE code='tx9999'")
            conn.commit()
        with patch("app.cd2_client.CD2Client.prepare_main_video_for_mdc",
                   return_value={"success": False, "status": "waiting"}) as prepare:
            MDCBridge().scan_and_auto_bridge()
        prepare.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos").fetchone()[0], "pending")


if __name__ == "__main__":
    unittest.main()
