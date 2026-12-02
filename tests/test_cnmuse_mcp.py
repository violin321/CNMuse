"""Offline MCP/API integration against temporary data; never runs the scheduler."""
import asyncio
import gzip
from functools import wraps
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session

from app import database as db
from app.api import app
from app.jobs import PartialJobError, execute_background_job
from app.security import clear_login_rate_limits
from cnmuse_mcp import CNMuseClient, Settings, create_server, render_result


def protocol_session(test):
    @wraps(test)
    async def run(self):
        # AnyIO cancel scopes must enter and exit within the same asyncio task.
        async with create_connected_server_and_client_session(self.server._mcp_server) as session:
            self.session = session
            await test(self)
    return run


class MCPIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = patch.object(db, "DB_PATH", str(Path(self.tmp.name) / "fixture.db"))
        self.path.start()
        self.addCleanup(self.path.stop)
        self.env = patch.dict(os.environ, {
            "CNMUSE_USERNAME": "mcp-test", "CNMUSE_PASSWORD": "fixture-password-for-login",
            "CNMUSE_COOKIE_SECURE": "false", "CNMUSE_TRUST_PROXY_HEADERS": "false",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        clear_login_rate_limits()
        self.addCleanup(clear_login_rate_limits)
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) "
                         "VALUES(1,'测试甲','https://example.test/tag/a',1,'all')")
            conn.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date,canonical_actor_id) "
                         "VALUES(2,'甲的别名','https://example.test/tag/b',1,'all',1)")
            for code, mdc, emby in [("TEST-001", "pending", 0), ("TEST-002", "metadata_conflict", 1),
                                     ("TEST-003", "success", 1)]:
                conn.execute("""INSERT INTO videos(code,title,actor_name,detail_url,magnet,
                    download_status,mdc_status,in_emby,media_type) VALUES(?,?,?,?,?,'success',?,?,'movie')""",
                             (code, "作品 " + code, "测试甲", "https://example.test/" + code,
                              "magnet:?xt=urn:btih:" + code[-1] * 40, mdc, emby))
        self.settings = Settings(username="mcp-test", password="fixture-password-for-login", enable_scan=True)
        self.client = CNMuseClient(self.settings, transport=httpx.ASGITransport(app=app))
        self.addAsyncCleanup(self.client.close)
        self.server = create_server(self.settings, self.client)

    async def call(self, name, **arguments):
        # Run through the real protocol handlers, validation and serialization.
        result = await self.session.call_tool(name, arguments)
        self.assertFalse(result.isError, result.content)
        return result.structuredContent

    @protocol_session
    async def test_read_tools_authenticate_and_preserve_stage_without_writes(self):
        with db.get_db() as conn:
            before = conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0]
        actors = await self.call("cnmuse_search_actors", query="甲的别名")
        self.assertEqual(actors["items"][0]["id"], 1)
        summary = await self.call("cnmuse_get_intake_summary")
        self.assertEqual(summary["counts"]["metadata_conflict"], 1)
        work = await self.call("cnmuse_get_work_status", code="TEST-002")
        self.assertTrue(work["video"]["in_emby"])
        self.assertEqual(work["video"]["stage"], "metadata_conflict")
        self.assertIsNone(work["video"]["progress_percent"])
        self.assertNotIn("magnet:?", json.dumps(work))
        self.assertNotIn("example.test", json.dumps(work))
        waiting = await self.call("cnmuse_get_work_status", code="TEST-001")
        self.assertEqual(waiting["video"]["stage"], "awaiting_file")
        review = await self.call("cnmuse_list_review_pending")
        self.assertIn("TEST-002", [row["code"] for row in review["items"]])
        actor = await self.call("cnmuse_get_actor", actor_id=1)
        self.assertEqual(len(actor["actor"]["identity_sources"]), 2)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0], before)

    @protocol_session
    async def test_evaluation_reference_answers_match_fixed_data(self):
        actors = await self.call("cnmuse_search_actors", query="甲的别名")
        actor = await self.call("cnmuse_get_actor", actor_id=actors["items"][0]["id"])
        summary = await self.call("cnmuse_get_intake_summary")
        rows, page = [], 1
        while True:
            result = await self.call("cnmuse_list_works", scope="all", stage="all", actor="测试甲", page=page, limit=1)
            rows.extend(result["items"])
            if not result["has_more"]:
                break
            page = result["next_page"]
        conflict = await self.call("cnmuse_get_work_status", code="TEST-002")
        waiting = await self.call("cnmuse_get_work_status", code="TEST-001")
        done = next(row for row in rows if row["stage"] == "complete")
        actual = [conflict["video"]["code"], str(len(actor["actor"]["identity_sources"])),
                  waiting["video"]["stage"], done["code"], str(summary["counts"]["metadata_conflict"]),
                  str(actor["actor"]["id"]), str(len({row["code"] for row in rows})),
                  conflict["video"]["group"], str(waiting["video"]["in_emby"]),
                  "null" if waiting["video"]["progress_percent"] is None else "unexpected"]
        fixture = Path(__file__).parent / "fixtures/cnmuse_mcp_evaluation.xml"
        expected = [pair.findtext("answer") for pair in ET.parse(fixture).getroot()]
        self.assertEqual(actual, expected)

    @protocol_session
    async def test_pagination_and_scope(self):
        first = await self.call("cnmuse_list_works", scope="all", stage="all", limit=1)
        self.assertEqual(len(first["items"]), 1)
        self.assertTrue(first["has_more"])
        second = await self.call("cnmuse_list_works", scope="all", stage="all", limit=1, page=first["next_page"])
        self.assertNotEqual(first["items"][0]["code"], second["items"][0]["code"])

    @protocol_session
    async def test_scan_deduplicates_and_covers_confirmed_group(self):
        one = await self.call("cnmuse_scan_actor", actor_id=2, max_pages=2)
        two = await self.call("cnmuse_scan_actor", actor_id=1, max_pages=2)
        self.assertFalse(one["auto_push"])
        self.assertEqual(one["source_count"], 2)
        self.assertTrue(all(job["duplicate"] for job in two["jobs"]))
        profile = await self.call("cnmuse_get_actor", actor_id=1)
        self.assertEqual(len(profile["jobs"]), 2)
        job = await self.call("cnmuse_get_job", job_id=one["jobs"][0]["id"])
        self.assertEqual(job["job"]["status"], "queued")
        with db.get_db() as conn:
            rows = conn.execute("SELECT job_type,payload FROM background_jobs").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["job_type"] == "scan_actor" for row in rows))
        with patch("app.scraper.MadouScraper.fetch_actor_videos", return_value={"success": True}) as fetch:
            for row in rows:
                # Even injected flags cannot change the non-transfer task type.
                execute_background_job(row["job_type"], {**json.loads(row["payload"]), "manual": True})
            self.assertEqual(fetch.call_count, 2)
            for call in fetch.call_args_list:
                self.assertIs(call.kwargs["auto_push"], False)
        with patch("app.scraper.MadouScraper.fetch_actor_videos", return_value={
            "success": False, "partial": True, "failed_page_count": 1,
        }), self.assertRaises(PartialJobError):
            execute_background_job("scan_actor", {"name": "测试甲"})

    @protocol_session
    async def test_default_discovery_is_read_only_and_annotations_match(self):
        server = create_server(Settings(), self.client)
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            tools = (await session.list_tools()).tools
            self.assertEqual(len(tools), 7)
            self.assertNotIn("cnmuse_scan_actor", [tool.name for tool in tools])
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
            guide = await session.read_resource("cnmuse://guide")
            self.assertIn("持久化快照", guide.contents[0].text)
        scan = next(t for t in (await self.session.list_tools()).tools if t.name == "cnmuse_scan_actor")
        self.assertFalse(scan.annotations.readOnlyHint)
        self.assertFalse(scan.annotations.idempotentHint)

    @protocol_session
    async def test_validation_missing_records_and_auth_errors(self):
        for name, args in [("cnmuse_list_works", {"limit": 999}),
                           ("cnmuse_get_work_status", {"code": "../settings"}),
                           ("cnmuse_get_actor", {"actor_id": 999}),
                           ("cnmuse_get_work_status", {"code": "absent"})]:
            result = await self.session.call_tool(name, args)
            self.assertTrue(result.isError, (name, result))
        client = CNMuseClient(Settings(username="mcp-test", password="wrong-password"),
                              transport=httpx.ASGITransport(app=app))
        try:
            with self.assertRaisesRegex(ToolError, "登录失败"):
                await client.request("GET", "api/workbench")
        finally:
            await client.close()

    @protocol_session
    async def test_mcp_info_and_test_endpoints(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as unauth:
            self.assertEqual((await unauth.get("/api/mcp/info")).status_code, 401)
            self.assertEqual((await unauth.post("/api/mcp/test")).status_code, 401)

        info = await self.client.request("GET", "api/mcp/info")
        self.assertEqual(info["status"], "ready")
        self.assertEqual(info["tools_count"], 8)
        self.assertTrue(info["skill_installed"])
        self.assertIn("[mcp_servers.cnmuse]", info["codex_toml"])
        self.assertIn('"cnmuse":', info["claude_json"])

        test_result = await self.client.request("POST", "api/mcp/test")
        self.assertTrue(test_result["success"])
        self.assertTrue(test_result["connected"])
        self.assertTrue(test_result["mcp_installed"])
        self.assertTrue(test_result["script_exists"])
        self.assertTrue(test_result["skill_exists"])

    @protocol_session
    async def test_scan_endpoint_auth_and_payload_rejection(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            self.assertEqual((await client.post("/api/actors/1/scan", json={})).status_code, 401)
        await self.client.request("GET", "api/version")
        for body in ({"max_pages": 51}, {"max_pages": 2, "auto_push": True}):
            response = await self.client.http.post("api/actors/1/scan", json=body)
            self.assertEqual(response.status_code, 422)


class AdapterBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_gzip_reverse_proxy_response_is_decoded_once(self):
        def handler(request):
            return httpx.Response(200, content=gzip.compress(b'{"success":true}'),
                                  headers={"content-encoding": "gzip", "content-type": "application/json"})
        client = CNMuseClient(Settings(), transport=httpx.MockTransport(handler))
        try:
            self.assertEqual(await client.request("GET", "api/version"), {"success": True})
        finally:
            await client.close()

    async def test_timeout_does_not_replay_post_or_expose_credentials(self):
        calls = []
        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("private token should not escape", request=request)
        client = CNMuseClient(Settings(), transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(ToolError) as exc:
                await client.request("POST", "api/actors/1/scan", json={"max_pages": 1})
            self.assertNotIn("private token", str(exc.exception))
            self.assertEqual(len(calls), 1)
        finally:
            await client.close()

    async def test_remote_errors_and_job_payload_are_not_forwarded(self):
        async def handler(request):
            return httpx.Response(500, json={"detail": "private signed URL or token"})
        client = CNMuseClient(Settings(), transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(ToolError) as exc:
                await client.request("GET", "api/jobs/1")
            self.assertNotIn("signed", str(exc.exception))
        finally:
            await client.close()

    async def test_response_size_limit_preserves_valid_json_and_paging_warning(self):
        data = dict(items=[{"title": "字" * 2000} for _ in range(30)], page=2, limit=30,
                    total=60, next_page=None, has_more=False)
        result = render_result(data, "json")
        parsed = json.loads(result.content[0].text)
        self.assertTrue(parsed["truncated"])
        self.assertLess(len(result.content[0].text), 24000)
        self.assertIn("第 1 页", parsed["truncation_message"])

    async def test_stdio_initialize_and_tools_list_without_service_or_database(self):
        script = str(Path(__file__).resolve().parents[1] / "cnmuse_mcp.py")
        env = {"CNMUSE_MCP_ENABLE_SCAN": "false", "CNMUSE_MCP_BASE_URL": "http://127.0.0.1:1"}
        with tempfile.TemporaryDirectory() as cwd:
            params = StdioServerParameters(command=sys.executable, args=[script], env=env, cwd=cwd)
            async with asyncio.timeout(60):
                async with stdio_client(params) as streams:
                    async with ClientSession(*streams) as session:
                        result = await session.initialize()
                        self.assertIn("CNMuse", result.instructions)
                        self.assertEqual(len((await session.list_tools()).tools), 7)
            self.assertEqual(list(Path(cwd).iterdir()), [])


class SettingsTests(unittest.TestCase):
    def test_address_credentials_and_http_policy(self):
        for url in ("https://user:password@example.test", "https://example.test/?token=x",
                    "ftp://example.test", "http://192.0.2.1:8000", "https://example.test/#x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                Settings(base_url=url)
        Settings(base_url="http://192.0.2.1:8000", allow_http=True)
        Settings(base_url="https://example.test/cnmuse")
        with self.assertRaises(ValueError):
            Settings(username="incomplete")


if __name__ == "__main__":
    unittest.main()
