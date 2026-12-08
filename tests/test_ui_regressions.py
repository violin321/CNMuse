import unittest
from pathlib import Path


class UIRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.index = (root / "app/templates/index.html").read_text()
        cls.css = (root / "app/static/custom.css").read_text()
        cls.app_js = (root / "app/static/app.js").read_text()
        cls.workbench_js = (root / "app/static/workbench.js").read_text()
        cls.workbench_css = (root / "app/static/workbench.css").read_text()
        cls.library = cls.index.split("<div v-show=\"currentTab === 'videos'\"", 1)[1].split("<!-- ==================== TAB 3", 1)[0]
        cls.rows = cls.index.split("<!-- Dense browsing list.", 1)[1].split("<!-- Cinema Posters Grid", 1)[0]

    def test_flaresolverr_optional_setting_input_exists_and_xchina_ui_removed(self):
        self.assertIn('id="flaresolverr-url"', self.index)
        self.assertIn('settings.flaresolverr_url', self.index)
        self.assertNotIn('xchinaHealth.coverage.not_provided', self.index)
        self.assertNotIn('/api/xchina/status', self.app_js)

    def test_all_local_assets_use_the_release_cache_buster(self):
        asset_paths = (
            "/static/theme-init.js", "/static/session-fetch.js", "/static/vue.global.prod.js",
            "/static/app.css", "/static/custom.css", "/static/app.js",
            "/static/workbench.js", "/static/workbench.css",
            "/static/lucide/lucide.css",
        )
        for asset_path in asset_paths:
            self.assertIn(f'{asset_path}?v={{{{ASSET_VERSION}}}}', self.index)
        self.assertNotIn("app.js?v=1.4.10", self.index)
        self.assertNotIn("20260919-toast-contrast", self.index)

    def test_index_template_tags_balanced_and_nexttick_imported(self):
        from html.parser import HTMLParser
        from pathlib import Path

        class StructuralGate(HTMLParser):
            TRACKED = ("template", "div", "section", "script")

            def __init__(self):
                super().__init__()
                self.stack = []
                self.errors = []
                self.template_depth = 0
                self.script_count = 0

            def handle_starttag(self, tag, attrs):
                if tag == "template":
                    self.template_depth += 1
                if tag == "script":
                    self.script_count += 1
                    if self.template_depth > 0:
                        self.errors.append(
                            f"<script> at line {self.getpos()[0]} is nested inside unclosed <template> (depth={self.template_depth})"
                        )
                if tag in self.TRACKED:
                    self.stack.append((tag, self.getpos()[0]))

            def handle_endtag(self, tag):
                if tag == "template":
                    self.template_depth -= 1
                if tag in self.TRACKED:
                    if not self.stack or self.stack[-1][0] != tag:
                        top = self.stack[-1] if self.stack else None
                        self.errors.append(
                            f"Mismatched </{tag}> at line {self.getpos()[0]} (expected close for {top})"
                        )
                    else:
                        self.stack.pop()

        for tpl_name in ("index.html", "login.html"):
            html = (Path(__file__).resolve().parents[1] / "app" / "templates" / tpl_name).read_text("utf-8")
            parser = StructuralGate()
            parser.feed(html)
            parser.close()
            self.assertEqual(parser.errors, [], f"{tpl_name} HTML gate errors: {parser.errors}")
            self.assertEqual(parser.stack, [], f"{tpl_name} unclosed tags: {parser.stack}")
            self.assertGreater(parser.script_count, 0, f"{tpl_name} missing <script> tags")

        self.assertIn("nextTick", self.app_js.splitlines()[0])

    def test_same_version_rebuild_invalidates_asset_cache(self):
        from unittest.mock import patch
        from app import api
        with patch.object(api, 'BUILD_ID', 'build-a'):
            first = api._render_html_template('index.html')
        with patch.object(api, 'BUILD_ID', 'build-b'):
            second = api._render_html_template('index.html')
        self.assertNotEqual(first, second)
        self.assertIn(f'?v={api.APP_VERSION}-build-a-{api.ASSET_CONTENT_HASH}', first)
        self.assertEqual(len(api.ASSET_CONTENT_HASH), 12)

    def test_all_primary_tabs_have_rendered_panels(self):
        for tab in ("actors", "videos", "tasks", "settings", "logs"):
            self.assertIn(f'v-show="currentTab === \'{tab}\'"', self.index)
        self.assertIn("TAB 2: 影视片库", self.index)

    def test_actor_and_video_pagination_use_their_own_filters(self):
        self.assertIn("fetchActors(actorFilter.page - 1)", self.index)
        self.assertIn("fetchActors(actorFilter.page + 1)", self.index)
        self.assertIn("fetchVideos(videoFilter.page - 1)", self.index)
        self.assertIn("fetchVideos(videoFilter.page + 1)", self.index)

    def test_actor_directory_segments_full_rest_tags_without_horizontal_scrolling(self):
        for segment in ("active", "featured", "long_tail", "new", "empty", "all"):
            self.assertIn(f"id: '{segment}'", self.app_js)
        self.assertIn("actorFilter.segment", self.app_js)
        self.assertIn("actorFacets", self.app_js)
        self.assertIn("actor-segment-deck", self.index)
        self.assertIn("默认隐藏暂无作品", self.index)
        self.assertIn("不会再漏掉半瓶奶盖", self.index)
        self.assertIn("settings.actor_update_interval_hours", self.index)
        self.assertIn("新标签自动加入名录", self.index)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", self.css)
        self.assertIn("@media (min-width: 480px)", self.css)
        self.assertIn("grid-template-columns: repeat(3, minmax(0, 1fr))", self.css)
        self.assertIn("grid-template-columns: repeat(6, minmax(0, 1fr))", self.css)
        self.assertNotIn("overflow-x: auto", self.css.split(".actor-segment-deck", 1)[1].split("/* Actor cards", 1)[0])

    def test_actor_portrait_is_bounded_on_mobile(self):
        self.assertIn("actor-portrait-image", self.index)
        self.assertIn(".actor-portrait-image", self.css)
        self.assertIn("max-width: 100%", self.css)
        self.assertIn("max-height: 100%", self.css)

    def test_mobile_actor_actions_reflow_below_identity(self):
        self.assertIn("actor-card-identity", self.index)
        self.assertIn("@media (max-width: 520px)", self.css)
        self.assertIn("grid-template-columns: minmax(0, 1fr)", self.css)
        self.assertIn("padding-left: 3.75rem", self.css)
        self.assertIn("width: 2.25rem", self.css)
        self.assertIn("actor-refresh-button", self.index)
        self.assertIn("刷新艺人资料、封面并同步最新作品", self.index)
        self.assertIn("完成后会自动更新艺人资料与封面", self.app_js)
        self.assertIn("fetchJobs();", self.app_js)
        self.assertNotIn("本艺人最近更新", self.index)
        self.assertNotIn("formatTime(actor.last_synced_at)", self.index)
        self.assertIn("formatTime(actorProfile.data.actor.last_synced_at)", self.index)

    def test_scheduled_tasks_have_visible_intervals_and_run_history(self):
        self.assertIn("定时类后台任务", self.index)
        self.assertIn("settings.actor_update_interval_hours", self.index)
        self.assertIn("settings.video_sync_interval_hours", self.index)
        self.assertIn("schedulerLastRunLabel('job_update_actors')", self.index)
        self.assertIn("schedulerLastRunLabel('job_sync_subscriptions')", self.index)
        self.assertIn("schedulerNextRunLabel('job_emby_reconcile')", self.index)
        self.assertIn("triggerRefreshActors", self.index)
        self.assertIn("triggerSyncSubscribed", self.index)
        self.assertIn("triggerReconcileSubscribed", self.index)
        self.assertIn("settings.subscription_reconcile_interval_hours", self.index)
        self.assertIn("schedulerLastRunLabel('job_reconcile_subscriptions')", self.index)
        self.assertIn('@click="syncEmby"', self.index)
        self.assertIn("schedulerLastRunLabel", self.app_js)

    def test_queue_feedback_is_immediate_and_does_not_reload_on_lock_deferral(self):
        self.assertIn('latestActiveJob', self.index)
        self.assertIn("noteQueuedJob(data, action === 'multipart'", self.app_js)
        self.assertIn("hasActiveJobs() ? 3000 : 30000", self.app_js)
        self.assertIn("visibilitychange", self.app_js)
        self.assertNotIn("setInterval(() => { fetchJobs(); fetchTrackedJobs(); }, 3000)", self.app_js)
        self.assertIn("if (!terminal?.length) return;", self.app_js)
        self.assertIn("previousJobStates.set(id, 'queued')", self.app_js)
        self.assertIn("fetch('/api/jobs/' + id)", self.app_js)
        self.assertIn("earlier_active_count", self.index)
        self.assertIn("发布结果稍后更新", self.app_js)
        self.assertNotIn("setInterval(() => { fetchLogs(); fetchJobs(); }, 10000)", self.app_js)

    def test_studio_overview_is_an_interactive_compact_distribution_bar(self):
        self.assertIn("studioDistribution", self.app_js)
        self.assertIn("studio-share-track", self.index)
        self.assertIn("studio-share-segment", self.index)
        self.assertIn("segment.id && selectStudioFilter(segment.id)", self.index)
        self.assertNotIn("studioDonutGradient", self.app_js)
        self.assertNotIn("studio-distribution-ring", self.index)

    def test_collection_review_can_preview_verified_cd2_candidates(self):
        self.assertIn("collection-review/preview?path=", self.app_js)
        self.assertIn("openCollectionPreview(candidate)", self.index)
        self.assertIn("collection-preview-video", self.index)
        self.assertIn("playsinline", self.index)
        self.assertIn("在 CD2 打开", self.index)

    def test_manual_pipeline_status_editor_is_owned_by_the_workbench(self):
        self.assertNotIn('openVideoStatusEditor(v)', self.library)
        self.assertIn("act('status')", self.workbench_js)
        self.assertIn("手动修正处理状态", self.index)
        self.assertIn("videoStatusOptions", self.app_js)
        self.assertIn("openVideoStatusEditor", self.app_js)
        self.assertIn("saveVideoStatus", self.app_js)
        self.assertIn("'/status'", self.app_js)
        self.assertIn("不会提交、移动或删除 CD2 文件", self.index)

    def test_subscription_gap_is_filterable_while_processing_counts_use_shared_workbench_state(self):
        self.assertIn("订阅待入库", self.index)
        self.assertIn("stats.subscription_pending_videos", self.index)
        self.assertIn("stats.workbench_summary.pending", self.index)
        self.assertIn("stats.workbench_summary.attention", self.index)
        self.assertIn("stats.workbench_summary.in_emby_pending", self.index)
        self.assertIn('去工作台', self.index)
        self.assertEqual(self.library.count('libraryIntakeMeta(v).label'), 2)
        self.assertEqual(self.library.count('libraryIntakeMeta(v).pending'), 2)
        self.assertIn("video?.intake_label", self.app_js)
        self.assertIn("video?.intake_pending", self.app_js)
        self.assertIn("videoFilter.pipeline_status = 'subscription_pending'", self.app_js)
        self.assertIn('toggleSubscriptionPendingFilter', self.index)
        self.assertIn('subscriptionStageFilters', self.index)
        self.assertIn('selectSubscriptionStage(stage.value)', self.index)
        self.assertIn('subscription_stage: videoFilter.subscription_stage', self.app_js)
        self.assertIn("videoFilter.studio_id = '';", self.app_js)
        self.assertIn("transfer_failed", self.app_js)
        self.assertIn("awaiting_emby", self.app_js)
        self.assertIn("formatWaitingSince(v.cd2_submitted_at)", self.index)
        self.assertIn("仅代表已接受", self.index)
        self.assertNotIn("<span>落盘待核验</span>", self.index)

    def test_video_search_cancels_stale_requests_and_shows_loading(self):
        self.assertIn("new AbortController()", self.app_js)
        self.assertIn("requestId === videoRequestId && key === videoQueryKey()", self.app_js)
        self.assertIn("e.name !== 'AbortError'", self.app_js)
        self.assertIn(':aria-busy="videoLoading ? \'true\' : \'false\'"', self.index)
        self.assertIn('@keydown.enter.prevent="fetchVideos(1)"', self.index)

    def test_collections_keep_a_browsing_filter_and_safe_archiving_in_the_workbench(self):
        self.assertIn("selectQuickStatus('collection')", self.library)
        self.assertIn("stats.collection_videos", self.library)
        self.assertIn("video?.media_type === 'collection'", self.app_js)
        self.assertIn("合集待归档", self.app_js)
        self.assertIn("v.media_type==='collection'", self.workbench_js)
        self.assertIn("归档合集", self.workbench_js)
        self.assertIn("collection_archived", self.workbench_js)
        self.assertIn("act('archive')", self.workbench_js)
        self.assertNotIn("archiveCollection(v)", self.library)
        self.assertIn("archive_collection: true", self.app_js)
        self.assertIn("合集不会进入 MDC-NG", self.app_js)
        self.assertIn("settings.cd2_collection_folder", self.index)

    def test_detected_multi_video_review_retains_protected_actions_under_the_workbench(self):
        self.assertIn("collection_review", self.index)
        self.assertIn("多视频待确认", self.app_js)
        self.assertNotIn("openCollectionReview(v)", self.library)
        self.assertIn("act('review')", self.workbench_js)
        self.assertIn("确认单片、分段或合集", self.index)
        self.assertIn("发布所选主视频", self.index)
        self.assertIn("CD1 / CD2", self.index)
        self.assertIn("完整准备后再一次性进入 MDC-NG 监控目录", self.index)
        self.assertIn("collection-stepper", self.index)
        self.assertIn("collectionReviewProgressStep", self.app_js)
        self.assertIn("collectionReview.selected_paths", self.index)
        self.assertIn("其他视频仍保留在暂存区", self.index)
        self.assertIn("在 CD2 打开", self.index)
        self.assertIn("/collection-review", self.app_js)
        self.assertIn("/resolve-collection-review", self.app_js)
        self.assertIn("不会重新提交 Magnet", self.app_js)
        self.assertIn("不会进入 MDC-NG 单片流程", self.app_js)
        self.assertIn("source_review_pending_count", self.workbench_js)
        self.assertNotIn("video.mdc_status = 'collection_review'", self.app_js)

    def test_staged_leftovers_are_counted_as_workbench_todos_and_only_open_on_request(self):
        self.assertNotIn("openCollectionLeftovers(v)", self.library)
        self.assertNotIn("openSharedResource(v)", self.library)
        self.assertIn("v.leftover_candidate_count>0", self.workbench_js)
        self.assertIn("审核剩余候选（", self.workbench_js)
        self.assertIn("act('shared')", self.workbench_js)
        self.assertIn("openSharedCandidateSource(item)", self.index)
        self.assertIn("candidate.source_code === item.code", self.index)
        self.assertIn("剩余候选待确认", self.app_js)

    def test_shared_magnet_review_exposes_the_preserved_source_candidates(self):
        shared = self.index.split('<!-- Shared BTIH review', 1)[1].split('<!-- Leftover staged candidates', 1)[0]
        self.assertIn('@click="openSharedCandidateSource(item)"', shared)
        self.assertIn("candidate.source_code === item.code", shared)
        self.assertIn("(candidate.resource_id || 0) === (item.resource_id || 0)", shared)
        self.assertIn('@click="confirmSharedCandidates"', shared)
        self.assertIn("不会重新转存磁链", shared)
        self.assertIn("openSharedCandidateSource,", self.app_js)

    def test_video_library_preserves_two_browsing_modes_without_batch_controls(self):
        self.assertIn("videoViewMode", self.app_js)
        self.assertIn("setVideoViewMode", self.app_js)
        self.assertIn("cnmuse_video_view_mode", self.app_js)
        self.assertIn("展示方式", self.index)
        self.assertIn("海报", self.index)
        self.assertIn("列表", self.index)
        self.assertIn("videoViewMode === 'list'", self.index)
        self.assertIn("Dense browsing list. Workflow actions live in the intake workbench.", self.index)
        self.assertIn("class=\"grid grid-cols-1 sm:grid-cols-2", self.index)
        self.assertEqual(self.library.count('<span>入库处理</span>'), 2)
        self.assertNotIn("toggleVideoSelection", self.library)
        self.assertNotIn("selectedVideoCodes", self.library)

    def test_video_library_has_a_first_class_collection_filter_and_compact_control_deck(self):
        self.assertIn("selectQuickStatus('collection')", self.index)
        self.assertIn("stats.collection_videos", self.index)
        self.assertIn("videoFilter.media_type", self.app_js)
        self.assertIn("media_type: videoFilter.media_type", self.app_js)
        self.assertIn("片库视图", self.index)
        self.assertIn("grid grid-cols-1 sm:grid-cols-2 gap-2", self.index)

    def test_video_library_has_structured_studio_filter_badges_and_overview(self):
        self.assertIn("厂牌占比", self.index)
        self.assertIn("stats.library_studios", self.index)
        self.assertIn("stats.studios_updated_7d", self.index)
        self.assertIn("studio-share-track", self.index)
        self.assertNotIn("studioDistributionTotal", self.index)
        self.assertNotIn("studioDonutGradient", self.index)
        self.assertIn("videoFilter.studio_id", self.app_js)
        self.assertIn("fetch('/api/studios?limit=300')", self.app_js)
        self.assertIn("selectStudioFilter", self.app_js)
        self.assertIn("studioMenuOpen", self.index)
        self.assertIn("v.primary_studio", self.index)
        self.assertIn("studio-compact", self.css)

    def test_poster_badges_and_compact_rows_preserve_membership_and_pending_state(self):
        self.assertIn("poster-badge-stack", self.index)
        self.assertIn("poster-actor-slot", self.index)
        self.assertIn("poster-actor-badge", self.index)
        self.assertIn("video-list-shell apple-grouped-card", self.index)
        self.assertIn("video-list-primary-action", self.index)
        self.assertIn("video-list-more-button", self.index)
        self.assertIn(".poster-badge-stack", self.css)
        self.assertIn("grid-template-columns: 5.25rem minmax(0,1fr) auto", self.workbench_css)
        self.assertIn("-webkit-line-clamp: 1", self.css)
        self.assertIn("/* Compact media ledger: content leads, controls stay quiet and proportional. */", self.css)
        self.assertIn("@media (max-width: 520px)", self.workbench_css)
        self.assertIn("height: 1.875rem", self.css)
        self.assertIn("border: 0", self.css)
        self.assertNotIn("video-list-cover rounded-lg overflow-hidden bg-black", self.rows)
        self.assertNotIn("video-list-primary-action flex-1", self.rows)
        self.assertNotIn("video-list-primary-action min-w-[96px]", self.rows)
        self.assertIn('Emby 已入库', self.rows)
        self.assertIn('libraryIntakeMeta(v).pending', self.rows)

    def test_frontend_motion_and_failure_feedback_remain_scoped_and_reduced_motion_safe(self):
        self.assertIn("animatedStats", self.app_js)
        self.assertIn("videoResultsAnimating", self.app_js)
        self.assertIn("content-refreshing", self.index)
        self.assertIn('name="log-row"', self.index)
        self.assertIn('intake-error-text', self.workbench_js)
        self.assertIn('role="alert"', self.workbench_js)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.css)
        self.assertIn("prefers-reduced-motion: reduce", self.workbench_css)

    def test_service_links_prefer_optional_public_addresses_and_emby_schedule_is_configurable(self):
        for key in ("cd2_public_url", "emby_public_url", "mdcng_public_url"):
            self.assertIn(f'settings.{key}', self.index)
        for computed_name in ("cd2ConsoleUrl", "embyConsoleUrl", "mdcConsoleUrl"):
            self.assertIn(computed_name, self.index)
            self.assertIn(computed_name, self.app_js)
        self.assertIn("preferredConsoleUrl", self.app_js)
        self.assertIn("定时全量比对媒体库", self.index)
        self.assertIn("settings.emby_sync_interval_minutes", self.index)
        self.assertIn('min="5" max="1440"', self.index)
        self.assertNotIn(':href="settings.cd2_server_url', self.index)
        self.assertNotIn(':href="settings.emby_server_url', self.index)
        self.assertNotIn(':href="settings.mdcng_server_url', self.index)

    def test_both_library_modes_are_read_only_and_keep_the_workbench_handoff_on_mobile(self):
        posters = self.index.split("<!-- Cinema Posters Grid", 1)[1].split("<!-- ==================== TAB 3", 1)[0]
        for surface in (posters, self.rows):
            self.assertNotIn("toggleVideoSelection", surface)
            self.assertNotIn("selectedVideoCodes", surface)
            self.assertNotIn('role="checkbox"', surface)
            self.assertNotIn("openCollectionReview(v)", surface)
            self.assertNotIn("refreshCover(v)", surface)
            self.assertNotIn("openVideoStatusEditor(v)", surface)
            self.assertIn("openWorkbench({code:v.code})", surface)
            self.assertIn("copyText(v.magnet)", surface)
            self.assertIn("toggleActionMenu(v.code)", surface)
        self.assertIn("grid-column: 1 / -1", self.workbench_css)
        self.assertIn("grid-template-columns: 4.75rem minmax(0,1fr)", self.workbench_css)

    def test_batch_transfer_and_inspection_are_owned_by_the_guarded_workbench(self):
        for retired in ('toggleAllVisibleVideos', '全选当前页', '批量转存', '批量整理', '删除未转存'):
            self.assertNotIn(retired, self.library)
        self.assertIn('全选本页可批量处理的影片', self.workbench_js)
        self.assertIn("queue('submit')", self.workbench_js)
        self.assertIn("queue('inspect')", self.workbench_js)
        self.assertIn("'/api/workbench/queue'", self.workbench_js)
        self.assertIn("items.filter(item => eligible(item, action))", self.workbench_js)
        self.assertIn('保留串行发布、重复保护和共享资源审核', self.workbench_js)
        self.assertIn("item.media_type !== 'collection'", self.workbench_js)
        self.assertIn("!item.active_job", self.workbench_js)

    def test_collection_setting_shows_actual_example_and_watch_tree_boundary(self):
        self.assertIn("合集、分集与主视频审核", self.index)
        self.assertIn("collectionFolderPreview", self.index)
        self.assertIn("settings.mdcng_part_suffix_template", self.index)
        self.assertIn("partSuffixPreview", self.index)
        self.assertIn("MDC-NG 监控：{{ mdcSuggestedWatchDir }}", self.index)
        self.assertIn("支持变量", self.index)

    def test_success_toast_uses_solid_high_contrast_surface(self):
        self.assertIn("cnmuse-toast-success", self.index)
        self.assertNotIn("border apple-glass", self.index)
        self.assertIn(".cnmuse-toast-success", self.css)
        self.assertIn("background-color: #14532d", self.css)
        self.assertIn("color: #f0fdf4", self.css)
        self.assertIn('role="status"', self.index)

    def test_recent_work_dates_and_stable_library_clear_control(self):
        self.assertNotIn('最近更新的关注艺人', self.index)
        self.assertIn('最近更新的作品', self.index)
        self.assertIn('v-for="video in recentSubscribedVideos"', self.index)
        self.assertIn('@click="openRecentVideo(video)"', self.index)
        self.assertIn('stats.subscribed_actors > 0', self.index)
        self.assertIn('actor.latest_video_publish_time', self.index)
        self.assertIn('发布日期待核实', self.index)
        self.assertIn('ref="videoSearchInput"', self.index)
        self.assertIn('@click="clearVideoSearch"', self.index)
        self.assertIn('.video-library-search-clear { grid-area: 1 / 1;', self.css)
        self.assertIn('.video-library-search { flex-basis: 100%; }', self.css)
        self.assertNotIn('@click="videoFilter.q =', self.index)


if __name__ == "__main__":
    unittest.main()
