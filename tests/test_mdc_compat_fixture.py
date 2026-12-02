import importlib.util
from pathlib import Path
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from bs4 import BeautifulSoup


spec = importlib.util.spec_from_file_location("mdc_compat_fixture", Path(__file__).resolve().parents[1] / "scripts/mdc_compat_fixture.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class CompatibilityFixtureTests(unittest.TestCase):
    def test_synthetic_detail_contains_exact_legacy_nodes(self):
        soup = BeautifulSoup(fixture.detail_html("tx900001", "http://fixture:8080"), "html.parser")
        self.assertEqual(soup.select_one("div.cao_entry_header > header > h1").get_text(), "Synthetic Compatibility Fixture A")
        self.assertEqual(len(soup.select("div.entry-content.u-text-format.u-clearfix > p")), 4)
        self.assertEqual(soup.select_one("span.meta-category").get_text(), "Fixture Studio A")
        self.assertEqual(soup.select_one("time[datetime]")["datetime"], "2026-11-01T00:00:00+08:00")

    def test_fixture_cannot_fetch_external_or_unknown_work(self):
        server = fixture.FixtureServer(("127.0.0.1", 0), public_base="http://fixture:8080")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with self.assertRaises(HTTPError) as caught:
                urlopen(base + "/video/tx6091/", timeout=2)
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()
            with urlopen(base + "/?s=TX-900001", timeout=2) as response:
                text = response.read().decode()
            self.assertIn('href="http://fixture:8080/video/tx900001/"', text)
            self.assertNotIn("cao_entry_header", text)
            self.assertEqual([row["path"] for row in server.requests], ["/video/tx6091/", "/?s=TX-900001"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_generated_picture_is_png_with_declared_dimensions(self):
        import struct
        raw = fixture.test_png(90, 120)
        self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", raw[16:24]), (90, 120))
        self.assertNotEqual(fixture.test_png(color=(72, 110, 154)), fixture.test_png(color=(154, 110, 72)))


if __name__ == "__main__":
    unittest.main()
