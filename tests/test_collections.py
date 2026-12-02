"""Collection-page regression checks: no real CD2 writes or site requests."""
import os
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import database as db
from app.api import (
    CollectionCandidateAssignModel, CollectionCandidatePublishModel,
    CollectionReviewArchiveModel, CollectionReviewResolveModel, PushDownloadModel, VideoBatchModel,
    archive_detected_collection, assign_collection_leftovers, batch_delete_videos, batch_organize_videos,
    batch_push_videos, get_collection_review, get_collection_leftovers, get_shared_resource, get_stats,
    list_videos, preview_collection_candidate, publish_assigned_collection_leftovers,
    push_video_download, refresh_collection_review, resolve_collection_review, sync_emby,
)
from app.cd2_client import CD2Client
from app.media_classification import classify_media_title
from app.notifier import Notifier
from app.jobs import execute_background_job, process_one_background_job
from app.scraper import MadouScraper
from app.source_parser import PARSER_VERSION


class CollectionWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "test.db")
        db.init_db()
        db.set_setting("base_url", "https://example.test")

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def add_actor(self, name="合集艺人", start="all"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO actors (name, tag_url, is_subscribed, subscription_start_date)
                   VALUES (?, ?, 1, ?)""",
                (name, f"https://example.test/video/tag/{name}/", start),
            )

    def add_collection(self, code="xb969", title="合集艺人121部大合集第四弹"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, publish_time, magnet,
                    media_type, collection_count, download_status, mdc_status, in_emby)
                   VALUES (?, ?, ?, '合集艺人', '2026-09-18', ?,
                           'collection', 121, 'pending', 'none', 0)""",
                (code, title, f"https://example.test/video/{code}/", "magnet:?xt=urn:btih:collection"),
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code = ?", (code,)).fetchone()[0]
            actor_id = conn.execute("SELECT id FROM actors WHERE name = '合集艺人'").fetchone()[0]
            conn.execute(
                "INSERT INTO video_actors(video_id, actor_id, is_primary) VALUES (?, ?, 1)",
                (video_id, actor_id),
            )

    def test_title_classifier_is_conservative_and_extracts_count(self):
        self.assertEqual(classify_media_title("某艺人121部大合集第四弹"), ("collection", 121))
        self.assertEqual(classify_media_title("某艺人作品合集"), ("collection", None))
        self.assertEqual(classify_media_title("普通影片第121部"), ("movie", None))

    def test_detail_parser_decodes_magnet_and_marks_collection(self):
        self.add_actor()
        html = """
        <html><head><meta property="og:image" content="https://img.test/a.jpg">
        <link rel="canonical" href="https://example.test/video/xb969/"></head>
        <body class="single postid-969"><article class="entry post-969"><header class="entry-header">
        <h1 class="entry-title">合集艺人121部大合集第四弹</h1>
        <time datetime="2026-09-18T12:00:00+08:00"></time>
        <div class="card-meta"><a href="https://example.test/video/tag/合集艺人/">合集艺人</a></div>
        </header><div class="entry-content">
        <a href="magnet:?xt=urn:btih:ABC123&amp;dn=Collection%20Pack">Magnet</a>
        </div></article></body></html>
        """
        with patch.object(MadouScraper, "_get", return_value=html):
            detail = MadouScraper().fetch_video_detail(
                "https://example.test/video/xb969/", actor_hint="合集艺人", supplement_magnet=False,
            )
        self.assertEqual(detail["media_type"], "collection")
        self.assertEqual(detail["collection_count"], 121)
        self.assertEqual(detail["magnet"], "magnet:?xt=urn:btih:ABC123&dn=Collection%20Pack")

    def test_init_migrates_existing_collection_title_and_encoded_magnet_without_touching_status(self):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, magnet, download_status, mdc_status)
                   VALUES ('xb970', '某艺人88部作品合集', 'https://example.test/video/xb970/',
                           'magnet:?xt=urn:btih:OLD&amp;dn=Pack', 'pending', 'none')"""
            )
        db.init_db()
        with db.get_db() as conn:
            video = conn.execute(
                """SELECT media_type, collection_count, magnet, download_status, mdc_status
                   FROM videos WHERE code='xb970'"""
            ).fetchone()
        self.assertEqual(dict(video), {
            "media_type": "collection", "collection_count": 88,
            "magnet": "magnet:?xt=urn:btih:OLD&dn=Pack",
            "download_status": "pending", "mdc_status": "none",
        })

    def test_collection_is_excluded_from_subscription_backlog(self):
        self.add_actor()
        self.add_collection()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, publish_time, media_type,
                    download_status, mdc_status, in_emby)
                   VALUES ('tx9000', '普通单片', 'https://example.test/video/tx9000/',
                           '合集艺人', '2026-09-18', 'movie', 'pending', 'none', 0)"""
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code='tx9000'").fetchone()[0]
            actor_id = conn.execute("SELECT id FROM actors WHERE name='合集艺人'").fetchone()[0]
            conn.execute(
                "INSERT INTO video_actors(video_id, actor_id, is_primary) VALUES (?, ?, 1)",
                (video_id, actor_id),
            )
        stats = get_stats()
        self.assertEqual(stats["collection_videos"], 1)
        self.assertEqual(stats["subscription_pending_videos"], 1)
        self.assertEqual(stats["pending_downloads"], 1)

    def test_video_library_can_filter_only_collections(self):
        self.add_actor()
        self.add_collection()
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, publish_time, media_type,
                    download_status, mdc_status, in_emby)
                   VALUES ('tx-normal', '普通单片', 'https://example.test/video/tx-normal/',
                           '合集艺人', '2026-09-19', 'movie', 'pending', 'none', 0)"""
            )
        result = list_videos(
            actor=None, q=None, has_magnet=None, status=None,
            pipeline_status="all", media_type="collection", emby_status="all",
            sort_by="publish_time_desc", date_range="all", page=1, limit=30,
        )
        self.assertEqual(result["media_type"], "collection")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["videos"][0]["code"], "xb969")

    def test_collection_requires_explicit_archive_and_never_enters_mdc_pipeline(self):
        self.add_actor()
        self.add_collection()
        db.set_setting("cd2_dest_folder", "/115open/媒体库/madouni/{actor}/[{code}] {title}")
        db.set_setting("cd2_collection_folder", "/115open/合集/{actor}/[{code}] {title}")

        with self.assertRaises(HTTPException) as blocked:
            push_video_download("xb969")
        self.assertEqual(blocked.exception.status_code, 409)

        accepted = {
            "success": True,
            "status": "success",
            "transfer_outcome": "submitted",
            "dest_folder": "/115open/合集/合集艺人/[xb969] 合集艺人121部大合集第四弹",
            "staging_folder": "",
        }
        with patch.object(CD2Client, "add_offline_task", return_value=accepted) as add_task, \
             patch.object(Notifier, "send_download_accepted", return_value={"success": True}) as notify:
            result = push_video_download("xb969", PushDownloadModel(archive_collection=True))

        self.assertTrue(result["success"])
        self.assertTrue(result["collection_archived"])
        kwargs = add_task.call_args.kwargs
        self.assertTrue(kwargs["force_direct"])
        self.assertFalse(kwargs["inject_nfo"])
        self.assertEqual(kwargs["dest_folder"], "/115open/合集/{actor}/[{code}] {title}")
        notify.assert_called_once()
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT download_status, mdc_status FROM videos WHERE code='xb969'"
            ).fetchone()
            task = conn.execute(
                "SELECT downloader, status, staging_folder FROM download_tasks WHERE video_code='xb969'"
            ).fetchone()
        self.assertEqual(tuple(video), ("success", "collection_archived"))
        self.assertEqual(tuple(task), ("cd2_collection", "success", None))


    def test_collection_archive_revalidates_path_at_submission_time(self):
        self.add_actor()
        self.add_collection()
        db.set_setting("cd2_dest_folder", "/115open/媒体库/madouni/{actor}/[{code}] {title}")
        db.set_setting("cd2_collection_folder", "/115/合集/{actor}/[{code}] {title}")

        with patch.object(CD2Client, "add_offline_task") as add_task, \
             self.assertRaises(HTTPException) as blocked:
            push_video_download("xb969", PushDownloadModel(archive_collection=True))

        self.assertEqual(blocked.exception.status_code, 422)
        self.assertIn("合集归档目录不安全", str(blocked.exception.detail))
        add_task.assert_not_called()
        with db.get_db() as conn:
            task_count = conn.execute(
                "SELECT COUNT(*) FROM download_tasks WHERE video_code='xb969'"
            ).fetchone()[0]
        self.assertEqual(task_count, 0)

    def add_detected_collection_review(self, code="txmulti"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, magnet, media_type,
                    collection_count, download_status, mdc_status, in_emby)
                   VALUES (?, '多视频下载', ?, '合集艺人', 'magnet:?xt=urn:btih:existing',
                           'movie', 3, 'success', 'collection_review', 0)""",
                (code, f"https://example.test/video/{code}/"),
            )
            video_id = conn.execute("SELECT id FROM videos WHERE code = ?", (code,)).fetchone()[0]
            conn.execute(
                """INSERT INTO download_tasks
                   (video_id, video_code, video_title, actor_name, magnet, dest_folder,
                    staging_folder, downloader, status)
                   VALUES (?, ?, '多视频下载', '合集艺人', 'magnet:?xt=urn:btih:existing',
                           '/115open/媒体库/madouni/合集艺人/[txmulti] 多视频下载',
                           '/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载',
                           'cd2', 'success')""",
                (video_id, code),
            )
        db.set_setting("cd2_dest_folder", "/115open/媒体库/madouni/{actor}/[{code}] {title}")
        db.set_setting("cd2_collection_folder", "/115open/媒体库/ni/合集/{actor}/[{code}] {title}")

    def add_shared_target(self, code="txother", title="另一个合集片目"):
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code, title, detail_url, actor_name, magnet, media_type,
                    download_status, mdc_status, in_emby)
                   VALUES (?, ?, ?, '合集艺人', 'magnet:?xt=urn:btih:existing',
                           'movie', 'pending', 'none', 0)""",
                (code, title, f"https://example.test/video/{code}/"),
            )

    def refresh_review(self):
        candidates = [{"path":"disc-a/main.mp4", "name":"main.mp4", "size":200_000_000},
                      {"path":"disc-b/bonus.mkv", "name":"bonus.mkv", "size":300_000_000}]
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value={
            'success':True, 'candidates':candidates, 'candidate_count':2, 'duplicate_candidates':0}):
            return refresh_collection_review('txmulti')

    def queue_review(self, action='multipart', **selection):
        snapshot = self.refresh_review()
        queued = resolve_collection_review('txmulti', CollectionReviewResolveModel(
            action=action, review_revision=snapshot['review_revision'], **selection))
        with db.get_db() as conn:
            payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (queued['job_id'],)).fetchone()[0])
        return queued, payload

    def test_shared_resource_grouping_is_saved_without_moving_or_resubmitting(self):
        self.add_detected_collection_review()
        self.add_shared_target()
        with db.get_db() as conn:
            rows = db.sync_collection_candidates(conn, "txmulti", [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
                {"path": "disc-b/bonus.mkv", "name": "bonus.mkv", "size": 300_000_000},
            ])
        result = assign_collection_leftovers(
            "txmulti", CollectionCandidateAssignModel(
                candidate_ids=[rows[0]["id"], rows[1]["id"]], target_code="txother"
            ),
        )
        self.assertTrue(result["success"])
        with db.get_db() as conn:
            saved = conn.execute(
                "SELECT state, assigned_code, note FROM collection_candidates WHERE video_code='txmulti' ORDER BY id"
            ).fetchall()
            jobs = conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0]
        self.assertEqual([(row["state"], row["assigned_code"]) for row in saved], [
            ("assigned_pending", "txother"), ("assigned_pending", "txother")
        ])
        self.assertIn("未移动 CD2 文件", saved[0]["note"])
        self.assertEqual(jobs, 0)

    def test_shared_resource_publish_requires_saved_group_and_queues_no_new_magnet(self):
        self.add_detected_collection_review()
        self.add_shared_target()
        with db.get_db() as conn:
            rows = db.sync_collection_candidates(conn, "txmulti", [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
            ])
        with self.assertRaises(HTTPException) as blocked:
            publish_assigned_collection_leftovers(
                "txmulti", CollectionCandidatePublishModel(
                    candidate_ids=[rows[0]["id"]], target_code="txother", action="single"
                ),
            )
        self.assertEqual(blocked.exception.status_code, 409)
        assign_collection_leftovers(
            "txmulti", CollectionCandidateAssignModel(
                candidate_ids=[rows[0]["id"]], target_code="txother"
            ),
        )
        result = publish_assigned_collection_leftovers(
            "txmulti", CollectionCandidatePublishModel(
                candidate_ids=[rows[0]["id"]], target_code="txother", action="single"
            ),
        )
        self.assertTrue(result["queued"])
        with db.get_db() as conn:
            job = conn.execute(
                "SELECT job_type, payload FROM background_jobs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM download_tasks WHERE video_code='txother'"
            ).fetchone()[0], 0)
        self.assertEqual(job["job_type"], "publish_assigned_collection_main")
        self.assertIn('"source_code": "txmulti"', job["payload"])
        self.assertIn('"target_code": "txother"', job["payload"])

    def test_shared_resource_endpoint_reports_related_records_and_candidates(self):
        self.add_detected_collection_review()
        self.add_shared_target()
        with db.get_db() as conn:
            rows = db.sync_collection_candidates(conn, "txmulti", [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
            ])
            conn.execute(
                "UPDATE collection_candidates SET assigned_code='txother', state='assigned_pending' WHERE id=?",
                (rows[0]["id"],),
            )
        result = get_shared_resource("txmulti")
        self.assertTrue(result["shared"])
        self.assertEqual({row["code"] for row in result["related_videos"]}, {"txmulti", "txother"})
        self.assertEqual(result["candidates"][0]["assigned_code"], "txother")

    def test_shared_resource_publish_reuses_staging_and_marks_target_without_cd2_submission(self):
        self.add_detected_collection_review()
        self.add_shared_target()
        with db.get_db() as conn:
            rows = db.sync_collection_candidates(conn, "txmulti", [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
            ])
            conn.execute(
                "UPDATE collection_candidates SET state='assigned_pending', assigned_code='txother' WHERE id=?",
                (rows[0]["id"],),
            )
        publish_result = {
            "success": True, "status": "ready", "main_video": "txother.mp4",
            "dest_folder": "/115open/媒体库/madouni/合集艺人/[txother] 另一个合集片目",
        }
        with patch.object(CD2Client, "publish_staged_video", return_value=publish_result) as publish, \
             patch("app.mdc_publish_gate.try_acquire_publish_slot", return_value={"acquired": True}), \
             patch("app.mdc_publish_gate.mark_publish_started"), \
             patch("app.mdc_publish_gate.release_publish_slot"):
            result = execute_background_job(
                "publish_assigned_collection_main",
                {"source_code": "txmulti", "target_code": "txother", "candidate_ids": [rows[0]["id"]],
                 "candidate_paths": ["disc-a/main.mp4"]},
            )
        self.assertTrue(result["success"])
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[0], "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载")
        with db.get_db() as conn:
            target = conn.execute(
                "SELECT download_status, mdc_status, media_type FROM videos WHERE code='txother'"
            ).fetchone()
            task = conn.execute(
                "SELECT downloader, status, staging_folder FROM download_tasks WHERE video_code='txother'"
            ).fetchone()
            candidate = conn.execute(
                "SELECT state, assigned_code FROM collection_candidates WHERE id=?", (rows[0]["id"],)
            ).fetchone()
        self.assertEqual(tuple(target), ("success", "ready_for_mdc", "movie"))
        self.assertEqual(tuple(task), ("shared_resource_publish", "success", None))
        self.assertEqual(tuple(candidate), ("published_main", "txother"))

    def test_detected_collection_endpoint_queues_existing_directory_without_resubmit(self):
        self.add_detected_collection_review()
        snapshot = self.refresh_review()
        result = archive_detected_collection("txmulti", CollectionReviewArchiveModel(review_revision=snapshot['review_revision']))
        self.assertTrue(result["success"])
        self.assertIn("不会重新提交 Magnet", result["message"])
        with db.get_db() as conn:
            job = conn.execute(
                "SELECT job_type, dedupe_key, payload FROM background_jobs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(job["job_type"], "archive_detected_collection")
        self.assertEqual(job["dedupe_key"], "archive_detected_collection:txmulti")
        self.assertIn('"code": "txmulti"', job["payload"])

    def test_detected_collection_endpoint_rejects_non_review_item(self):
        self.add_detected_collection_review()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='pending' WHERE code='txmulti'")
        with self.assertRaises(HTTPException) as blocked:
            archive_detected_collection("txmulti", CollectionReviewArchiveModel(review_revision='0' * 64))
        self.assertEqual(blocked.exception.status_code, 409)

    def test_collection_review_refreshes_candidates_and_exposes_archive_target(self):
        self.add_detected_collection_review()
        live = {
            "success": True, "status": "ready", "candidate_count": 2,
            "duplicate_candidates": 1,
            "candidates": [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
                {"path": "disc-b/bonus.mkv", "name": "bonus.mkv", "size": 300_000_000},
            ],
        }
        with patch.object(CD2Client, "inspect_main_video_candidates", return_value=live) as inspect:
            result = refresh_collection_review("txmulti")
        inspect.assert_called_once_with(
            "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载"
        )
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["candidates"][0]["path"], "disc-a/main.mp4")
        with db.get_db() as conn:
            states = conn.execute(
                "SELECT candidate_path, state FROM collection_candidates WHERE video_code='txmulti' ORDER BY candidate_path"
            ).fetchall()
        self.assertEqual([tuple(row) for row in states], [
            ("disc-a/main.mp4", "pending_review"),
            ("disc-b/bonus.mkv", "pending_review"),
        ])
        self.assertEqual(
            result["collection_folder"],
            "/115open/媒体库/ni/合集/合集艺人/[txmulti] 多视频下载",
        )

    def test_cd2_preview_url_uses_generic_rpc_and_public_origin(self):
        observed = {}

        class FakeChannel:
            def unary_unary(self, method, request_serializer, response_deserializer):
                observed["method"] = method
                self.request_serializer = request_serializer
                self.response_deserializer = response_deserializer

                def call(request, metadata, timeout):
                    observed.update(path=request.path, metadata=metadata, timeout=timeout)
                    return SimpleNamespace(
                        result="/static/{SCHEME}/{HOST}/false/media/test.mp4?token=redacted"
                    )

                return call

        fake_client = SimpleNamespace(channel=FakeChannel(), metadata=[("authorization", "Bearer test")])
        client = CD2Client()
        client.server_url = "http://cd2.internal:19798"
        db.set_setting("cd2_public_url", "https://cd2.example.test")
        with patch.object(client, "_get_grpc_client", return_value=fake_client):
            url = client.get_file_preview_url("/115open/tmp/main.mp4")
        self.assertEqual(observed["method"], "/clouddrive.CloudDriveFileSrv/GetDownloadUrlPath")
        self.assertEqual(observed["path"], "/115open/tmp/main.mp4")
        self.assertEqual(observed["timeout"], 20)
        self.assertEqual(
            url,
            "https://cd2.example.test/static/https/cd2.example.test/false/media/test.mp4?token=redacted",
        )

    def test_collection_preview_redirects_only_current_verified_candidate(self):
        self.add_detected_collection_review()
        live = {
            "success": True,
            "status": "ready",
            "candidate_count": 1,
            "duplicate_candidates": 0,
            "candidates": [{"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000}],
        }
        with patch.object(CD2Client, "inspect_main_video_candidates", return_value=live):
            shown = refresh_collection_review('txmulti')
        with patch.object(CD2Client, "inspect_main_video_candidates", return_value=live), \
             patch.object(CD2Client, "get_file_preview_url", return_value="https://cd2.example.test/signed") as preview:
            response = preview_collection_candidate("txmulti", "disc-a/main.mp4", review_revision=shown['review_revision'])
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "https://cd2.example.test/signed")
        self.assertEqual(response.headers["cache-control"], "no-store")
        preview.assert_called_once_with(
            "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载/disc-a/main.mp4"
        )

        with patch.object(CD2Client, "inspect_main_video_candidates", return_value=live):
            with self.assertRaises(HTTPException) as blocked:
                preview_collection_candidate("txmulti", "disc-b/removed.mkv", review_revision=shown['review_revision'])
        self.assertEqual(blocked.exception.status_code, 409)

    def test_manual_emby_sync_uses_serial_background_queue(self):
        first = sync_emby()
        second = sync_emby()
        self.assertTrue(first["success"])
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["job_id"], second["job_id"])
        with db.get_db() as conn:
            job = conn.execute("SELECT job_type, status FROM background_jobs WHERE id = ?", (first["job_id"],)).fetchone()
        self.assertEqual(tuple(job), ("emby_sync", "queued"))

    def test_single_candidate_resolution_is_queued_with_exact_relative_path(self):
        self.add_detected_collection_review()
        snapshot = self.refresh_review()
        result = resolve_collection_review(
            "txmulti",
            CollectionReviewResolveModel(action="single", candidate_path="disc-b/bonus.mkv", review_revision=snapshot['review_revision']),
        )
        self.assertTrue(result["success"])
        with db.get_db() as conn:
            job = conn.execute(
                "SELECT job_type, dedupe_key, payload FROM background_jobs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(job["job_type"], "resolve_collection_main_video")
        self.assertEqual(job["dedupe_key"], "resolve_collection_main_video:txmulti")
        self.assertIn('"candidate_path": "disc-b/bonus.mkv"', job["payload"])

        with self.assertRaises(HTTPException) as blocked:
            resolve_collection_review(
                "txmulti",
                CollectionReviewResolveModel(action="single", candidate_path="../escape.mp4", review_revision=snapshot['review_revision']),
            )
        self.assertEqual(blocked.exception.status_code, 422)

    def test_multipart_resolution_preserves_selected_order_in_queue(self):
        self.add_detected_collection_review()
        snapshot = self.refresh_review()
        result = resolve_collection_review(
            "txmulti",
            CollectionReviewResolveModel(
                action="multipart",
                review_revision=snapshot['review_revision'],
                candidate_paths=["disc-b/bonus.mkv", "disc-a/main.mp4"],
            ),
        )
        self.assertTrue(result["success"])
        with db.get_db() as conn:
            job = conn.execute(
                "SELECT job_type, dedupe_key, payload FROM background_jobs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(job["job_type"], "resolve_collection_parts")
        self.assertEqual(job["dedupe_key"], "resolve_collection_parts:txmulti")
        self.assertEqual(json.loads(job['payload'])['candidate_paths'], ['disc-b/bonus.mkv', 'disc-a/main.mp4'])

        with self.assertRaises(HTTPException) as blocked:
            resolve_collection_review(
                "txmulti",
                CollectionReviewResolveModel(action="multipart", candidate_paths=["only-one.mp4"], review_revision=snapshot['review_revision']),
            )
        self.assertEqual(blocked.exception.status_code, 422)

    def test_selected_main_video_job_updates_only_after_verified_publish(self):
        self.add_detected_collection_review()
        with db.get_db() as conn:
            db.sync_collection_candidates(conn, "txmulti", [
                {"path": "disc-a/main.mp4", "name": "main.mp4", "size": 200_000_000},
                {"path": "disc-b/bonus.mkv", "name": "bonus.mkv", "size": 300_000_000},
            ])
        ready = {
            "success": True, "status": "ready", "main_video": "[txmulti] 多视频下载.mkv",
            "size": 300_000_000,
        }
        _queued, payload = self.queue_review('single', candidate_path='disc-b/bonus.mkv')
        with patch.object(CD2Client, "publish_staged_video", return_value=ready) as publish:
            result = execute_background_job(
                "resolve_collection_main_video",
                payload,
            )
        self.assertTrue(result["main_video_selected"])
        publish.assert_called_once_with(
            "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载",
            "/115open/媒体库/madouni/合集艺人/[txmulti] 多视频下载",
            "txmulti", "多视频下载", selected_path="disc-b/bonus.mkv",
        )
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT media_type, collection_count, mdc_status FROM videos WHERE code='txmulti'"
            ).fetchone()
            candidates = conn.execute(
                "SELECT candidate_path, state FROM collection_candidates WHERE video_code='txmulti' ORDER BY candidate_path"
            ).fetchall()
        self.assertEqual(tuple(video), ("movie", 0, "ready_for_mdc"))
        self.assertEqual([tuple(row) for row in candidates], [
            ("disc-a/main.mp4", "pending_review"),
            ("disc-b/bonus.mkv", "published_main"),
        ])

    def test_selected_parts_job_publishes_complete_set_before_marking_ready(self):
        self.add_detected_collection_review()
        ready = {
            "success": True, "status": "ready", "multipart": True, "part_count": 2,
            "parts": ["TXMULTI-cd1.mkv", "TXMULTI-cd2.mp4"],
        }
        paths = ["disc-b/bonus.mkv", "disc-a/main.mp4"]
        _queued, payload = self.queue_review('multipart', candidate_paths=paths)
        with patch.object(CD2Client, "publish_staged_parts", return_value=ready) as publish:
            result = execute_background_job(
                "resolve_collection_parts",
                payload,
            )
        self.assertTrue(result["multipart_published"])
        self.assertEqual(result["part_count"], 2)
        publish.assert_called_once_with(
            "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载",
            "/115open/媒体库/madouni/合集艺人/[txmulti] 多视频下载",
            "txmulti", "多视频下载", paths, part_suffix_template="-cd{part}", strict_selection=True,
        )
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT media_type, collection_count, mdc_status FROM videos WHERE code='txmulti'"
            ).fetchone()
        self.assertEqual(tuple(video), ("movie", 0, "ready_for_mdc"))

    def test_parts_review_waits_for_publish_slot_without_touching_cd2(self):
        self.add_detected_collection_review()
        result, payload = self.queue_review('multipart', candidate_paths=['disc-b/bonus.mkv','disc-a/main.mp4'])
        queued = {'id':result['job_id']}
        with patch("app.mdc_publish_gate.try_acquire_publish_slot", return_value={
            "acquired": False, "reason": "cooldown", "remaining_seconds": 6,
        }), patch.object(CD2Client, "publish_staged_parts") as publish:
            deferred = process_one_background_job()
        self.assertTrue(deferred["deferred"])
        publish.assert_not_called()
        with db.get_db() as conn:
            row = conn.execute("SELECT status, attempts, available_at FROM background_jobs WHERE id=?", (queued["id"],)).fetchone()
        self.assertEqual((row["status"], row["attempts"]), ("queued", 0))
        self.assertIsNotNone(row["available_at"])
        self.assertIsNone(db.claim_background_job())
        # A due date must not block unrelated work behind this review.
        next_job = db.enqueue_background_job("emby_refresh")
        self.assertEqual(db.claim_background_job()["id"], next_job["id"])
        db.finish_background_job(next_job["id"], True)
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET available_at=NULL WHERE id=?", (queued["id"],))
        ready = {"success": True, "status": "ready", "part_count": 2}
        with patch("app.mdc_publish_gate.try_acquire_publish_slot", return_value={"acquired": True}), \
             patch.object(CD2Client, "publish_staged_parts", return_value=ready) as publish:
            done = process_one_background_job()
        self.assertTrue(done["success"])
        publish.assert_called_once()

    def test_waiting_manual_reviews_keep_fifo_order(self):
        first = db.enqueue_background_job("resolve_collection_parts", {"code": "tx-one"})
        second = db.enqueue_background_job("resolve_collection_parts", {"code": "tx-two"})
        self.assertEqual(db.claim_background_job()["id"], first["id"])
        db.defer_background_job(first["id"], 30)
        self.assertIsNone(db.claim_background_job())
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET available_at=NULL WHERE id=?", (first["id"],))
        self.assertEqual(db.claim_background_job()["id"], first["id"])
        db.finish_background_job(first["id"], True)
        self.assertEqual(db.claim_background_job()["id"], second["id"])

    def test_parts_external_failure_never_requeues_automatically(self):
        self.add_detected_collection_review()
        result, _payload = self.queue_review('multipart', candidate_paths=['disc-b/bonus.mkv','disc-a/main.mp4'])
        queued = {'id':result['job_id']}
        with patch("app.mdc_publish_gate.try_acquire_publish_slot", return_value={"acquired": True}), \
             patch.object(CD2Client, "publish_staged_parts", return_value={
                 "success": False, "status": "ambiguous", "message": "token=private",
             }):
            result = process_one_background_job()
        self.assertFalse(result["success"])
        with db.get_db() as conn:
            row = conn.execute("SELECT status, available_at, error_message FROM background_jobs WHERE id=?", (queued["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["available_at"])
        self.assertNotIn("private", row["error_message"])
        self.assertIsNone(db.claim_background_job())

    def test_collection_review_is_counted_and_filterable(self):
        self.add_detected_collection_review()
        self.assertEqual(get_stats()["collection_review_videos"], 1)
        result = list_videos(
            actor=None, q=None, has_magnet=None, status=None,
            pipeline_status="collection_review", emby_status="all",
            sort_by="publish_time_desc", date_range="all", page=1, limit=30,
        )
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["videos"][0]["code"], "txmulti")

    def test_video_batch_actions_queue_safe_items_and_delete_only_untransferred(self):
        self.add_actor()
        self.add_collection(code="xb-batch")
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO videos
                   (code,title,detail_url,magnet,download_status,mdc_status,in_emby)
                   VALUES ('tx-push','待转存','https://example.test/tx-push','magnet:?push','pending','none',0),
                          ('tx-failed','失败记录','https://example.test/tx-failed','magnet:?failed','failed','none',0),
                          ('tx-emby','已入库','https://example.test/tx-emby','magnet:?emby','pending','success',1)"""
            )

        pushed = batch_push_videos(VideoBatchModel(codes=["tx-push", "xb-batch", "missing"]))
        self.assertEqual(pushed["queued_count"], 1)
        self.assertEqual(pushed["skipped_count"], 2)
        organized = batch_organize_videos(VideoBatchModel(codes=["txmulti", "tx-push"]))
        self.assertEqual(organized["queued_count"], 0)
        self.assertEqual(organized["skipped_count"], 2)
        deleted = batch_delete_videos(VideoBatchModel(codes=["tx-failed", "tx-emby"]))
        self.assertEqual(deleted["deleted"], ["tx-failed"])
        self.assertEqual(deleted["skipped_count"], 1)

    def test_archive_detected_collection_job_updates_only_after_verified_move(self):
        self.add_detected_collection_review()
        _queued, payload = self.queue_review('collection')
        archived = {
            "success": True, "status": "archived", "candidate_count": 3,
            "duplicate_candidates": 1,
            "dest_folder": "/115open/媒体库/ni/合集/合集艺人/[txmulti] 多视频下载",
        }
        with patch.object(CD2Client, "archive_existing_collection", return_value=archived) as move, \
             patch.object(CD2Client, "add_offline_task", side_effect=AssertionError("不得重新提交 Magnet")), \
             patch.object(Notifier, "send_download_accepted", return_value={"success": True}) as notify:
            result = execute_background_job("archive_detected_collection", payload)
        self.assertTrue(result["collection_archived"])
        move.assert_called_once_with(
            "/115open/媒体库/ni/tmp/CNMuse-Staging/合集艺人/[txmulti] 多视频下载",
            "/115open/媒体库/ni/合集/合集艺人/[txmulti] 多视频下载",
        )
        notify.assert_called_once()
        with db.get_db() as conn:
            video = conn.execute(
                "SELECT media_type, collection_count, download_status, mdc_status FROM videos WHERE code='txmulti'"
            ).fetchone()
            task = conn.execute(
                "SELECT dest_folder, staging_folder, downloader, status FROM download_tasks WHERE video_code='txmulti'"
            ).fetchone()
        self.assertEqual(tuple(video), ("collection", 3, "success", "collection_archived"))
        self.assertEqual(tuple(task), (
            "/115open/媒体库/ni/合集/合集艺人/[txmulti] 多视频下载",
            None, "cd2_collection_existing", "success",
        ))

    def test_subscribed_collection_is_recorded_but_never_auto_pushed(self):
        self.add_actor()
        with db.get_db() as conn:
            actor_id = conn.execute("SELECT id FROM actors WHERE name='合集艺人'").fetchone()[0]
        archive = '<html><head><link rel="canonical" href="https://example.test/video/tag/合集艺人/"></head><body class="archive tag"><main id="main"><h2 class="entry-title"><a href="https://example.test/video/xb969/">合集</a></h2></main></body></html>'
        detail = {
            "code": "xb969", "title": "合集艺人121部大合集第四弹",
            "detail_url": "https://example.test/video/xb969/", "actor_name": "合集艺人",
            "actor_names": ["合集艺人"], "cover_url": "", "publish_time": "2026-09-18",
            "category": "合集", "magnet": "magnet:?xt=urn:btih:collection",
            "source": "madouqu", "byte_muse_data": None,
            "media_type": "collection", "collection_count": 121,
            "parser_version": PARSER_VERSION,
            "identity": {"verified": True, "code": "xb969",
                         "requested_url": "https://example.test/video/xb969/",
                         "final_url": "https://example.test/video/xb969/",
                         "canonical_url": "https://example.test/video/xb969/", "main_article_count": 1},
            "verified_actor_ids": [actor_id],
            "verified_studio_ids": [],
            "raw_actor_tags": [{"name": "合集艺人", "url": "https://example.test/video/tag/合集艺人/"}],
        }
        with patch.object(MadouScraper, "_get", return_value=archive), \
             patch.object(MadouScraper, "fetch_video_detail", return_value=detail), \
             patch.object(CD2Client, "add_offline_task", side_effect=AssertionError("合集不得自动推送")):
            result = MadouScraper().fetch_actor_videos("合集艺人", max_pages=1, auto_push=True)
        self.assertTrue(result["success"])
        self.assertEqual(result["pushed_count"], 0)
        with db.get_db() as conn:
            video = conn.execute("SELECT media_type, collection_count FROM videos WHERE code='xb969'").fetchone()
            tasks = conn.execute("SELECT COUNT(*) FROM download_tasks WHERE video_code='xb969'").fetchone()[0]
        self.assertEqual(tuple(video), ("collection", 121))
        self.assertEqual(tasks, 0)


if __name__ == "__main__":
    unittest.main()
