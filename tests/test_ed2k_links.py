"""Download-link validation and CD2 submission without any remote service."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import database as db
from app.cd2_client import CD2Client


HASH = "0123456789abcdef0123456789abcdef"
LINK = f"ed2k://|file|测试 影片.mp4|12345|{HASH}|/"
MAGNET = "magnet:?xt=urn:btih:" + "A" * 40


class DownloadLinkTests(unittest.TestCase):
    def test_canonical_link_preserves_unicode_filename_and_source_hints(self):
        raw = f"ED2K://|FILE|测试 影片.mp4|00012345|{HASH}|h=ABC|p=DEF:GHI|s=http://example.test/file|/|sources@20261016,127.0.0.1:4662|/"
        expected = raw.replace("ED2K://|FILE|", "ed2k://|file|").replace("00012345", "12345").replace(HASH, HASH.upper())
        self.assertEqual(CD2Client.normalize_download_link(raw), expected)
        self.assertEqual(CD2Client.normalize_download_link(" " + LINK + " "), LINK.replace(HASH, HASH.upper()))

    def test_identity_ignores_names_case_padding_and_hints_but_not_hash_or_size(self):
        renamed = f"ED2K://|file|renamed%20video.mkv|00012345|{HASH.upper()}|h=ABC|/"
        identity = CD2Client.magnet_identity(LINK)
        self.assertTrue(identity)
        self.assertEqual(identity, CD2Client.magnet_identity(renamed))
        self.assertNotEqual(identity, CD2Client.magnet_identity(LINK.replace("|12345|", "|12346|")))
        self.assertNotEqual(identity, CD2Client.magnet_identity(LINK.replace(HASH, "F" * 32)))
        self.assertNotEqual(identity, CD2Client.magnet_identity(MAGNET))

    @staticmethod
    def malformed_links():
        return [
            "", None, 42, "https://example.test/file", LINK.replace("file|", "server|"),
            LINK.replace("测试 影片.mp4", ""), LINK.replace("测试 影片.mp4", "%20"),
            LINK.replace("|12345|", "|0|"), LINK.replace("|12345|", "|0000|"),
            LINK.replace("|12345|", "|-1|"), LINK.replace("|12345|", "|+1|"),
            LINK.replace("|12345|", "|1.5|"), LINK.replace("|12345|", "|１２３|"),
            LINK.replace(HASH, "A" * 31), LINK.replace(HASH, "G" * 32),
            LINK[:-1], LINK[:-2], LINK + "extra", LINK + "|/", LINK + "|sources,|/",
            LINK.replace("|/", "|h=|/"), LINK.replace("|/", "|incomplete|/"),
            LINK.replace("|/", "||/"), LINK + "|sources,127.0.0.1:4662",
            LINK + LINK, LINK + "\n" + LINK, LINK + MAGNET,
            LINK.replace("测试 影片.mp4", "bad\x00.mp4"),
            LINK.replace("测试 影片.mp4", "bad\x7f.mp4"),
            LINK.replace("测试 影片.mp4", "bad\x85.mp4"),
            LINK.replace("测试 影片.mp4", "bad%0Aname.mp4"),
            LINK.replace("测试 影片.mp4", "bad%00name.mp4"),
            "\n" + LINK,
            LINK.replace("测试 影片.mp4", "x" * 4096),
        ]

    def test_malformed_link_is_rejected_in_full(self):
        for raw in self.malformed_links():
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                CD2Client.normalize_download_link(raw)

    def test_invalid_ed2k_has_no_duplicate_identity(self):
        for raw in self.malformed_links():
            if isinstance(raw, str) and raw.strip().lower().startswith("ed2k:"):
                with self.subTest(raw=raw):
                    self.assertEqual(CD2Client.magnet_identity(raw), "")

    def test_strict_magnet_validator_keeps_existing_btih_normalization(self):
        raw = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=sample"
        self.assertEqual(CD2Client.normalize_download_link(raw),
                         "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567")
        self.assertEqual(CD2Client.normalize_magnet_for_cd2("magnet:?xt=urn:btih:sample"),
                         ("magnet:?xt=urn:btih:sample", False))
        for invalid in ("magnet:?xt=urn:btih:sample", MAGNET + LINK,
                        MAGNET + "\n", MAGNET + "&dn=bad%0Aname"):
            with self.subTest(raw=invalid), self.assertRaises(ValueError):
                CD2Client.normalize_download_link(invalid)

    def test_magnet_display_name_spaces_preserve_exact_btih_only(self):
        for suffix in ('&dn=测试 作品 高清', '&dn=测试%20作品+高清'):
            self.assertEqual(CD2Client.normalize_download_link(MAGNET + suffix), MAGNET)
        for invalid in (MAGNET.replace('btih:', 'btih: '), MAGNET + ' more',
                        MAGNET + '&tr=http://tracker.test/bad path', MAGNET + '&dn=bad\tname',
                        MAGNET + '&dn=bad%0Aname', MAGNET + '&dn=first magnet:?xt=urn:btih:' + 'B'*40,
                        MAGNET + '&dn=bad\u00a0name'):
            with self.subTest(raw=invalid), self.assertRaises(ValueError):
                CD2Client.normalize_download_link(invalid)

    def test_long_source_tracker_list_is_bounded_and_keeps_exact_btih(self):
        tracked = MAGNET + '&dn=source' + '&tr=https%3A%2F%2Ftracker.test%2Fannounce' * 220
        self.assertGreater(len(tracked), 4096)
        self.assertLess(len(tracked), 16384)
        self.assertEqual(CD2Client.normalize_download_link(tracked), MAGNET)
        for invalid in (tracked + MAGNET, tracked + '&dn=bad%0Aname',
                        MAGNET + '&dn=' + 'x'*16384):
            with self.subTest(raw=invalid), self.assertRaises(ValueError):
                CD2Client.normalize_download_link(invalid)

    def test_error_redaction_hides_ed2k_filenames_with_spaces_and_preserves_status(self):
        message = f"Rejected {LINK} code: 10004 错误的链接"
        _code, details = CD2Client._rpc_error_info(RuntimeError(message))
        self.assertIn("10004", details)
        self.assertIn("ed2k:[已隐藏]", details)
        self.assertNotIn("测试", details)
        self.assertNotIn(HASH, details)
        user_message = CD2Client._rpc_user_message(RuntimeError(message))
        self.assertIn("支持该链接类型", user_message)
        self.assertNotIn("测试", user_message)
        _code, truncated = CD2Client._rpc_error_info(RuntimeError(LINK[:-2]))
        self.assertNotIn("影片", truncated)
        self.assertNotIn(HASH, truncated)
        quoted_name = LINK.replace("测试 影片.mp4", "Alice's \"private\" movie.mp4")
        _code, quoted_details = CD2Client._rpc_error_info(RuntimeError(f'"{quoted_name}" code: 10004'))
        self.assertIn("10004", quoted_details)
        self.assertNotIn("private", quoted_details)
        self.assertNotIn(HASH, quoted_details)


class ED2KSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        db.update_settings({"cd2_staging_folder": "/115/staging/{code}",
                            "cd2_dest_folder": "/115/library/{actor}",
                            "scheduler_enabled": "true", "mdcng_enabled": "true",
                            "mdcng_auto_trigger": "true"})

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def test_invalid_ed2k_never_accesses_remote_service(self):
        with patch.object(CD2Client, "_get_grpc_client") as remote:
            for raw in DownloadLinkTests.malformed_links() + [
                MAGNET + LINK, MAGNET + "%65d2k://|file|second|1|" + HASH + "|/",
                MAGNET + "\n", MAGNET + "&dn=bad%0Aname", MAGNET + MAGNET,
            ]:
                with self.subTest(raw=raw):
                    result = CD2Client().add_offline_task(raw, code="qa-ed2k")
                    self.assertFalse(result["success"])
                    self.assertTrue(result["submission_rejected"])
            remote.assert_not_called()

    def test_same_code_pending_reservation_submits_normalized_ed2k_to_staging_without_nfo(self):
        remote = Mock()
        remote.AddOfflineFiles.return_value = SimpleNamespace(success=True, resultFilePaths=[])
        raw = LINK.replace("ed2k", "ED2K").replace("|12345|", "|00012345|")
        with db.get_db() as conn:
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('qa-ed2k',?,'pending')", (raw,))
        with patch.object(CD2Client, "_get_grpc_client", return_value=remote), \
             patch.object(CD2Client, "ensure_folder_exists") as ensure, \
             patch.object(CD2Client, "inject_movie_nfo") as nfo:
            result = CD2Client().add_offline_task(raw, code="qa-ed2k", actor="Test")
        self.assertTrue(result["success"], result)
        request = remote.AddOfflineFiles.call_args.args[0]
        self.assertEqual(request.urls, CD2Client.normalize_download_link(LINK))
        self.assertEqual(request.toFolder, "/115/staging/qa-ed2k")
        ensure.assert_called_once_with(remote, "/115/staging/qa-ed2k")
        nfo.assert_not_called()

    def test_cross_code_protected_ed2k_is_blocked_despite_renaming_before_rpc(self):
        renamed = LINK.replace("测试 影片.mp4", "other%20name.mkv").replace(HASH, HASH.upper())
        with patch.object(CD2Client, "_get_grpc_client") as remote:
            for status in ("pending", "queued", "running", "success", "superseded"):
                with self.subTest(status=status):
                    with db.get_db() as conn:
                        conn.execute("DELETE FROM download_tasks")
                        conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('other',?,?)", (renamed, status))
                    result = CD2Client().add_offline_task(LINK, code="qa-ed2k")
                    self.assertFalse(result["success"])
                    self.assertTrue(result["shared_resource"])
                    self.assertTrue(result["submission_rejected"])
            remote.assert_not_called()

    def test_cd2_rejection_response_is_redacted_and_reports_link_type_support(self):
        remote = Mock()
        remote.AddOfflineFiles.return_value = SimpleNamespace(
            success=False, errorMessage=f"{LINK} code: 10004 错误的链接")
        with patch.object(CD2Client, "_get_grpc_client", return_value=remote), \
             patch.object(CD2Client, "ensure_folder_exists"):
            result = CD2Client().add_offline_task(LINK, code="qa-ed2k")
        self.assertFalse(result["success"])
        self.assertTrue(result["submission_rejected"])
        self.assertIn("10004", result["error"])
        self.assertIn("支持该链接类型", result["error"])
        self.assertNotIn("影片", result["error"])
        with db.get_db() as conn:
            events = " ".join(row[0] for row in conn.execute("SELECT message FROM system_logs"))
        self.assertNotIn(HASH, events)
        self.assertNotIn("测试 影片", events)
