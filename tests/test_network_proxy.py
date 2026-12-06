"""Scoped outbound proxy routing; isolated SQLite and no real remote requests."""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from app import database as db
from app.scraper import MadouScraper
from app.notifier import Notifier


class ProxyFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "proxy.db")
        db.init_db()
        db.set_setting("request_delay", "0")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(setattr, db, "DB_PATH", self.original_path)


class NetworkProxyTests(ProxyFixture):
    def test_configured_proxy_wins_over_environment_on_actual_scraper_request(self):
        db.set_setting("proxy", "http://chosen-proxy.test:7890")
        scraper = MadouScraper()
        response = requests.Response()
        response.status_code = 200
        response._content = b"source page"
        with patch.dict(os.environ, {
            "HTTP_PROXY": "http://wrong-proxy.test:9999",
            "HTTPS_PROXY": "http://wrong-proxy.test:9999",
            "ALL_PROXY": "http://wrong-proxy.test:9999",
            "NO_PROXY": "",
        }), patch.object(scraper.session, "send", return_value=response) as send:
            self.assertEqual(scraper._get("https://madouqu.com/tags/"), "source page")
        self.assertEqual(send.call_args.kwargs["proxies"]["https"],
                         "http://chosen-proxy.test:7890")

    def test_telegram_post_uses_configured_proxy(self):
        db.set_setting("proxy", "http://chosen-proxy.test:7890")
        response = Mock(status_code=200)
        response.json.return_value = {"ok": True}
        with patch("app.notifier.requests.post", return_value=response) as post:
            Notifier._post_checked("https://api.telegram.org/botredacted/sendMessage",
                                   json_data={"chat_id": "test"}, channel="telegram")
        self.assertEqual(post.call_args.kwargs.get("proxies", {}).get("https"),
                         "http://chosen-proxy.test:7890")

class ProxySafetyTests(ProxyFixture):
    def test_clearing_proxy_does_not_leave_stale_session_route(self):
        db.set_setting("proxy", "http://old-proxy.test:7890")
        scraper = MadouScraper()
        db.set_setting("proxy", "")
        response = requests.Response()
        response.status_code = 200
        response._content = b"direct"
        with patch.dict(os.environ, {"HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "",
                                     "http_proxy": "", "https_proxy": "", "all_proxy": ""}), \
             patch.object(scraper.session, "send", return_value=response) as send:
            self.assertEqual(scraper._get("https://madouqu.com/tags/"), "direct")
        self.assertNotIn("old-proxy.test", str(send.call_args.kwargs["proxies"]))

    def test_socks_failure_never_falls_back_to_urllib_or_leaks_password(self):
        db.set_setting("proxy", "socks5h://user:topsecret@proxy.test:1080")
        scraper = MadouScraper()
        with patch.object(scraper.session, "get", side_effect=requests.exceptions.ProxyError(
            "cannot reach socks5h://user:topsecret@proxy.test:1080")), \
             patch("app.scraper.urllib.request.build_opener") as opener, \
             patch("app.scraper.log_event") as log:
            self.assertIsNone(scraper._get("https://madouqu.com/tags/"))
        opener.assert_not_called()
        self.assertNotIn("topsecret", str(log.call_args))
        self.assertIn("代理连接失败", str(log.call_args))

    def test_rest_tags_and_studios_use_proxy_per_request(self):
        db.set_setting("proxy", "socks5h://proxy.test:1080")
        scraper = MadouScraper()
        response = Mock(status_code=200, headers={"X-WP-Total": "0", "X-WP-TotalPages": "1"})
        response.json.return_value = []
        for method, args in ((scraper._fetch_actor_tags_rest, ("https://madouqu.com", "")),
                             (scraper._fetch_studios_rest, ("https://madouqu.com",))):
            with patch.object(scraper.session, "get", return_value=response) as get:
                method(*args)
            self.assertEqual(get.call_args.kwargs["proxies"]["https"], "socks5h://proxy.test:1080")

    def test_other_webhook_channels_are_not_rerouted(self):
        db.set_setting("proxy", "http://proxy.test:7890")
        response = Mock(status_code=200)
        response.json.return_value = {}
        with patch("app.notifier.requests.post", return_value=response) as post:
            Notifier._post_checked("http://lan-webhook.test/notify", channel="generic")
        self.assertNotIn("proxies", post.call_args.kwargs)

    def test_errno99_and_credentials_are_reported_safely(self):
        import errno
        from app.network_proxy import network_error_hint
        wrapped = requests.ConnectionError(OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"))
        self.assertIn("Errno 99", network_error_hint(wrapped))
        self.assertIn("不能据此认定", network_error_hint(wrapped))
        self.assertNotIn("topsecret", network_error_hint(requests.exceptions.ProxyError("http://u:topsecret@proxy.test")))

    def test_proxy_validation_and_secret_clear_semantics(self):
        from app.settings_validation import validate_settings_update
        db.set_setting("proxy", "http://user:topsecret@proxy.test:7890")
        public = db.get_public_settings()
        self.assertEqual(public["proxy"], "")
        self.assertTrue(public["proxy_configured"])
        current = db.get_all_settings()
        validate = lambda updates: validate_settings_update(current, updates, set(db.DEFAULT_SETTINGS), db.SECRET_SETTING_KEYS)
        self.assertEqual(validate({"proxy": ""})["proxy"], current["proxy"])
        self.assertEqual(validate({"proxy": None})["proxy"], "")
        self.assertEqual(validate({"proxy": " socks5h://proxy.test:1080/ "})["proxy"], "socks5h://proxy.test:1080")
        for invalid in ("proxy.test:7890", "ftp://proxy.test:12", "http://proxy.test:0",
                        "http://proxy.test:99999", "http://proxy.test:bad", "http://proxy.test/path",
                        "http://proxy.test?secret=yes", "http://proxy.test/#secret", "http://proxy. test"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate({"proxy": invalid})

    def test_cover_proxy_preserves_byte_limit_and_redirect_boundary(self):
        import io
        from PIL import Image
        from app.image_proxy import fetch_cover_as_jpeg, MAX_COVER_BYTES
        db.set_setting("proxy", "socks5h://proxy.test:1080")
        png = io.BytesIO()
        Image.new("RGB", (2, 2)).save(png, format="PNG")
        response = Mock(status_code=200, headers={"Content-Type": "image/png"})
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.raw.read.return_value = png.getvalue()
        with patch("app.image_proxy.requests.get", return_value=response) as get:
            result = fetch_cover_as_jpeg("https://madouqu.com/wp-content/uploads/test.png")
        self.assertTrue(result.startswith(b"\xff\xd8"))
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(get.call_args.kwargs["proxies"]["https"], "socks5h://proxy.test:1080")
        response.raw.read.assert_called_once_with(MAX_COVER_BYTES + 1, decode_content=True)
        response.status_code = 302
        with patch("app.image_proxy.requests.get", return_value=response), self.assertRaises(ValueError):
            fetch_cover_as_jpeg("https://madouqu.com/wp-content/uploads/test.png")

    def test_cover_redirect_only_accepts_same_file_on_image_cdn(self):
        import urllib.request
        from app.image_proxy import _CoverRedirect, _same_cover_cdn_move
        path = '/wp-content/uploads/2025/10/cover-001.webp'
        origin = 'https://madouqu.com' + path
        target = 'https://img.madouqu.com' + path
        handler = _CoverRedirect()
        request = urllib.request.Request(origin)
        self.assertEqual(handler.redirect_request(request, None, 301, '', {}, target).full_url, target)
        for bad in (target.replace('img.', 'other.'), target.replace('001', '002'),
                    target.replace('https:', 'http:'), target + '?file=1', target + '#image'):
            self.assertIsNone(handler.redirect_request(request, None, 301, '', {}, bad))
        self.assertFalse(_same_cover_cdn_move(target, 301, target))
        self.assertFalse(_same_cover_cdn_move(origin, 302, target))

    def test_connection_probe_ignores_environment_only_in_direct_mode(self):
        from app.network_proxy import test_source_connection
        for direct in (False, True):
            response = Mock(status_code=200)
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            session = requests.Session()
            with patch("app.network_proxy.requests.Session", return_value=session), \
                 patch.object(session, "get", return_value=response) as get:
                result = test_source_connection("https://madouqu.com", "http://proxy.test:7890", direct=direct)
            self.assertTrue(result["success"])
            self.assertEqual(session.trust_env, not direct)
            self.assertEqual(get.call_args.kwargs["proxies"], {} if direct else {"http": "http://proxy.test:7890", "https": "http://proxy.test:7890"})
            self.assertEqual(get.call_args.args[0], "https://madouqu.com/tags/")
            headers = get.call_args.kwargs["headers"]
            self.assertIn("text/html", headers.get("Accept", ""))
            self.assertIn("zh-CN", headers.get("Accept-Language", ""))

    def test_connection_probe_returns_bounded_safe_failure(self):
        from app.network_proxy import test_source_connection
        session = requests.Session()
        with patch("app.network_proxy.requests.Session", return_value=session), \
             patch.object(session, "get", side_effect=requests.exceptions.ProxyError("topsecret")):
            result = test_source_connection("https://madouqu.com", "http://u:topsecret@proxy.test:7890")
        self.assertFalse(result["success"])
        self.assertNotIn("topsecret", str(result))
        self.assertEqual(result["mode"], "proxy")

class ProxyAPITests(ProxyFixture):
    def setUp(self):
        super().setUp()
        import re
        from fastapi.testclient import TestClient
        from app.api import app
        from app.security import clear_login_rate_limits
        self.env = patch.dict(os.environ, {"CNMUSE_USERNAME": "tester", "CNMUSE_PASSWORD": "a-long-test-password"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        clear_login_rate_limits()
        page = self.client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        result = self.client.post("/login", data={"username": "tester", "password": "a-long-test-password", "csrf_token": csrf}, follow_redirects=False)
        self.assertEqual(result.status_code, 303)

    def test_probe_uses_saved_secret_but_does_not_persist_draft(self):
        db.set_setting("proxy", "http://u:topsecret@proxy.test:7890")
        original = db.get_all_settings()
        with patch("app.network_proxy.test_source_connection", return_value={"success": True}) as probe, \
             patch("app.api.start_scheduler") as start:
            response = self.client.post("/api/settings/test-network", json={"base_url": "https://draft.test", "proxy": ""})
        self.assertEqual(response.status_code, 200)
        probe.assert_called_once_with("https://draft.test", original["proxy"], direct=False)
        self.assertEqual(db.get_all_settings(), original)
        start.assert_not_called()
        self.assertNotIn("topsecret", response.text)

    def test_full_fresh_settings_can_save_preserve_and_clear_proxy(self):
        snapshot = db.get_public_settings()
        snapshot["request_delay"] = "1"
        snapshot["proxy"] = "http://u:topsecret@proxy.test:7890"
        with patch("app.api.start_scheduler"):
            first = self.client.post("/api/settings", json={"settings": snapshot})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(db.get_setting("proxy"), snapshot["proxy"])
            public = first.json()["settings"]
            self.assertEqual(public["proxy"], "")
            self.assertTrue(public["proxy_configured"])
            kept = self.client.post("/api/settings", json={"settings": public})
            self.assertEqual(kept.status_code, 200)
            self.assertEqual(db.get_setting("proxy"), snapshot["proxy"])
            public["proxy"] = None
            cleared = self.client.post("/api/settings", json={"settings": public})
            self.assertEqual(cleared.status_code, 200)
            self.assertEqual(db.get_setting("proxy"), "")
            self.assertFalse(cleared.json()["settings"]["proxy_configured"])

    def test_invalid_proxy_is_rejected_before_network(self):
        with patch("app.network_proxy.test_source_connection") as probe:
            response = self.client.post("/api/settings/test-network", json={"proxy": "http://proxy.test:bad"})
        self.assertEqual(response.status_code, 422)
        probe.assert_not_called()

    def test_unauthenticated_and_foreign_origin_probe_are_rejected(self):
        from fastapi.testclient import TestClient
        from app.api import app
        client = TestClient(app)
        self.addCleanup(client.close)
        with patch("app.network_proxy.test_source_connection") as probe:
            unauth = client.post("/api/settings/test-network", json={})
            foreign = self.client.post("/api/settings/test-network", json={}, headers={"Origin": "https://foreign.test"})
        self.assertIn(unauth.status_code, (401, 403))
        self.assertEqual(foreign.status_code, 403)
        probe.assert_not_called()


class LocalProxyTransportTests(ProxyFixture):
    def test_real_http_proxy_carries_rest_request_despite_bad_environment(self):
        import http.server
        import threading
        paths = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-WP-Total", "0")
                self.send_header("X-WP-TotalPages", "1")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        db.set_setting("proxy", f"http://127.0.0.1:{server.server_port}")
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
                                     "http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1",
                                     "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": "", "no_proxy": ""}):
            scraper = MadouScraper()
            self.addCleanup(scraper.session.close)
            result = scraper._fetch_actor_tags_rest("http://source-does-not-exist.invalid", "")
        self.assertEqual(result["reported_total"], 0)
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].startswith("http://source-does-not-exist.invalid/wp-json/wp/v2/tags?"))

    def test_real_socks5h_transport_preserves_remote_dns(self):
        import socketserver
        import threading
        destinations = []

        class SocksHandler(socketserver.BaseRequestHandler):
            def exact(self, size):
                data = b""
                while len(data) < size:
                    chunk = self.request.recv(size - len(data))
                    if not chunk:
                        raise ConnectionError("truncated SOCKS handshake")
                    data += chunk
                return data

            def handle(self):
                self.request.settimeout(3)
                greeting = self.exact(2)
                self.exact(greeting[1])
                self.request.sendall(b"\x05\x00")
                header = self.exact(4)
                if header[3] != 3:
                    raise AssertionError("socks5h must send a domain, not a locally resolved address")
                host = self.exact(self.exact(1)[0]).decode()
                port = int.from_bytes(self.exact(2), "big")
                destinations.append((host, port))
                self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")
                request = b""
                while b"\r\n\r\n" not in request:
                    request += self.exact(1)
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\nsocks page")

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SocksHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        db.set_setting("proxy", f"socks5h://127.0.0.1:{server.server_address[1]}")
        scraper = MadouScraper()
        self.addCleanup(scraper.session.close)
        self.assertEqual(scraper._get("http://dns-at-proxy.invalid/tags/", timeout=3), "socks page")
        self.assertEqual(destinations, [("dns-at-proxy.invalid", 80)])


if __name__ == "__main__":
    unittest.main()
