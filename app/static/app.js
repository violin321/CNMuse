    const { createApp, ref, reactive, onMounted, onBeforeUnmount, computed, watch, nextTick } = Vue;
    const _cnmuseModules = (typeof globalThis !== 'undefined' ? globalThis : window).CNMuseModules || {};
    const {
      themeList,
      subDateOptions,
      cd2AuthList,
      webhookChannelList,
      parseDeepLinkQuery,
      taskStatusOptions,
      taskStatusLabel,
      formatSubDateRange,
      formatFileSize,
      formatTime,
      formatWaitingSince,
      isSupportedResourceLink,
      transferOutcome,
      jobTypeLabel,
      jobDurationLabel,
      jobStatusLabel,
      jobResultLabel,
    } = _cnmuseModules.helpers;

    console.log('STARTING VUE SETUP...');
    const app = createApp({
      components: {
        'primary-resource-preview': {
          props: ['state', 'owner', 'previewUrl', 'cd2Url'],
          emits: ['load', 'preview', 'clear', 'error'],
          template: '#primary-resource-preview-template'
        }
      },
      setup() {
        const theme = ref(localStorage.getItem('cnmuse_theme') || 'dark');
        const themeMenuOpen = ref(false);
        const themeMenuRef = ref(null);
        const versionMenuOpen = ref(false);
        const versionMenuRef = ref(null);
        const {
          notifications,
          notificationLevels,
          notificationLevelLabel,
          formatDeliveryBadge,
          fetchNotifications,
          closeNotifications,
          openNotifications,
          notificationKeydown,
          filterNotifications,
          markNotificationsRead,
          deleteNotifications,
          retryNotificationDelivery,
          openNotificationTarget,
          disposeNotifications,
        } = _cnmuseModules.createNotificationsModule({
          isDisposed: () => pageDisposed,
          showToast: (...args) => showToast(...args),
          themeMenuOpen,
          versionMenuOpen,
          openWorkbench: (...args) => openWorkbench(...args),
          setTab: (tab) => { currentTab.value = tab; },
          fetchJobs: (...args) => fetchJobs(...args),
          fetchLogs: (...args) => fetchLogs(...args),
        });
        const {
          logs,
          includeLegacyLogs,
          logQuery,
          logModuleFilter,
          logLevelFilter,
          filteredLogs,
          formatLogMessage,
          copyAllLogs,
          fetchLogs,
          clearLogs,
          disposeLogs,
        } = _cnmuseModules.createLogsModule({
          copyText: (...args) => copyText(...args),
          showToast: (...args) => showToast(...args),
        });
        const {
          tasks,
          taskTotal,
          taskLoading,
          taskError,
          taskActors,
          taskFilter,
          selectedTaskIds,
          taskActorMenuOpen,
          taskActorMenuRef,
          selectedTaskCount,
          selectedTaskRows,
          selectedProtectedTaskCount,
          allVisibleTasksSelected,
          resetTaskSelection,
          fetchTaskActors,
          fetchTasks,
          debounceFetchTasks,
          selectTaskStatus,
          selectTaskActor,
          toggleTaskSelection,
          toggleAllVisibleTasks,
          batchReleaseTasks,
          batchDeleteTasks,
          releaseTask,
          retryTask,
          disposeTasks,
        } = _cnmuseModules.createTasksModule({
          showToast: (...args) => showToast(...args),
          fetchStats: (...args) => fetchStats(...args),
          fetchVideos: () => fetchVideos(videoFilter.page),
          getCurrentTab: () => currentTab.value,
          transferOutcome,
        });
        const versionInfo = reactive({
          name: 'CNMuse',
          version: '…',
          channel: 'stable',
          build: 'loading'
        });

        const currentThemeMeta = computed(() => {
          return themeList.find(t => t.id === theme.value) || themeList[0];
        });

        const currentTab = ref(typeof window !== 'undefined' && new URLSearchParams(window.location?.search || '').get('view') === 'workbench' ? 'tasks' : 'actors');
        const taskHistoryVisible = ref(false);
        const workbenchRequest = ref(null);
        const workbenchRevision = ref(0);
        const workbenchFromLibrary = ref(false);
        const openWorkbench = ({ actor = '', code = '', scope = '', stage = '' } = {}) => {
          taskHistoryVisible.value = false;
          if (currentTab.value !== 'tasks') workbenchFromLibrary.value = currentTab.value === 'videos';
          activeActionMenu.value = null;
          workbenchRequest.value = { actor, code, scope, stage, nonce: Date.now() };
          currentTab.value = 'tasks';
        };
        const openTaskHistory = (code = '') => {
          taskHistoryVisible.value = true;
          currentTab.value = 'tasks';
          taskFilter.q = typeof code === 'string' ? code : '';
          taskFilter.actor = ''; taskFilter.status = 'all'; taskFilter.page = 1;
          fetchTasks(1); ensureRead('taskActors', fetchTaskActors);
        };
        const handleWorkbenchAction = async (action, video, meta = null) => {
          if (action === 'attribution') return openAttributionReview(video, '', '', meta?.queueCodes || []);
          if (action === 'review') return openCollectionReview(video);
          if (action === 'resources') return openSourceResources(video);
          if (action === 'publication') return openSupplementPublication(video, null, video.supplement_publish_batch_id || 0);
          if (action === 'preview') return openWorkbenchPreview(video);
          if (action === 'organize') return organizeVideo(video);
          if (action === 'short-code') return openMdcShortCodeReview(video);
          if (action === 'archive') return archiveCollection(video);
          if (action === 'delete') return deleteVideo(video);
          if (action === 'refresh-cover') return refreshCover(video);
          if (action === 'organize-all') return organizeAllVideos();
          if (action === 'clean-actor') return deleteActorFromLibrary(video.actor);
          if (action === 'jobs') { currentTab.value = 'logs'; fetchJobs(); fetchLogs(); return; }
          if (action === 'replace-resource') return openResourceReplacement(video);
          if (action === 'shared') return openSharedResource(video);
          if (action === 'group-review') return openSharedResource(video, 'group');
          if (action === 'magnet') return openVideoMagnetEditor(video);
          if (action === 'status') return openVideoStatusEditor(video);
          if (action === 'mark-duplicate') return markVideoDuplicateCovered(video);
          if (action === 'unmark-duplicate') return unmarkVideoDuplicateCovered(video);
          if (action === 'help') return openHelpWiki(video?.topic || 'quickstart');
          if (action === 'settings') { currentTab.value = 'settings'; return; }
          if (action === 'library') {
            if (workbenchFromLibrary.value) { currentTab.value = 'videos'; return; }
            videoFilter.q = video.code; videoFilter.actor = ''; videoFilter.studio_id = '';
            videoFilter.pipeline_status = 'all'; videoFilter.subscription_stage = 'all';
            videoFilter.status = 'all'; videoFilter.emby_status = 'all';
            videoFilter.screenshot_cache = 'all';
            videoFilter.resource_attention = 'all';
            videoFilter.media_type = 'all'; videoFilter.date_range = 'all'; videoFilter.page = 1;
            currentTab.value = 'videos';
          }
        };
        let pageMounted = false;
        let pageDisposed = false;
        // Cache only view metadata, never queue state or a filtered result list.
        const lazyReads = new Map();
        const ensureRead = (key, loader, ttl = 60000) => {
          const entry = lazyReads.get(key) || { loadedAt: null, pending: null, revision: 0, pendingRevision: 0 };
          lazyReads.set(key, entry);
          if (entry.pending) return entry.pendingRevision === entry.revision ? entry.pending
            : entry.pending.then(() => ensureRead(key, loader, ttl));
          if (entry.loadedAt !== null && Date.now() - entry.loadedAt < ttl) return Promise.resolve();
          if (pageDisposed) return Promise.resolve();
          const revision = entry.revision;
          entry.pendingRevision = revision;
          entry.pending = Promise.resolve().then(loader).then(ok => {
            if (ok !== false && revision === entry.revision) entry.loadedAt = Date.now();
          }).finally(() => { entry.pending = null; });
          return entry.pending;
        };
        const invalidateMetadata = () => {
          for (const [key, entry] of lazyReads) if (key !== 'settings' && key !== 'account') {
            entry.loadedAt = null;
            entry.revision++;
          }
        };
        const actorProfile = reactive({ id: null, data: null, loading: false, error: '', scope: 'pending', stage: 'all', page: 1 });
        const {
          actorIdentity,
          actorIdentityDialogRef,
          actorIdentityAliases,
          actorIdentitySources,
          actorIdentitySourceCount,
          actorIdentitySourceUrl,
          actorIdentityMergeIds,
          actorIdentityReady,
          resetActorIdentitySearch,
          closeActorIdentity,
          readActorIdentity,
          openActorIdentity,
          searchActorIdentity,
          selectActorIdentityTarget,
          selectActorIdentityPrimary,
          previewActorIdentity,
          previewActorIdentityDetach,
          cancelActorIdentityPreview,
          confirmActorIdentity,
          actorIdentityKeydown,
          disposeActorIdentity,
        } = _cnmuseModules.createActorIdentityModule({
          actorProfile,
          bumpWorkbenchRevision: () => { workbenchRevision.value++; },
          refreshAfterIdentityChange: () => Promise.allSettled([
            fetchActors(actorFilter.page),
            fetchLibraryActors(),
            fetchSubscribedActors(),
            fetchTaskActors(),
            fetchStats(),
          ]),
          openActorProfile: (...args) => openActorProfile(...args),
          showToast: (...args) => showToast(...args),
        });
        const screenshotViewer = reactive({ show: false, sources: [], index: 0, localCover: '', failed: false, loading: false });
        const screenshotDialogRef = ref(null);
        const currentScreenshot = computed(() => screenshotViewer.sources[screenshotViewer.index] || null);
        const openScreenshotViewer = (sources, localCover = '') => {
          if (!sources?.length) return;
          screenshotViewer.sources = sources;
          screenshotViewer.index = 0;
          screenshotViewer.localCover = localCover || '';
          screenshotViewer.failed = false;
          screenshotViewer.loading = true;
          screenshotViewer.show = true;
        };
        const viewVideoScreenshots = (video) => {
          if (!video?.external_screenshots?.length) return;
          openScreenshotViewer(video.external_screenshots, video.cover_url);
        };
        const closeScreenshotViewer = () => { screenshotViewer.show = false; screenshotViewer.sources = []; };
        const stepScreenshot = (step) => {
          screenshotViewer.index = (screenshotViewer.index + step + screenshotViewer.sources.length) % screenshotViewer.sources.length;
          screenshotViewer.failed = false;
          screenshotViewer.loading = true;
        };
        const onScreenshotKeydown = (event) => {
          if (!screenshotViewer.show) return;
          if (event.key === 'Escape') {
            event.preventDefault();
            event.stopImmediatePropagation();
            closeScreenshotViewer();
          } else if (event.key === 'Tab') {
            const panel = screenshotDialogRef.value;
            if (!panel) return;
            const controls = [...panel.querySelectorAll('button:not(:disabled), a[href]')]
              .filter(node => node.tabIndex >= 0 && node.getClientRects().length);
            const first = controls[0], last = controls[controls.length - 1];
            if (!first) { event.preventDefault(); panel.focus(); return; }
            if (event.shiftKey && (document.activeElement === first || document.activeElement === panel || !panel.contains(document.activeElement))) {
              event.preventDefault(); last.focus();
            } else if (!event.shiftKey && (document.activeElement === last || !panel.contains(document.activeElement))) {
              event.preventDefault(); first.focus();
            }
          }
        };

        let releaseScreenshotDialog = () => {};
        watch(() => screenshotViewer.show, (open) => {
          releaseScreenshotDialog();
          releaseScreenshotDialog = () => {};
          if (!open) return;
          const previousFocus = document.activeElement;
          const root = document.getElementById('app');
          const wasInert = root?.inert;
          const overflow = document.body.style.overflow;
          document.body.style.overflow = 'hidden';
          if (root) root.inert = true;
          screenshotDialogRef.value?.focus({ preventScroll: true });
          releaseScreenshotDialog = () => {
            document.body.style.overflow = overflow;
            if (root) root.inert = wasInert;
            if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
          };
        }, { flush: 'post' });

        let actorProfileRequest = 0;
        const actorProfileStages = [
          { id: 'missing_magnet', label: '缺少磁力' },
          { id: 'awaiting_transfer', label: '待转存' },
          { id: 'transfer_failed', label: '转存失败' },
          { id: 'awaiting_file', label: '待落盘' },
          { id: 'awaiting_mdc', label: '待刮削' },
          { id: 'mdc_failed', label: '刮削失败' },
          { id: 'awaiting_emby', label: '待入库核验' },
          { id: 'review', label: '待核验' }
        ];
        
        const tabs = [
          { id: 'actors', name: '艺人名录', icon: 'icon-users', activeIcon: 'icon-users' },
          { id: 'videos', name: '影视片库', icon: 'icon-film', activeIcon: 'icon-film' },
          { id: 'tasks', name: '入库工作台', icon: 'icon-download', activeIcon: 'icon-cloud-download' },
          { id: 'settings', name: '系统配置', icon: 'icon-settings', activeIcon: 'icon-settings' },
          { id: 'logs', name: '活动日志', icon: 'icon-terminal', activeIcon: 'icon-terminal' }
        ];

        const activeTabInfo = computed(() => {
          switch(currentTab.value) {
            case 'actors': return actorProfile.id ? { title: '艺人追踪', subtitle: actorProfile.data?.actor?.name || '订阅范围与入库进度' } : { title: '艺人名录', subtitle: '关注与演员作品更新' };
            case 'videos': return { title: '影视片库', subtitle: '查找作品、浏览预览与入库状态' };
            case 'tasks': return { title: '入库工作台', subtitle: '订阅 → 转存 → 刮削 → 入库' };
            case 'settings': return { title: '系统设置', subtitle: '服务地址与自动化配置' };
            case 'logs': return { title: '活动日志', subtitle: '实时抓取与转存事件明细' };
            default: return { title: 'CNMuse', subtitle: '' };
          }
        });

        const subscribedActorsList = computed(() => {
          return (actors.value || []).filter(a => a.is_subscribed);
        });

        const filterByActorDirect = (actName) => {
          currentTab.value = 'videos';
          selectActorFilter(actName);
        };

        watch(currentTab, (newTab) => {
          if (newTab !== 'actors' && actorProfile.id) closeActorProfile();
          if (pageMounted) {
            loadTab(newTab);
            scheduleLogPoll();
          }
        });

        const stats = ref({});
        const animatedStats = reactive({
          total_actors: 0,
          total_videos: 0,
          total_downloads: 0,
          in_emby_videos: 0
        });
        const metricAnimationFrames = new Map();
        const browserWindow = typeof window !== 'undefined' ? window : null;
        const scheduleFrame = typeof requestAnimationFrame === 'function'
          ? requestAnimationFrame
          : (callback) => setTimeout(() => callback(Date.now()), 16);
        const cancelFrame = typeof cancelAnimationFrame === 'function' ? cancelAnimationFrame : clearTimeout;
        const reducedMotion = Boolean(browserWindow?.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
        const animateMetric = (key, targetValue) => {
          const target = Math.max(0, Number(targetValue || 0));
          const current = Number(animatedStats[key] || 0);
          const previousFrame = metricAnimationFrames.get(key);
          if (previousFrame) cancelFrame(previousFrame);
          if (reducedMotion || current === target) {
            animatedStats[key] = target;
            return;
          }
          const startedAt = performance.now();
          const duration = 520;
          const step = (now) => {
            const progress = Math.min(1, (now - startedAt) / duration);
            const eased = 1 - Math.pow(1 - progress, 4);
            animatedStats[key] = Math.round(current + (target - current) * eased);
            if (progress < 1) {
              metricAnimationFrames.set(key, scheduleFrame(step));
            } else {
              metricAnimationFrames.delete(key);
            }
          };
          metricAnimationFrames.set(key, scheduleFrame(step));
        };
        watch(stats, (next) => {
          Object.keys(animatedStats).forEach(key => animateMetric(key, next?.[key]));
        });
        const actors = ref([]);
        const actorLoading = ref(false);
        const actorError = ref('');
        const actorSearchInput = ref(null);
        const actorTotal = ref(0);
        const actorFacets = ref({ all: 0, active: 0, featured: 0, long_tail: 0, new: 0, empty: 0 });
        const actorSegments = [
          { id: 'active', label: '有作品', icon: 'icon-film' },
          { id: 'featured', label: '高频', icon: 'icon-flame' },
          { id: 'long_tail', label: '长尾', icon: 'icon-sparkles' },
          { id: 'new', label: '近 7 天新增', icon: 'icon-timer' },
          { id: 'empty', label: '暂无作品', icon: 'icon-folder-open' },
          { id: 'all', label: '全部', icon: 'icon-layers' }
        ];
        const actorFilter = reactive({ q: '', subscribed_only: false, segment: 'active', sort: 'count_desc', page: 1, limit: 30 });
        const actorSortMenuOpen = ref(false);
        const actorSortMenuRef = ref(null);
        const actorSortOptions = [
          { value: 'count_desc', label: '作品数最多' },
          { value: 'latest_video_desc', label: '最新发片' },
          { value: 'local_count_desc', label: '本地收录最多' },
          { value: 'synced_desc', label: '最近同步' },
          { value: 'name_asc', label: '按姓名 A→Z' },
        ];
        const currentActorSortLabel = computed(() => (actorSortOptions.find(o => o.value === actorFilter.sort) || actorSortOptions[0]).label);
        const selectActorSort = (val) => {
          actorFilter.sort = val;
          actorSortMenuOpen.value = false;
          fetchActors(1);
        };

        const videos = ref([]);
        const studios = ref([]);
        const videoTotal = ref(0);
        const videoLoading = ref(false);
        const videoSearchInput = ref(null);
        const videoResultsAnimating = ref(false);
        let videoResultsAnimationTimer = null;
        const animateVideoResults = () => {
          if (reducedMotion) return;
          videoResultsAnimating.value = false;
          scheduleFrame(() => {
            videoResultsAnimating.value = true;
            clearTimeout(videoResultsAnimationTimer);
            videoResultsAnimationTimer = setTimeout(() => {
              videoResultsAnimating.value = false;
            }, 260);
          });
        };
        // Keep the poster grid as the familiar default.  Bulk selection is
        // intentionally scoped to the denser list view so the poster cards
        // remain focused on browsing rather than looking like a spreadsheet.
        let savedVideoViewMode = 'grid';
        try { savedVideoViewMode = localStorage.getItem('cnmuse_video_view_mode'); } catch (_) {}
        const videoViewMode = ref(savedVideoViewMode === 'list' ? 'list' : 'grid');
        const videoBatchBusy = ref(false);
        const selectedVideoCodes = reactive(new Set());
        const selectedVideoCount = computed(() => selectedVideoCodes.size);
        const selectedVideoRows = computed(() => videos.value.filter(video => selectedVideoCodes.has(video.code)));
        const allVisibleVideosSelected = computed(() =>
          videos.value.length > 0 && videos.value.every(video => selectedVideoCodes.has(video.code))
        );
        const videoFilter = reactive({
          q: '',
          actor: '',
          studio_id: '',
          status: 'all',
          pipeline_status: 'all',
          subscription_stage: 'all',
          media_type: 'all',
          emby_status: 'all',
          screenshot_cache: 'all',
          resource_attention: 'all',
          sort_by: 'publish_time_desc',
          date_range: 'all',
          page: 1,
          limit: 15
        });

        const subscribeModal = reactive({
          show: false,
          actor: null,
          startDateMode: 'today',
          customDate: new Date().toISOString().split('T')[0],
          backfillHistory: true,
          saving: false
        });

        const openSubscribeModal = (actor) => {
          subscribeModal.actor = actor;
          if (actor.is_subscribed && actor.subscription_start_date) {
            if (['today', '30_days', '90_days', 'all'].includes(actor.subscription_start_date)) {
              subscribeModal.startDateMode = actor.subscription_start_date;
            } else {
              subscribeModal.startDateMode = 'custom';
              subscribeModal.customDate = actor.subscription_start_date;
            }
          } else {
            subscribeModal.startDateMode = 'today';
            subscribeModal.customDate = new Date().toISOString().split('T')[0];
          }
          subscribeModal.backfillHistory = !actor.is_subscribed || actor.history_status === 'failed';
          subscribeModal.show = true;
        };

        const confirmSubscribe = async () => {
          if (!subscribeModal.actor || subscribeModal.saving) return;
          const actor = subscribeModal.actor;
          const mode = subscribeModal.startDateMode;
          const startDate = mode === 'custom' ? subscribeModal.customDate : mode;

          subscribeModal.saving = true;
          try {
            const resp = await fetch('/api/actors/' + encodeURIComponent(actor.name) + '/subscribe', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ subscribed: true, start_date: startDate, backfill_history: subscribeModal.backfillHistory })
            });
            const data = await resp.json();
            if (!resp.ok || !data.success) throw new Error(data.detail || '服务拒绝关注');
            actor.is_subscribed = 1;
            actor.subscription_start_date = data.subscription_start_date;
            const syncJobs = noteActorSourceJobs(data, 'jobs', 'sync_actor', actor.name);
            const backfillJobs = noteActorSourceJobs(data, 'backfill_jobs', 'backfill_actor', actor.name);
            if (backfillJobs.length) {
              actor.history_status = 'queued';
              actor.history_result = null;
            }
            subscribeModal.show = false;
            const sourceCount = Number(data.source_count) || actorIdentitySourceCount(actor);
            const sourceLabel = sourceCount > 1 ? '的 ' + sourceCount + ' 个来源' : '';
            showToast(backfillJobs.length
              ? '已关注「' + actor.name + '」' + sourceLabel + '；历史补录已排队；符合范围的作品将在补录完成后逐部转存'
              : '已关注「' + actor.name + '」' + sourceLabel + '；转存范围已保存' + (syncJobs.length ? '，来源同步已排队' : ''), 'success');
            fetchStats();
            fetchActors(actorFilter.page);
            fetchLibraryActors();
            fetchSubscribedActors();
            fetchJobs();
            if (actorProfile.id === actor.id) fetchActorProfile(actorProfile.page);
          } catch(e) {
            showToast('关注失败: ' + e.message, 'error');
          } finally {
            subscribeModal.saving = false;
          }
        };

        const confirmUnsubscribe = async (actor) => {
          try {
            const resp = await fetch('/api/actors/' + encodeURIComponent(actor.name) + '/subscribe', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ subscribed: false })
            });
            const data = await resp.json();
            if (data.success) {
              actor.is_subscribed = 0;
              actor.subscription_start_date = null;
              subscribeModal.show = false;
              showToast('已取消关注「' + actor.name + '」', 'info');
              fetchStats();
              fetchLibraryActors();
              fetchSubscribedActors();
              if (actorProfile.id === actor.id) fetchActorProfile(actorProfile.page);
            }
          } catch(e) {
            showToast('操作失败: ' + e, 'error');
          }
        };

        const backfillStatusText = (actor) => {
          if (actor?.identity_sources?.length > 1) return actor.identity_sources
            .map(source => source.name + '：' + backfillStatusText(source)).join('；');
          const job = backgroundJobs.value.find(j => j.job_type === 'backfill_actor' && j.payload?.name === actor.name);
          const status = job?.status || actor.history_status;
          let result = job?.result;
          if (!result && actor.history_result) {
            try { result = typeof actor.history_result === 'string' ? JSON.parse(actor.history_result) : actor.history_result; } catch (_) { /* old malformed result */ }
          }
          const scanned = result?.pages_scanned || actor.history_pages_scanned || 0;
          const listed = result?.listed_count || actor.history_listed_count || 0;
          const last = result?.last_page || actor.history_last_page || 0;
          if (status === 'queued') return '补录排队中';
          if (status === 'running') return `补录中 · ${scanned}/${last || '…'} 页 · ${listed} 条`;
          if (status === 'failed') return `未完成 · 已扫 ${scanned} 页 · 可重试`;
          if ((status === 'success' && result?.history_complete) || actor.history_complete) return '已扫至末页 · ' + scanned + ' 页 · ' + listed + ' 条' + (result?.transfer_queued ? ' · 已排队转存 ' + result.transfer_queued + ' 部' : '');
          if (scanned) return `补录断点 · ${scanned} 页 · ${listed} 条`;
          return '尚未补录全部历史';
        };

        const reconcileStatusText = (actor) => {
          if (actor?.identity_sources?.length > 1) return actor.identity_sources
            .map(source => source.name + '：' + reconcileStatusText(source)).join('；');
          const job = backgroundJobs.value.find(j => j.job_type === 'reconcile_actor' && j.payload?.name === actor.name);
          const status = job?.status || actor.reconcile_status;
          if (status === 'queued') return '全量对账排队中';
          if (status === 'running') return '全量对账进行中';
          if (status === 'failed') return '对账未完成 · 见后台任务';
          return actor.last_reconciled_at ? '已完成全量对账' : '尚未执行';
        };

        const {
          settings,
          settingsLoaded,
          settingsLoading,
          networkTest,
          mcpInfo,
          mcpLoading,
          mcpClientTab,
          showMcpDoc,
          mcpTestStatus,
          accountInfo,
          accountForm,
          accountSaving,
          embyStatus,
          cd2AuthMenuOpen,
          cd2AuthMenuRef,
          currentCd2AuthMeta,
          selectCd2AuthType,
          webhookMenuOpen,
          webhookMenuRef,
          notificationChannels,
          notificationEventGroups,
          expandedNotificationChannels,
          testingNotificationChannel,
          enabledNotificationChannelsSummary,
          toggleNotificationChannel,
          toggleChannelEventGroup,
          toggleChannelExpand,
          currentWebhookMeta,
          selectWebhookType,
          webhookUrl,
          mdcSuggestedWatchDir,
          mdcSuggestedKeyword,
          collectionFolderPreview,
          cd2DestFolderPreview,
          cd2StagingFolderPreview,
          cd2StagingWarnings,
          isLoopbackUrl,
          partSuffixPreview,
          fetchMcpInfo,
          fetchSettings,
          fetchVersion,
          fetchAccount,
          updateAccountCredentials,
          saveSettings,
          testNetwork,
          clearNetworkProxy,
          normalizeSourceUrls,
          testMcp,
          testCD2,
          testMDC,
          testEmby,
          syncEmby,
          testNotification,
        } = _cnmuseModules.createSettingsModule({
          versionInfo,
          showToast: (...args) => showToast(...args),
          fetchStats: (...args) => fetchStats(...args),
          noteQueuedJob: (...args) => noteQueuedJob(...args),
          refreshCatalog: () => {
            fetchActors(actorFilter.page);
            fetchVideos(videoFilter.page);
          },
        });

        const SETUP_GUIDE_STORAGE_KEY = 'cnmuse_setup_guide_dismissed';
        const readSetupGuideDismissed = () => {
          try {
            return typeof localStorage !== 'undefined' && localStorage.getItem(SETUP_GUIDE_STORAGE_KEY) === '1';
          } catch (_) {
            return false;
          }
        };
        const setupGuideDismissed = ref(readSetupGuideDismissed());
        const setupGuideOptionalOpen = ref(false);
        const highlightedSettingSection = ref('');
        let highlightSectionTimer = null;

        const dismissSetupGuide = () => {
          setupGuideDismissed.value = true;
          try {
            if (typeof localStorage !== 'undefined') localStorage.setItem(SETUP_GUIDE_STORAGE_KEY, '1');
          } catch (_) {}
        };

        const reopenSetupGuide = () => {
          setupGuideDismissed.value = false;
          try {
            if (typeof localStorage !== 'undefined') localStorage.removeItem(SETUP_GUIDE_STORAGE_KEY);
          } catch (_) {}
          currentTab.value = 'actors';
          actorProfile.id = null;
        };

        const jumpToSettingSection = async (sectionId) => {
          currentTab.value = 'settings';
          if (!settingsLoaded.value) {
            await ensureRead('settings', fetchSettings, Infinity);
          }
          await nextTick();
          if (typeof document === 'undefined') return;
          const el = document.getElementById(sectionId);
          if (el && typeof el.scrollIntoView === 'function') {
            el.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
          highlightedSettingSection.value = '';
          clearTimeout(highlightSectionTimer);
          await nextTick();
          highlightedSettingSection.value = sectionId;
          highlightSectionTimer = setTimeout(() => {
            if (highlightedSettingSection.value === sectionId) highlightedSettingSection.value = '';
          }, 2000);
        };

        const setupChecklist = computed(() => {
          const r = stats.value?.setup_readiness || {};
          const s = settingsLoaded.value ? (settings.value || {}) : null;
          const totalActors = Number(stats.value?.total_actors || 0);
          const subscribedActors = Number(stats.value?.subscribed_actors || 0);

          const sourceConfigured = s ? Boolean((s.base_url || '').trim()) : Boolean(r.source_configured);
          const sourceDone = sourceConfigured && (Boolean(networkTest.result?.success) || totalActors > 0);
          const actorSynced = totalActors > 0;
          const actorDone = actorSynced && subscribedActors > 0;
          const cd2AuthOk = s
            ? ((s.cd2_auth_type || 'token') === 'token'
                ? Boolean((s.cd2_token || '').trim() || s.cd2_token_configured)
                : Boolean((s.cd2_username || '').trim() && ((s.cd2_password || '').trim() || s.cd2_password_configured)))
            : Boolean(r.cd2_configured);
          const cd2Done = s
            ? Boolean((s.cd2_server_url || '').trim() && (s.cd2_dest_folder || '').trim() && cd2AuthOk)
            : Boolean(r.cd2_configured);

          const stagingDone = s ? Boolean((s.cd2_staging_folder || '').trim()) : Boolean(r.staging_configured);
          const mdcngDone = s ? s.mdcng_enabled === 'true' : Boolean(r.mdcng_enabled);
          const embyDone = s
            ? Boolean((s.emby_server_url || '').trim() && ((s.emby_api_key || '').trim() || s.emby_api_key_configured))
            : Boolean(r.emby_configured);
          const notifyDone = s
            ? Boolean((s.notify_channel || '').trim() && s.notify_channel !== 'none')
            : Boolean(r.notify_configured);

          const required = [
            {
              key: 'source',
              title: '1. 确认来源站点连通',
              desc: sourceDone
                ? '来源站点已可用'
                : (sourceConfigured ? '站点地址已填写，建议测试网络连通性（如需代理可一并配置）' : '填写当前可用的 Madouqu 来源地址并测试连通'),
              done: sourceDone,
              actionLabel: sourceDone ? '查看配置' : '去配置站点',
              sectionId: 'settings-source'
            },
            {
              key: 'actors',
              title: '2. 同步艺人名录并关注 1 位艺人',
              desc: actorDone
                ? `已收录 ${totalActors} 位艺人，已关注 ${subscribedActors} 位`
                : (actorSynced ? `已同步 ${totalActors} 位艺人，点击任意艺人卡片右上角星标即可关注` : '从来源站拉取艺人标签，之后即可按订阅起始日期自动追踪新作'),
              done: actorDone,
              actionLabel: actorSynced ? '浏览艺人' : '立即同步名录',
              actionType: actorSynced ? 'scroll-actors' : 'sync-actors'
            },
            {
              key: 'cd2',
              title: '3. 配置 CloudDrive2 离线转存',
              desc: cd2Done
                ? 'CD2 地址、路径模板与凭据已配置，建议先用单部作品试转存'
                : '填写 CD2 内网地址、目标网盘路径模板与 Token / 账号，并点击测试连接',
              done: cd2Done,
              actionLabel: cd2Done ? '查看 CD2' : '去配置 CD2',
              sectionId: 'settings-cd2'
            }
          ];

          const optional = [
            { key: 'staging', title: 'CD2 暂存区（推荐）', desc: '先下载到监控目录外，确认主视频再发布', done: stagingDone, sectionId: 'settings-cd2' },
            { key: 'mdcng', title: 'MDC-NG 刮削协同', desc: '配置监控目录与 NFO 归属保护', done: mdcngDone, sectionId: 'settings-mdcng' },
            { key: 'emby', title: 'Emby 入库核验', desc: '区分“已提交转存”与“真实入库”', done: embyDone, sectionId: 'settings-emby' },
            { key: 'notify', title: '消息通知推送', desc: '新片收录与入库状态实时通知', done: notifyDone, sectionId: 'settings-notify' }
          ];

          const completedRequired = required.filter(item => item.done).length;
          const allRequiredDone = completedRequired === required.length;
          const statsReady = stats.value && typeof stats.value.total_actors !== 'undefined';
          const visible = statsReady && !setupGuideDismissed.value && (!allRequiredDone || setupGuideOptionalOpen.value);

          return {
            required,
            optional,
            completedRequired,
            totalRequired: required.length,
            allRequiredDone,
            visible
          };
        });

        const resetActorFilters = () => {
          actorFilter.q = '';
          actorFilter.subscribed_only = false;
          actorFilter.segment = 'all';
          actorFilter.sort = 'count_desc';
          fetchActors(1);
        };

        const runSetupStepAction = (step) => {
          if (!step) return;
          if (step.sectionId) {
            jumpToSettingSection(step.sectionId);
          } else if (step.actionType === 'sync-actors') {
            triggerRefreshActors();
          } else if (step.actionType === 'scroll-actors') {
            if (typeof document !== 'undefined') {
              const el = document.getElementById('actor-directory-list');
              if (el && typeof el.scrollIntoView === 'function') {
                el.scrollIntoView({ behavior: 'smooth', block: 'start' });
              }
            }
          }
        };

        // Browser links may use a public reverse-proxy URL while backend automation
        // keeps talking to the private/LAN service address.
        const preferredConsoleUrl = (publicUrl, privateUrl, fallback = '') => {
          return String(publicUrl || '').trim() || String(privateUrl || '').trim() || fallback;
        };
        const cd2ConsoleUrl = computed(() => preferredConsoleUrl(
          settings.value?.cd2_public_url, settings.value?.cd2_server_url
        ));
        const embyConsoleUrl = computed(() => preferredConsoleUrl(
          settings.value?.emby_public_url, settings.value?.emby_server_url
        ));
        const mdcConsoleUrl = computed(() => preferredConsoleUrl(
          settings.value?.mdcng_public_url, settings.value?.mdcng_server_url, ''
        ));

        const libraryActors = ref([]);
        const actorMenuOpen = ref(false);
        const studioMenuOpen = ref(false);

        const fetchLibraryActors = async () => {
          try {
            const res = await fetch('/api/videos/actors');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            libraryActors.value = data.actors || [];
            return true;
          } catch(e) {
            console.error(e);
            return false;
          }
        };
        const actorDropdownQuery = ref('');
        const filteredLibraryActors = computed(() => {
          const q = (actorDropdownQuery.value || '').trim().toLowerCase();
          if (!q) return libraryActors.value;
          return libraryActors.value.filter(a => (a.actor_name || '').toLowerCase().includes(q));
        });

        const fetchStudios = async () => {
          try {
            const res = await fetch('/api/studios?limit=300');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            studios.value = data.studios || [];
            return true;
          } catch(e) {
            console.error(e);
            return false;
          }
        };
        const studioDropdownQuery = ref('');
        const filteredStudios = computed(() => {
          const q = (studioDropdownQuery.value || '').trim().toLowerCase();
          if (!q) return studios.value;
          return studios.value.filter(studio => (studio.name || '').toLowerCase().includes(q));
        });
        const selectedStudio = computed(() => {
          const selectedId = Number(videoFilter.studio_id || 0);
          return studios.value.find(studio => Number(studio.id) === selectedId) || null;
        });
        const studioPalette = ['#ff375f', '#ff9f0a', '#30d158', '#0a84ff', '#bf5af2'];
        const studioDistribution = computed(() => {
          const populated = studios.value
            .map(studio => ({ ...studio, count: Number(studio.library_video_count || 0) }))
            .filter(studio => studio.count > 0)
            .sort((a, b) => b.count - a.count);
          const total = populated.reduce((sum, studio) => sum + studio.count, 0);
          if (!total) return [];
          const top = populated.slice(0, 5).map((studio, index) => ({
            id: Number(studio.id),
            name: studio.name,
            count: studio.count,
            percent: studio.count / total * 100,
            color: studioPalette[index]
          }));
          const otherCount = populated.slice(5).reduce((sum, studio) => sum + studio.count, 0);
          if (otherCount) {
            top.push({ id: null, name: '其他厂牌', count: otherCount, percent: otherCount / total * 100, color: '#8e8e93' });
          }
          return top;
        });
        const allSubscribedActors = ref([]);
        const recentSubscribedVideos = ref([]);
        const recentVideosLoading = ref(false);
        const recentVideosError = ref('');
        let recentVideosRead = null;
        const fetchRecentSubscribedVideos = () => {
          if (recentVideosRead) return recentVideosRead;
          recentVideosLoading.value = true;
          recentVideosError.value = '';
          recentVideosRead = (async () => {
            try {
              const res = await fetch('/api/videos/recent-subscribed?limit=3');
              if (!res.ok) throw new Error('HTTP ' + res.status);
              recentSubscribedVideos.value = (await res.json()).videos || [];
              return true;
            } catch (error) {
              recentVideosError.value = '最近作品加载失败，请重试。';
              return false;
            } finally {
              recentVideosLoading.value = false;
              recentVideosRead = null;
            }
          })();
          return recentVideosRead;
        };
        const openRecentVideo = (video) => {
          // A previous library filter must not hide the selected work.
          Object.assign(videoFilter, { q: video.code, actor: '', studio_id: '',
            status: 'all', pipeline_status: 'all', subscription_stage: 'all',
            media_type: 'all', emby_status: 'all', screenshot_cache: 'all', date_range: 'all',
            sort_by: 'publish_time_desc', page: 1 });
          currentTab.value = 'videos';
          return fetchVideos(1);
        };
        const fetchSubscribedActors = async ({ recentOnly = false, allOnly = false } = {}) => {
          try {
            const reads = [];
            if (!recentOnly) reads.push(fetch('/api/actors?subscribed_only=true&limit=100').then(async res => {
              if (!res.ok) throw new Error('关注艺人列表加载失败');
              allSubscribedActors.value = (await res.json()).actors || [];
            }));
            if (!allOnly) reads.push(fetchRecentSubscribedVideos());
            return (await Promise.all(reads)).every(result => result !== false);
          } catch(e) {
            console.error(e);
            return false;
          }
        };
        const sortMenuOpen = ref(false);
        const timeMenuOpen = ref(false);
        const actorMenuRef = ref(null);
        const studioMenuRef = ref(null);
        const sortMenuRef = ref(null);
        const timeMenuRef = ref(null);
        const videoFilterMenuStyle = reactive({ actor: {}, studio: {}, sort: {}, time: {} });
        const videoFilterMenuRefs = { actor: actorMenuRef, studio: studioMenuRef, sort: sortMenuRef, time: timeMenuRef };
        const videoFilterMenuOpen = { actor: actorMenuOpen, studio: studioMenuOpen, sort: sortMenuOpen, time: timeMenuOpen };
        const positionVideoFilterMenu = (kind) => {
          const anchor = videoFilterMenuRefs[kind].value;
          if (!anchor) return;
          const bounds = anchor.getBoundingClientRect();
          const targetWidth = (kind === 'actor' || kind === 'studio')
            ? (window.matchMedia('(min-width: 640px)').matches ? 288 : 256)
            : (kind === 'sort' ? 208 : 176);
          const width = Math.min(targetWidth, window.innerWidth - 24);
          const left = Math.min(Math.max(bounds.left, 12), window.innerWidth - width - 12);
          videoFilterMenuStyle[kind] = { left: `${left - bounds.left}px`, right: 'auto' };
        };
        const toggleVideoFilterMenu = (kind) => {
          const opening = !videoFilterMenuOpen[kind].value;
          for (const item of Object.keys(videoFilterMenuOpen)) videoFilterMenuOpen[item].value = false;
          if (opening) {
            positionVideoFilterMenu(kind);
            videoFilterMenuOpen[kind].value = true;
          }
        };
        const repositionVideoFilterMenu = () => {
          for (const kind of Object.keys(videoFilterMenuOpen)) {
            if (videoFilterMenuOpen[kind].value) positionVideoFilterMenu(kind);
          }
        };
        const activeActionMenu = ref(null);
        const toggleActionMenu = (code) => {
          activeActionMenu.value = (activeActionMenu.value === code ? null : code);
        };

        const sortLabelMap = {
          publish_time_desc: '发布时间 (新 ➔ 旧)',
          publish_time_asc: '发布时间 (旧 ➔ 新)',
          created_at_desc: '最近收录入库',
          code_asc: '番号 A-Z',
          title_asc: '片名排序'
        };

        const timeLabelMap = {
          all: '全部时间',
          '7d': '近 7 天',
          '30d': '近 30 天',
          '90d': '近 3 个月',
          '1y': '近 1 年'
        };



        const selectActorFilter = (actName) => {
          videoFilter.actor = actName;
          actorMenuOpen.value = false;
          fetchVideos(1);
        };

        const selectStudioFilter = (studioId) => {
          videoFilter.studio_id = studioId || '';
          studioMenuOpen.value = false;
          fetchVideos(1);
        };

        const selectSortFilter = (sortKey) => {
          videoFilter.sort_by = sortKey;
          sortMenuOpen.value = false;
          fetchVideos(1);
        };

        const selectTimeFilter = (timeKey) => {
          videoFilter.date_range = timeKey;
          timeMenuOpen.value = false;
          fetchVideos(1);
        };

        const toggleCachedScreenshotsFilter = () => {
          videoFilter.screenshot_cache = videoFilter.screenshot_cache === 'cached' ? 'all' : 'cached';
          return fetchVideos(1);
        };

        const selectQuickStatus = (statusKey) => {
          videoFilter.pipeline_status = 'all';
          videoFilter.subscription_stage = 'all';
          videoFilter.media_type = statusKey === 'collection' ? 'collection' : 'all';
          if (statusKey === 'all') {
            videoFilter.emby_status = 'all';
            videoFilter.status = 'all';
          } else if (statusKey === 'in_emby') {
            videoFilter.emby_status = 'in_emby';
            videoFilter.status = 'all';
          } else if (statusKey === 'downloaded') {
            videoFilter.emby_status = 'all';
            videoFilter.status = 'success';
          } else if (statusKey === 'pending') {
            videoFilter.emby_status = 'all';
            videoFilter.status = 'pending';
          } else if (statusKey === 'collection') {
            videoFilter.emby_status = 'all';
            videoFilter.status = 'all';
          }
          fetchVideos(1);
        };

        const selectSubscriptionPendingFilter = () => {
          videoFilter.screenshot_cache = 'all';
          videoFilter.resource_attention = 'all';
          videoFilter.q = '';
          videoFilter.actor = '';
          videoFilter.studio_id = '';
          videoFilter.date_range = 'all';
          videoFilter.emby_status = 'all';
          videoFilter.status = 'all';
          videoFilter.media_type = 'all';
          videoFilter.pipeline_status = 'subscription_pending';
          videoFilter.subscription_stage = 'all';
          fetchVideos(1);
        };

        const toggleSubscriptionPendingFilter = () => {
          if (videoFilter.pipeline_status === 'subscription_pending') {
            videoFilter.pipeline_status = 'all';
            videoFilter.subscription_stage = 'all';
            fetchVideos(1);
          } else {
            selectSubscriptionPendingFilter();
          }
        };

        const selectSubscriptionStage = (stage) => {
          videoFilter.pipeline_status = 'subscription_pending';
          videoFilter.subscription_stage = stage;
          fetchVideos(1);
        };

        const subscriptionStageFilters = [
          { value: 'all', label: '全部环节', countKey: 'subscription_pending_videos' },
          { value: 'awaiting_transfer', label: '待转存', countKey: 'subscription_pending_awaiting_transfer' },
          { value: 'transfer_failed', label: '转存失败', countKey: 'subscription_pending_transfer_failed' },
          { value: 'awaiting_file', label: '待落盘', countKey: 'subscription_pending_awaiting_file' },
          { value: 'awaiting_mdc', label: '待刮削', countKey: 'subscription_pending_awaiting_mdc' },
          { value: 'awaiting_metadata', label: '待核验元数据', countKey: 'subscription_pending_awaiting_metadata' },
          { value: 'metadata_conflict', label: '元数据冲突', countKey: 'subscription_pending_metadata_conflict' },
          { value: 'mdc_failed', label: '刮削失败', countKey: 'subscription_pending_mdc_failed' },
          { value: 'awaiting_emby', label: '待 Emby 入库', countKey: 'subscription_pending_awaiting_emby' },
          { value: 'review', label: '待核验', countKey: 'subscription_pending_review' }
        ];

        const selectCollectionReviewFilter = () => {
          videoFilter.screenshot_cache = 'all';
          videoFilter.resource_attention = 'all';
          videoFilter.q = '';
          videoFilter.actor = '';
          videoFilter.date_range = 'all';
          videoFilter.emby_status = 'all';
          videoFilter.status = 'all';
          videoFilter.media_type = 'all';
          videoFilter.pipeline_status = 'collection_review';
          videoFilter.subscription_stage = 'all';
          videoFilter.studio_id = '';
          fetchVideos(1);
        };

        const subscriptionStageMeta = (stage) => {
          const stages = {
            awaiting_transfer: {
              label: '订阅待转存',
              title: '订阅范围内作品尚未提交到 CloudDrive2',
              icon: 'icon-cloud-download',
              className: 'bg-amber-500/95 text-black'
            },
            transfer_failed: {
              label: '订阅转存失败',
              title: '订阅范围内作品转存失败，需要重试或人工核查',
              icon: 'icon-triangle-alert',
              className: 'bg-rose-600/95 text-white'
            },
            awaiting_file: {
              label: '订阅待落盘',
              title: 'CD2 已接受任务，但主视频尚未确认落盘',
              icon: 'icon-hourglass',
              className: 'bg-amber-500/95 text-black'
            },
            awaiting_mdc: {
              label: '订阅待刮削',
              title: '主视频已落盘，等待 MDC-NG 完成刮削',
              icon: 'icon-radar',
              className: 'bg-sky-600/95 text-white'
            },
            awaiting_metadata: {
              label: '待核验元数据',
              title: 'MDC-NG 已回调成功，但尚未确认 NFO 属于当前番号',
              icon: 'icon-shield-alert',
              className: 'bg-orange-500/95 text-black'
            },
            metadata_conflict: {
              label: '元数据冲突',
              title: '已拦截疑似错配元数据，需要人工核查',
              icon: 'icon-shield-alert',
              className: 'bg-rose-600/95 text-white'
            },
            mdc_failed: {
              label: '订阅刮削失败',
              title: 'MDC-NG 刮削失败，需要兜底或人工核查',
              icon: 'icon-triangle-alert',
              className: 'bg-rose-600/95 text-white'
            },
            awaiting_emby: {
              label: '订阅待入库',
              title: '作品已整理完成，但 Emby 尚未确认入库',
              icon: 'icon-film',
              className: 'bg-purple-600/95 text-white'
            },
            review: {
              label: '订阅待核验',
              title: '订阅范围内作品尚未入库，当前状态需要人工核验',
              icon: 'icon-search',
              className: 'bg-orange-500/95 text-black'
            }
          };
          return stages[stage] || stages.review;
        };

        const inferVideoPipelineState = (video) => {
          if (video?.in_emby) return 'in_emby';
          if (video?.download_status === 'failed') return 'transfer_failed';
          if (video?.download_status !== 'success') return 'pending';
          if (video?.mdc_status === 'pending' || !video?.mdc_status || video?.mdc_status === 'none') return 'awaiting_file';
          if (video?.mdc_status === 'ready_for_mdc') return 'awaiting_mdc';
          if (video?.mdc_status === 'verification_pending') return 'awaiting_metadata';
          if (video?.mdc_status === 'metadata_conflict') return 'metadata_conflict';
          if (['failed', 'fallback_cleaned'].includes(video?.mdc_status)) return 'mdc_failed';
          if (video?.mdc_status === 'success') return 'awaiting_emby';
          return 'pending';
        };

        const libraryIntakeMeta = (video) => {
          const pending = video?.intake_pending ?? (!video?.in_emby || ['verification_pending','metadata_conflict','collection_review','failed'].includes(video?.mdc_status)
            || Number(video?.shared_review_pending_count || 0) > 0 || Number(video?.leftover_candidate_count || 0) > 0 || Number(video?.supplement_pending_count || 0) > 0);
          const stage = video?.intake_stage;
          const label = video?.intake_label || (video?.mdc_status === 'metadata_conflict' ? '元数据冲突'
            : video?.mdc_status === 'verification_pending' ? '待核验元数据'
            : video?.shared_review_pending_count > 0 ? '共享资源待确认'
            : video?.leftover_candidate_count ? '剩余候选待确认' : video?.supplement_pending_count ? '补充资源待确认'
            : video?.mdc_status === 'collection_review' ? '多视频待确认'
            : video?.media_type === 'collection' ? (video?.mdc_status === 'collection_archived' ? '合集已归档' : '合集待归档')
            : video?.subscription_expected && !video?.in_emby ? subscriptionStageMeta(video.subscription_stage).label
            : video?.in_emby ? '已完成' : video?.download_status === 'failed' ? '转存失败'
            : video?.download_status === 'success' ? mdcStatusMeta(video.mdc_status).label : video?.magnet ? '待转存' : '缺少资源链接');
          const group = video?.intake_group || (pending ? 'attention' : 'done');
          const className = group === 'attention' ? 'bg-amber-500/15 text-amber-800 dark:text-amber-200'
            : group === 'processing' ? 'bg-sky-500/15 text-sky-700 dark:text-sky-200'
            : group === 'done' ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-200' : 'apple-field apple-subtext';
          return {stage, label, pending: Boolean(pending), group, className, hint: video?.intake_reason || (pending ? '在入库工作台查看详情并处理' : '入库流程已完成')};
        };

        const isMdcShortCode = (code) => !/^[a-z]{2,12}-?\d{2,8}(?:-\d{1,3})?$/i.test(String(code || '').trim());
        const isMdcShortCodeReviewable = (video) => Boolean(
          video && !video.in_emby && video.media_type !== 'collection' &&
          (video.mdc_status === 'failed' || video.mdc_status === 'metadata_conflict' || video.mdc_parser_code) &&
          (isMdcShortCode(video.code) || video.mdc_parser_code)
        );

        const mdcStatusMeta = (status) => ({
          pending: { label: '核查 CD2', icon: 'icon-hourglass', className: 'bg-amber-500/15 text-amber-600 dark:text-amber-300 border-amber-500/30 hover:bg-amber-500/25', title: 'CD2 已接受任务，点击核查主视频是否已经落盘' },
          ready_for_mdc: { label: '等待 MDC', icon: 'icon-radar', className: 'bg-sky-500/15 text-sky-600 dark:text-sky-300 border-sky-500/25 hover:bg-sky-500/25', title: '主视频已落盘，等待 MDC-NG 刮削' },
          verification_pending: { label: '待核验元数据', icon: 'icon-shield-alert', className: 'bg-orange-500/15 text-orange-600 dark:text-orange-300 border-orange-500/30 hover:bg-orange-500/25', title: 'MDC-NG 已回调成功，但尚未确认 NFO 属于当前番号' },
          metadata_conflict: { label: '元数据冲突', icon: 'icon-shield-alert', className: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30 hover:bg-rose-500/25', title: '已拦截疑似错配元数据，需要人工核查' },
          failed: { label: '刮削失败', icon: 'icon-triangle-alert', className: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30 hover:bg-rose-500/25', title: 'MDC-NG 已报告刮削失败，等待兜底或人工核查' },
          success: { label: 'CD2 已接受', icon: 'icon-circle-check', className: 'bg-emerald-600/15 text-emerald-500 dark:text-emerald-400 border-emerald-500/25 hover:bg-emerald-600/25', title: 'CD2 已接受任务，点击前往 CloudDrive2 核查文件' },
          fallback_cleaned: { label: '已清理·待刮削', icon: 'icon-shield-check', className: 'bg-teal-500/15 text-teal-600 dark:text-teal-300 border-teal-500/30 hover:bg-teal-500/25', title: '仅完成回退清理，不代表 MDC 刮削成功或 Emby 入库' }
        })[status] || { label: 'CD2 已接受', icon: 'icon-circle-check', className: 'bg-emerald-600/15 text-emerald-500 dark:text-emerald-400 border-emerald-500/25 hover:bg-emerald-600/25', title: 'CD2 已接受任务，点击前往 CloudDrive2 核查文件' };

        const openMdcShortCodeReview = (video) => {
          if (!video) return;
          mdcShortCodeReview.video = video;
          mdcShortCodeReview.parserCode = video.mdc_parser_code || '';
          mdcShortCodeReview.overrideUrl = video.mdc_override_url || video.detail_url || '';
          mdcShortCodeReview.note = '';
          mdcShortCodeReview.markWaiting = false;
          mdcShortCodeReview.error = '';
          mdcShortCodeReview.show = true;
          activeActionMenu.value = null;
        };

        const mdcShortCodeHandoffText = computed(() => {
          const review = mdcShortCodeReview;
          if (!review.video) return '';
          return [
            `CNMuse 原番号：${review.video.code}`,
            `MDC-NG 解析番号：${review.parserCode || '（待填写）'}`,
            `详情页覆盖：${review.overrideUrl || '（待填写）'}`,
            '注意：不要只用解析番号自动搜索；请在 MDC-NG 手动任务中同时指定详情页。'
          ].join('\n');
        });

        const copyMdcShortCodeHandoff = () => {
          if (!mdcShortCodeHandoffText.value) return;
          copyText(mdcShortCodeHandoffText.value, 'MDC-NG 手动处理参数已复制');
        };

        const saveMdcShortCodeReview = async () => {
          const review = mdcShortCodeReview;
          if (!review.video || review.saving) return;
          review.error = '';
          if (!review.parserCode.trim()) {
            review.error = '请填写 MDC-NG 解析番号，例如 M-070；不要只输入原始短番号';
            return;
          }
          review.saving = true;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(review.video.code) + '/mdc-short-code-review', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                parser_code: review.parserCode.trim(),
                override_url: review.overrideUrl.trim(),
                note: review.note,
                mark_waiting: review.markWaiting
              })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '保存短番号映射失败');
            Object.assign(review.video, data.video || {});
            review.show = false;
            showToast(data.message || 'MDC-NG 短番号映射已保存', 'success');
            fetchStats();
            fetchVideos(videoFilter.page);
          } catch (error) {
            review.error = error.message || '保存短番号映射失败';
          } finally {
            review.saving = false;
          }
        };

        const openVideoStatusEditor = (video) => {
          videoStatusEditor.video = video;
          videoStatusEditor.pipelineState = inferVideoPipelineState(video);
          videoStatusEditor.note = '';
          videoStatusEditor.show = true;
          activeActionMenu.value = null;
        };

        const saveVideoStatus = async () => {
          const video = videoStatusEditor.video;
          if (!video || videoStatusEditor.saving) return;
          videoStatusEditor.saving = true;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/status', {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                pipeline_state: videoStatusEditor.pipelineState,
                note: videoStatusEditor.note
              })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '状态修正失败');
            Object.assign(video, data.video || {});
            videoStatusEditor.show = false;
            workbenchRevision.value++;
            showToast(data.message || '影片状态已修正', 'success');
            fetchStats();
            fetchVideos(videoFilter.page);
          } catch (e) {
            showToast('状态修正失败: ' + e.message, 'error');
          } finally {
            videoStatusEditor.saving = false;
          }
        };

        const schedulerJob = (id) => (stats.value.scheduler?.jobs || []).find(job => job.id === id) || null;
        const schedulerLastRun = (id) => stats.value.scheduler?.last_runs?.[id] || null;
        const schedulerLastRunLabel = (id) => {
          const run = schedulerLastRun(id);
          if (!run) return '尚未执行';
          const when = formatTime(run.finished_at || run.updated_at);
          return (run.status === 'failed' ? '失败 · ' : '完成 · ') + (when || '时间未知');
        };
        const schedulerNextRunLabel = (id) => {
          if (!stats.value.scheduler?.enabled) return '调度已暂停';
          const job = schedulerJob(id);
          return job?.next_run_time ? formatTime(job.next_run_time) : '未安排';
        };

        const isFiltered = computed(() => {
          return videoFilter.actor !== '' || 
                 videoFilter.studio_id !== '' ||
                 videoFilter.status !== 'all' || 
                 videoFilter.pipeline_status !== 'all' ||
                 videoFilter.subscription_stage !== 'all' ||
                 videoFilter.media_type !== 'all' ||
                 videoFilter.emby_status !== 'all' || 
                 videoFilter.screenshot_cache !== 'all' ||
                 videoFilter.resource_attention !== 'all' ||
                 videoFilter.date_range !== 'all' || 
                 videoFilter.sort_by !== 'publish_time_desc' || 
                 videoFilter.q !== '';
        });

        const resetFilters = () => {
          videoFilter.screenshot_cache = 'all';
          videoFilter.resource_attention = 'all';
          videoFilter.q = '';
          videoFilter.actor = '';
          videoFilter.studio_id = '';
          videoFilter.status = 'all';
          videoFilter.pipeline_status = 'all';
          videoFilter.subscription_stage = 'all';
          videoFilter.media_type = 'all';
          videoFilter.emby_status = 'all';
          videoFilter.sort_by = 'publish_time_desc';
          videoFilter.date_range = 'all';
          fetchVideos(1);
        };

        const actionLoading = ref(false);
        const toasts = ref([]);

        const collectionReview = reactive({
          show: false,
          loading: false,
          saving: false,
          review_scope: 'primary',
          supplement_member_id: 0,
          supplement_revision: '',
          review_revision: '',
          supplement_readonly: false,
          supplement_note: '',
          error: '',
          code: '',
          title: '',
          source_folder: '',
          target_folder: '',
          collection_folder: '',
          candidate_count: 0,
          duplicate_candidates: 0,
          candidates: [],
          resources: [], resources_ready: false, resource_warnings: [],
          selected_path: '',
          selected_paths: [],
          mode: 'single',
          mode_touched: false,
          preview_path: '',
          preview_name: '',
          preview_error: ''
        });
        const {
          leftoverReview,
          sharedResourceReview,
          sharedSourceKey,
          sharedRefreshSources,
          applySharedScanEvidence,
          sharedCandidateKey,
          sharedCandidateGroup,
          sharedSelectedCandidates,
          sharedCandidateValid,
          sharedCandidateDisabled,
          sharedConfirmationReady,
          closeLeftoverReview,
          leftoverResourceQuery,
          leftoverPreviewUrl,
          openLeftoverPreview,
          handleLeftoverPreviewError,
          openCollectionLeftovers,
          closeSharedResource,
          sharedResourceDialogKey,
          openSharedResource,
          refreshSharedCandidateSource,
          openSharedCandidateSource,
          toggleSharedCandidate,
          moveSharedCandidate,
          sharedCandidatePreviewUrl,
          openSharedPreview,
          handleSharedPreviewError,
          confirmSharedCandidates,
          toggleLeftoverCandidate,
          assignCollectionLeftovers,
          publishAssignedCollectionLeftovers,
          ignoreCollectionLeftover,
        } = _cnmuseModules.createSharedResourcesModule({
          activeActionMenu,
          videos,
          trapResourceDialogFocus: (...args) => trapResourceDialogFocus(...args),
          noteQueuedJob: (...args) => noteQueuedJob(...args),
          bumpWorkbenchRevision: () => { workbenchRevision.value++; },
          showToast: (...args) => showToast(...args),
        });
        const {
          sourceActorSearch, sourceVideoSearch, searchSourceActors, closeSourceActorSearch,
          importSourceActor, searchSourceVideos, closeSourceVideoSearch, importSourceVideo, locateSourceVideoInLibrary, disposeSourceSearch,
        } = _cnmuseModules.createSourceSearchModule({
          actorFilter, actorSortMenuOpen, actorSortMenuRef, actorSortOptions, currentActorSortLabel, selectActorSort, videoFilter, showToast: (...args) => showToast(...args),
          onActorsMutated: () => { fetchActors(1); fetchStats(); },
          onVideosMutated: () => { fetchVideos(1); fetchStats(); },
          locateVideoCode: (code) => { videoFilter.q = code; fetchVideos(1); },
        });
        const collectionReviewSelectionReady = computed(() => {
          if (collectionReview.mode === 'collection') return true;
          if (collectionReview.mode === 'multipart') return collectionReview.selected_paths.length >= (collectionReview.review_scope === 'supplement' ? 1 : 2);
          return Boolean(collectionReview.selected_path);
        });
        const collectionReviewProgressStep = computed(() => {
          if (!collectionReview.mode_touched) return 1;
          return collectionReviewSelectionReady.value ? 3 : 2;
        });

        const videoStatusOptions = [
          { value: 'pending', label: '待转存', desc: '尚未提交或需要重新进入转存流程', icon: 'icon-cloud-download', tone: 'amber' },
          { value: 'transfer_failed', label: '转存失败', desc: 'CD2 提交或离线下载失败，等待人工处理', icon: 'icon-triangle-alert', tone: 'rose' },
          { value: 'awaiting_file', label: '待落盘', desc: 'CD2 已接受任务，等待主视频实际出现', icon: 'icon-hourglass', tone: 'amber' },
          { value: 'awaiting_mdc', label: '待刮削', desc: '主视频已发布，等待 MDC-NG 处理', icon: 'icon-radar', tone: 'sky' },
          { value: 'mdc_failed', label: '刮削失败', desc: '影片已落盘，但 MDC-NG 处理失败', icon: 'icon-circle-alert', tone: 'rose' },
          { value: 'awaiting_emby', label: '待入库', desc: '刮削完成，等待 Emby 媒体库确认', icon: 'icon-film', tone: 'purple' },
          { value: 'in_emby', label: '已入库', desc: '已人工确认在 Emby 中可见', icon: 'icon-circle-check', tone: 'emerald' }
        ];
        const {
          trapResourceDialogFocus,
          resourceReplacement,
          workbenchPreview,
          openWorkbenchPreview,
          closeWorkbenchPreview,
          workbenchPreviewKey,
          primaryResourcePreview,
          clearPrimaryResourcePlayer,
          clearPrimaryResourcePreview,
          loadPrimaryResourcePreview,
          primaryResourcePreviewUrl,
          openPrimaryResourcePreview,
          handlePrimaryResourcePreviewError,
          closeResourceReplacement,
          replacementDialogKey,
          openResourceReplacement,
          saveResourceReplacement,
          videoMagnetEditor,
          openVideoMagnetEditor,
          saveVideoMagnet,
          sourceResources,
          bumpSourceResourceRequest,
          sourceResourceStatus,
          sourceResourceCheckFailed,
          sourceFreshness,
          sourceFreshnessMessage,
          sourceLastCheckedLabel,
          sourcePrimaryPresence,
          sourceSupplementDecisionLabel,
          sourceSupplementPendingCount,
          applySourceReview,
          canTransferSourceSupplements,
          sourceTransferNotice,
          sourceSupplementWorkflow,
          keepSourcePrimary,
          clearSourceSupplementPreview,
          sourceSupplementCandidate,
          sourceSupplementPreviewUrl,
          openSourceSupplementPreview,
          handleSourceSupplementPreviewError,
          closeSourceResources,
          sourceResourceKey,
          loadSourceResources,
          openSourceResources,
          changeSourceResource,
          reviewSourceResources,
          reviewSourceSupplement,
          applySupplementSnapshot,
          resolveSourceSupplementReview,
          continueSourceSupplementPublication,
          inspectSourceSupplements,
          saveSourceSupplement,
        } = _cnmuseModules.createSourceResourcesModule({
          collectionReview,
          activeActionMenu,
          getSupplementPublication: () => supplementPublication,
          closeSupplementPublication: (...args) => closeSupplementPublication(...args),
          openSupplementPublication: (...args) => openSupplementPublication(...args),
          bumpCollectionReviewRequest: () => ++collectionReviewRequest,
          getCollectionReviewRequest: () => collectionReviewRequest,
          clearCollectionPreview: (...args) => clearCollectionPreview(...args),
          closeCollectionReview: (...args) => closeCollectionReview(...args),
          openCollectionReview: (...args) => openCollectionReview(...args),
          noteQueuedJob: (...args) => noteQueuedJob(...args),
          bumpWorkbenchRevision: () => { workbenchRevision.value++; },
          showToast: (...args) => showToast(...args),
          fetchStats: (...args) => fetchStats(...args),
          fetchVideos: () => fetchVideos(videoFilter.page),
          fetchNotifications: (...args) => fetchNotifications(...args),
          refreshAfterReplacement: () => {
            fetchVideos(videoFilter.page);
            fetchTasks(taskFilter.page);
            fetchStats();
          },
        });

        const {
          supplementPublication,
          supplementPublicationStateLabel,
          supplementPublicationCanConfirm,
          supplementPublicationKind,
          supplementPublicationKindLabel,
          supplementPublicationKey,
          supplementPublicationFileKey,
          supplementPublicationIncorporatedKeys,
          supplementPublicationReviewedCandidates,
          supplementPublicationCandidates,
          supplementPublicationIncorporatedFiles,
          supplementPublicationPrimaryCandidates,
          supplementPublicationCandidate,
          supplementPublicationRef,
          supplementPublicationPlanCurrent,
          supplementPublicationHasActivePlan,
          supplementPublicationCanEditSelection,
          supplementPublicationCanStartNewPlan,
          supplementPublicationSelectionReady,
          clearSupplementPublicationPlayer,
          invalidateSupplementPublicationPlan,
          isSupplementPublicationSelected,
          toggleSupplementPublicationFile,
          setSupplementPublicationOption,
          setSupplementPublicationPart,
          moveSupplementPublicationFile,
          supplementPublicationFileName,
          supplementPublicationFileSource,
          supplementPublicationPreviewUrl,
          openSupplementPublicationPreview,
          handleSupplementPublicationPreviewError,
          closeSupplementPublication,
          supplementPublicationDialogKey,
          loadSupplementPublications,
          openSupplementPublication,
          prepareSupplementPublication,
          viewSupplementPublication,
          startNewSupplementPublicationPlan,
          confirmSupplementPublication,
          disposeSupplementPublication,
        } = _cnmuseModules.createSupplementPublicationModule({
          sourceResources,
          bumpSourceResourceRequest,
          clearSourceSupplementPreview,
          clearPrimaryResourcePreview,
          trapResourceDialogFocus,
          noteQueuedJob: (...args) => noteQueuedJob(...args),
          showToast: (...args) => showToast(...args),
          refreshAfterPublicationConfirm: () => {
            workbenchRevision.value++;
            fetchVideos(videoFilter.page);
            fetchTasks(taskFilter.page);
            fetchNotifications(true);
          },
        });

        const mdcShortCodeReview = reactive({
          show: false,
          saving: false,
          video: null,
          parserCode: '',
          overrideUrl: '',
          note: '',
          markWaiting: false,
          error: ''
        });

        const videoStatusEditor = reactive({
          show: false,
          saving: false,
          video: null,
          pipelineState: 'pending',
          note: ''
        });

        const attributionReview = reactive({ show: false, code: '', video: null, tab: '', mode: '', queue: [], autoNext: true });
        const openAttributionReview = (video, tab = '', mode = '', queueCodes = []) => {
          if (!video?.code) return;
          const seen = new Set();
          const queue = [];
          for (const raw of (Array.isArray(queueCodes) ? queueCodes : [])) {
            const c = String(raw || '').trim();
            if (c && !seen.has(c)) { seen.add(c); queue.push(c); }
          }
          if (!seen.has(video.code)) queue.unshift(video.code);
          Object.assign(attributionReview, { show: true, code: video.code, video, tab, mode, queue });
        };
        const navigateAttributionReview = (payload) => {
          const nextCode = typeof payload === 'string' ? payload : payload?.code;
          const completedCode = typeof payload === 'object' ? payload?.completedCode : '';
          if (completedCode) {
            attributionReview.queue = attributionReview.queue.filter(c => c !== completedCode);
          }
          if (!nextCode) {
            attributionReview.show = false;
            return;
          }
          Object.assign(attributionReview, { code: nextCode, video: { code: nextCode }, tab: '', mode: '' });
        };
        const closeAttributionReview = () => {
          attributionReview.show = false;
        };
        const onAttributionMutated = (data) => {
          if (data?.job_id) noteQueuedJob(data, 'attribution_review', { code: attributionReview.code });
          workbenchRevision.value++;
          fetchStats();
          if (currentTab.value === 'videos') fetchVideos(videoFilter.page);
        };
        const openAttributionFallback = (kind) => {
          const video = attributionReview.video || { code: attributionReview.code };
          attributionReview.show = false;
          if (kind === 'review') return openCollectionReview(video);
          if (kind === 'shared') return openSharedResource(video);
          if (kind === 'publication') return openSupplementPublication(video);
        };

        const markVideoDuplicateCovered = async (video) => {
          const targetCode = String(video?.covered_by_code || '').trim();
          if (!video?.code || !targetCode) return false;
          const desc = video.covered_by_title ? `${targetCode}（${video.covered_by_title}）` : targetCode;
          if (!confirm(`确认将 ${video.code} 标记为重复条目（已由 ${desc} 收录）？\n\n标记后将移出待办，后续定时同步不再自动推送；不会删除任何 CD2 网盘文件，随时可在「校正与维护」取消。`)) return false;
          try {
            const response = await fetch(`/api/videos/${encodeURIComponent(video.code)}/mark-duplicate`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ covered_by_code: targetCode }),
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '标记重复条目失败');
            showToast(data.message || `已标记由 ${targetCode} 收录`, 'success');
            workbenchRevision.value++;
            fetchStats();
            if (currentTab.value === 'videos') fetchVideos(videoFilter.page);
            return true;
          } catch (error) {
            showToast(error.message || '标记重复条目失败', 'error');
            return false;
          }
        };
        const unmarkVideoDuplicateCovered = async (video) => {
          if (!video?.code) return;
          if (!confirm(`确认取消 ${video.code} 的重复条目标记，恢复正常入库判断？`)) return;
          try {
            const response = await fetch(`/api/videos/${encodeURIComponent(video.code)}/unmark-duplicate`, { method: 'POST' });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '取消重复标记失败');
            showToast(data.message || '已取消重复标记', 'success');
            workbenchRevision.value++;
            fetchStats();
            if (currentTab.value === 'videos') fetchVideos(videoFilter.page);
          } catch (error) {
            showToast(error.message || '取消重复标记失败', 'error');
          }
        };

        const helpWiki = reactive({ show: false, topic: 'quickstart' });
        const openHelpWiki = (topic = 'quickstart') => {
          helpWiki.topic = topic || 'quickstart';
          helpWiki.show = true;
        };
        const closeHelpWiki = () => {
          helpWiki.show = false;
        };

        const workbenchOverlayOpen = computed(() => workbenchPreview.show || attributionReview.show || helpWiki.show || collectionReview.show || sharedResourceReview.show
          || leftoverReview.show || resourceReplacement.show || sourceResources.show || supplementPublication.show
          || videoMagnetEditor.show || videoStatusEditor.show || mdcShortCodeReview.show);

        const getSystemTheme = () => {
          return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
        };

        const applyTheme = (themeId) => {
          const current = themeId || theme.value;
          const effective = current === 'auto' ? getSystemTheme() : current;
          document.documentElement.setAttribute('data-theme', effective);

          if (effective === 'light') {
            document.documentElement.classList.remove('dark');
            document.documentElement.classList.add('light');
          } else {
            document.documentElement.classList.remove('light');
            document.documentElement.classList.add('dark');
          }

          const metaTheme = document.querySelector('meta[name="theme-color"]');
          if (metaTheme) {
            const bgColors = {
              dark: '#000000',
              light: '#f4f5f8',
              midnight: '#080c14',
              cinema: '#100e0c',
              cyberpunk: '#090611'
            };
            metaTheme.setAttribute('content', bgColors[effective] || '#000000');
          }
        };

        const selectTheme = (themeId) => {
          theme.value = themeId;
          localStorage.setItem('cnmuse_theme', themeId);
          applyTheme(themeId);
          themeMenuOpen.value = false;
          const meta = themeList.find(t => t.id === themeId);
          showToast('已切换至「' + (meta ? meta.name : themeId) + '」外观', 'info');
        };

        const toggleThemeMenu = () => {
          themeMenuOpen.value = !themeMenuOpen.value;
          versionMenuOpen.value = false;
        };

        const toggleVersionMenu = () => {
          versionMenuOpen.value = !versionMenuOpen.value;
          themeMenuOpen.value = false;
        };

        const toggleTheme = () => {
          toggleThemeMenu();
        };

        const toggleThemeNext = () => {
          const ids = ['dark', 'light', 'midnight', 'cinema', 'cyberpunk', 'auto'];
          const curIdx = ids.indexOf(theme.value);
          const nextId = ids[(curIdx + 1) % ids.length];
          selectTheme(nextId);
        };

        const showToast = (message, type = 'success') => {
          const id = Date.now() + Math.random();
          toasts.value.push({ id, message, type });
          setTimeout(() => {
            toasts.value = toasts.value.filter(t => t.id !== id);
          }, 3200);
        };

        const subscribedActorList = computed(() => {
          return actors.value.filter(a => a.is_subscribed).map(a => a.name);
        });

        let statsRequestPending = false;
        const fetchStats = async () => {
          if (statsRequestPending) return;
          statsRequestPending = true;
          try {
            const res = await fetch('/api/stats');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            stats.value = await res.json();
          } catch(e) {
            console.error(e);
          } finally { statsRequestPending = false; }
        };

        const fetchActorProfile = async (page = 1) => {
          if (!actorProfile.id) return;
          actorProfile.page = page;
          const requestId = ++actorProfileRequest;
          actorProfile.loading = true;
          actorProfile.error = '';
          const params = new URLSearchParams({
            scope: actorProfile.scope, stage: actorProfile.stage,
            page: String(page), limit: '12'
          });
          try {
            const resp = await fetch('/api/actors/' + actorProfile.id + '/profile?' + params);
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || '无法读取艺人资料');
            if (requestId !== actorProfileRequest) return;
            actorProfile.data = data;
            const canonicalId = Number(data.actor?.canonical_actor_id || data.actor?.id);
            if (Number.isSafeInteger(canonicalId) && canonicalId > 0 && canonicalId !== actorProfile.id) {
              actorProfile.id = canonicalId;
              if (typeof window !== 'undefined') {
                const url = new URL(window.location.href);
                url.searchParams.set('actor', String(canonicalId));
                window.history.replaceState({}, '', url);
              }
            }
          } catch (error) {
            if (requestId === actorProfileRequest) actorProfile.error = error.message || '加载失败，请稍后重试';
          } finally {
            if (requestId === actorProfileRequest) actorProfile.loading = false;
          }
        };

        // Share one portrait policy across the directory, recent follows and profile.
        const failedActorImages = reactive({});
        const actorCoverUrl = (actor, size = 'avatar') => {
          const url = actor?.cover_url ? getCoverUrl(actor.cover_url, size) : '';
          return failedActorImages[url] ? '' : url;
        };
        const getActorPortraitUrl = (actor, size = 'avatar') => actorCoverUrl(actor, size);
        const actorImageError = (event) => {
          const url = event.target.getAttribute('src');
          if (url) failedActorImages[url] = true;
        };
        const actorPortraitUrl = computed(() => getActorPortraitUrl(actorProfile.data?.actor, 'card'));

        const openActorProfile = (actor, updateUrl = true) => {
          const id = Number(actor?.id);
          if (!Number.isSafeInteger(id) || id < 1) return;
          closeActorIdentity(true);
          actorProfile.id = id;
          actorProfile.data = null;
          actorProfile.scope = 'pending';
          actorProfile.stage = 'all';
          currentTab.value = 'actors';
          if (updateUrl) {
            const url = new URL(window.location.href);
            url.searchParams.set('actor', String(id));
            window.history.pushState({}, '', url);
          }
          fetchActorProfile(1);
          window.scrollTo({ top: 0, behavior: 'auto' });
        };

        const closeActorProfile = () => {
          closeActorIdentity(true);
          ++actorProfileRequest;
          actorProfile.id = null;
          actorProfile.data = null;
          actorProfile.error = '';
          actorProfile.loading = false;
          const url = new URL(window.location.href);
          if (url.searchParams.has('actor')) {
            url.searchParams.delete('actor');
            window.history.replaceState({}, '', url);
          }
          if (pageMounted && currentTab.value === 'actors') loadTab('actors');
        };

        const syncActorProfileUrl = () => {
          const id = Number(new URL(window.location.href).searchParams.get('actor'));
          if (Number.isSafeInteger(id) && id > 0) {
            if (id !== actorProfile.id) openActorProfile({ id }, false);
          } else if (actorProfile.id) {
            closeActorProfile();
          }
        };

        const selectActorProfileScope = (scope) => {
          if (!['pending', 'in_emby', 'all'].includes(scope) || actorProfile.scope === scope) return;
          actorProfile.scope = scope;
          actorProfile.stage = 'all';
          fetchActorProfile(1);
        };

        const selectActorProfileStage = (stage) => {
          if (actorProfile.scope !== 'pending') return;
          actorProfile.stage = actorProfile.stage === stage ? 'all' : stage;
          fetchActorProfile(1);
        };

        const openActorProfileLibrary = (code = '') => {
          videoFilter.screenshot_cache = 'all';
          videoFilter.resource_attention = 'all';
          const name = actorProfile.data?.actor?.name;
          if (!name) return;
          videoFilter.q = typeof code === 'string' ? code : '';
          videoFilter.pipeline_status = 'all';
          videoFilter.subscription_stage = 'all';
          videoFilter.emby_status = 'all';
          videoFilter.media_type = 'all';
          videoFilter.status = 'all';
          videoFilter.studio_id = '';
          filterByActorDirect(name);
        };

        let actorRequestId = 0;
        let actorAbortController = null;
        let actorPendingKey = '';
        let actorTimer = null;
        const actorQueryKey = () => new URLSearchParams({
          page: actorFilter.page, limit: actorFilter.limit, q: actorFilter.q.trim(),
          subscribed_only: actorFilter.subscribed_only, segment: actorFilter.segment,
          sort: actorFilter.sort || 'count_desc'
        }).toString();
        const fetchActors = async (page = 1) => {
          clearTimeout(actorTimer);
          actorTimer = null;
          actorFilter.page = page;
          const key = actorQueryKey();
          // A job-completion refresh must not restart an identical in-flight query.
          if (actorLoading.value && actorPendingKey === key) return;
          const requestId = ++actorRequestId;
          if (actorAbortController) actorAbortController.abort();
          const controller = new AbortController();
          actorAbortController = controller;
          actorPendingKey = key;
          actorLoading.value = true;
          actorError.value = '';
          const isCurrent = () => requestId === actorRequestId && key === actorQueryKey();
          try {
            const res = await fetch('/api/actors?' + key, { signal: controller.signal });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            if (!isCurrent()) return;
            actors.value = data.actors || [];
            actorTotal.value = data.total || 0;
            actorFacets.value = data.facets || actorFacets.value;
          } catch(e) {
            if (e.name !== 'AbortError' && isCurrent()) {
              actorError.value = '艺人列表加载失败，请重试。';
              showToast('获取艺人失败: ' + e, 'error');
            }
          } finally {
            if (requestId === actorRequestId) {
              actorLoading.value = false;
              actorPendingKey = '';
              actorAbortController = null;
            }
          }
        };

        const debounceFetchActors = () => {
          clearTimeout(actorTimer);
          // Invalidate immediately, including the 250ms before the next fetch starts.
          ++actorRequestId;
          if (actorAbortController) actorAbortController.abort();
          actorAbortController = null;
          actorPendingKey = '';
          actorFilter.page = 1;
          actorLoading.value = true;
          actorError.value = '';
          actorTimer = setTimeout(() => fetchActors(1), 250);
        };
        const clearActorSearch = () => {
          actorFilter.q = '';
          actorSearchInput.value?.focus({ preventScroll: true });
          return fetchActors(1);
        };

        const toggleSubscribe = async (actor) => {
          const target = !actor.is_subscribed;
          try {
            const res = await fetch('/api/actors/' + encodeURIComponent(actor.name) + '/subscribe', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ subscribed: target })
            });
            const data = await res.json();
            if (data.success) {
              actor.is_subscribed = target ? 1 : 0;
              showToast((target ? '已关注: ' : '已取消关注: ') + actor.name, 'success');
              fetchStats();
              fetchLibraryActors();
              fetchSubscribedActors();
            }
          } catch(e) {
            showToast('操作失败: ' + e, 'error');
          }
        };

        const syncSingleActor = async (actor) => {
          try {
            const res = await fetch('/api/actors/' + encodeURIComponent(actor.name) + '/sync', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '刷新任务提交失败');
            const sourceCount = Number(data.source_count) || actorIdentitySourceCount(actor);
            showToast(
              data.duplicate
                ? (sourceCount > 1 ? sourceCount + ' 个来源的刷新任务正在进行中' : '该艺人的刷新任务正在进行中')
                : (sourceCount > 1 ? sourceCount + ' 个来源已加入刷新队列，完成后会自动更新艺人资料与封面' : '已加入刷新队列，完成后会自动更新艺人资料与封面'),
              'info'
            );
            noteActorSourceJobs(data, 'jobs', 'sync_actor', actor.name);
            fetchStats();
            if (actorProfile.id === actor.id) fetchActorProfile(actorProfile.page);
          } catch(e) {
            showToast('刷新失败: ' + e, 'error');
          }
        };

        const deleteActor = async (actor) => {
          if (!confirm("确定要删除艺人「" + actor.name + "」吗？\n将清理未转存的待处理条目，已成功转存落盘的视频会被安全保留。")) return;
          try {
            const res = await fetch("/api/actors/" + encodeURIComponent(actor.name), { method: "DELETE" });
            const data = await res.json();
            if (data.success) {
              showToast(data.message || "已删除艺人档案", "success");
              fetchStats();
              fetchActors(actorFilter.page);
              fetchLibraryActors();
              fetchSubscribedActors();
            } else {
              showToast(data.error || "删除失败", "error");
            }
          } catch(e) {
            showToast("操作异常: " + e, "error");
          }
        };

        let videoRequestId = 0;
        let videoAbortController = null;
        let videoPendingKey = '';
        let videoTimer = null;
        const videoQueryKey = () => {
          const params = new URLSearchParams({
            page: videoFilter.page, limit: videoFilter.limit,
            sort_by: videoFilter.sort_by || 'publish_time_desc',
            emby_status: videoFilter.emby_status || 'all', status: videoFilter.status || 'all',
            pipeline_status: videoFilter.pipeline_status || 'all',
            subscription_stage: videoFilter.subscription_stage || 'all',
            screenshot_cache: videoFilter.screenshot_cache || 'all',
            resource_attention: videoFilter.resource_attention || 'all',
            media_type: videoFilter.media_type || 'all', date_range: videoFilter.date_range || 'all'
          });
          if (videoFilter.q.trim()) params.set('q', videoFilter.q.trim());
          if (videoFilter.actor) params.set('actor', videoFilter.actor);
          if (videoFilter.studio_id) params.set('studio_id', videoFilter.studio_id);
          return params.toString();
        };
        const fetchVideos = async (page = 1) => {
          clearTimeout(videoTimer);
          videoTimer = null;
          videoFilter.page = page;
          const key = videoQueryKey();
          if (videoAbortController && videoPendingKey === key) return;
          const requestId = ++videoRequestId;
          if (videoAbortController) videoAbortController.abort();
          const controller = new AbortController();
          videoAbortController = controller;
          videoPendingKey = key;
          const isCurrent = () => requestId === videoRequestId && key === videoQueryKey();
          videoLoading.value = true;
          try {
            const res = await fetch('/api/videos?' + key, { signal: controller.signal });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            if (!isCurrent()) return;
            videos.value = data.videos || [];
            videoTotal.value = data.total || 0;
            selectedVideoCodes.clear();
            animateVideoResults();
          } catch(e) {
            if (e.name !== 'AbortError' && isCurrent()) showToast('获取片库失败: ' + e, 'error');
          } finally {
            if (requestId === videoRequestId) {
              videoLoading.value = false;
              videoAbortController = null;
              videoPendingKey = '';
            }
          }
        };

        const clearVideoSearch = () => {
          videoFilter.q = '';
          videoSearchInput.value?.focus({ preventScroll: true });
          return fetchVideos(1); // Cancels the debounce and supersedes any old response.
        };

        const setVideoViewMode = (mode) => {
          if (videoBatchBusy.value || !['grid', 'list'].includes(mode)) return;
          videoViewMode.value = mode;
          try { localStorage.setItem('cnmuse_video_view_mode', mode); } catch (_) {}
          activeActionMenu.value = null;
          if (mode === 'grid') selectedVideoCodes.clear();
        };

        const toggleVideoSelection = (code) => {
          if (videoViewMode.value !== 'list' || videoLoading.value || videoBatchBusy.value) return;
          if (selectedVideoCodes.has(code)) selectedVideoCodes.delete(code);
          else selectedVideoCodes.add(code);
        };

        const toggleAllVisibleVideos = () => {
          if (videoViewMode.value !== 'list' || videoLoading.value || videoBatchBusy.value) return;
          if (allVisibleVideosSelected.value) {
            videos.value.forEach(video => selectedVideoCodes.delete(video.code));
          } else {
            videos.value.forEach(video => selectedVideoCodes.add(video.code));
          }
        };

        const runVideoBatch = async (endpoint, successFallback, options = {}) => {
          if (videoViewMode.value !== 'list' || videoLoading.value || videoBatchBusy.value) return;
          const codes = [...selectedVideoCodes];
          if (!codes.length) return;
          if (options.confirmText && !confirm(options.confirmText)) return;
          videoBatchBusy.value = true;
          try {
            const res = await fetch(endpoint, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ codes })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '批量操作失败');
            const skipped = Number(data.skipped_count || 0);
            showToast(data.message || successFallback, skipped ? 'warning' : 'success');
            if (endpoint === '/api/videos/batch-push' && Array.isArray(data.queued)) {
              data.queued.slice(0, 6).reverse().forEach(item => noteQueuedJob({ job_id: item.job_id, duplicate: item.duplicate }, 'push_video', { code: item.code }));
            }
            selectedVideoCodes.clear();
            fetchVideos(videoFilter.page);
            fetchStats();
            fetchTasks();
            fetchJobs();
          } catch(e) {
            showToast('批量操作失败: ' + e.message, 'error');
          } finally {
            videoBatchBusy.value = false;
          }
        };

        const batchPushVideos = () => runVideoBatch(
          '/api/videos/batch-push',
          '所选影片已进入转存队列'
        );

        const batchOrganizeVideos = () => runVideoBatch(
          '/api/videos/batch-organize',
          '所选影片已进入整理队列'
        );

        const batchDeleteVideos = () => runVideoBatch(
          '/api/videos/batch-delete',
          '已删除所选未转存本地记录',
          { confirmText: '仅删除未入库、未完成转存且没有受保护任务的 CNMuse 本地片库记录。\n不会删除 CD2 任务或网盘文件。\n\n确认继续？' }
        );

        const debounceFetchVideos = () => {
          clearTimeout(videoTimer);
          ++videoRequestId;
          if (videoAbortController) videoAbortController.abort();
          videoAbortController = null;
          videoPendingKey = '';
          videoFilter.page = 1;
          videoLoading.value = true;
          selectedVideoCodes.clear();
          videoTimer = setTimeout(() => fetchVideos(1), 220);
        };

        
        const deleteActorFromLibrary = async (actorName) => {
          if (!confirm("确定要从影视片库中清理艺人「" + actorName + "」的待转存作品吗？\n已成功转存落盘的视频将被安全保留。")) return;
          try {
            const res = await fetch("/api/videos/by-actor/" + encodeURIComponent(actorName) + "?only_pending=true", { method: "DELETE" });
            const data = await res.json();
            if (data.success) {
              showToast(data.message || "已清理片库待转存作品", "success");
              if (videoFilter.actor === actorName && data.remaining_count === 0) {
                videoFilter.actor = "";
              }
              fetchStats();
              fetchVideos(1);
              fetchLibraryActors();
            } else {
              showToast(data.error || "清理失败", "error");
            }
          } catch(e) {
            showToast("操作异常: " + e, "error");
          }
        };

        const deleteVideo = async (video) => {
          if (!confirm("确定要从影视片库中移除该影片吗？\n[" + video.code + "] " + video.title)) return;
          try {
            const res = await fetch("/api/videos/" + encodeURIComponent(video.code), { method: "DELETE" });
            const data = await res.json();
            if (data.success) {
              showToast(data.message || "已从片库移除", "success");
              fetchStats();
              fetchVideos(videoFilter.page);
              fetchLibraryActors();
            } else {
              showToast(data.error || "移除失败", "error");
            }
          } catch(e) {
            showToast("操作异常: " + e, "error");
          }
        };

        const pushSingleVideo = async (video) => {
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/push-download', { method: 'POST' });
            const data = await res.json();
            if (data.shared_resource || data.transfer_outcome === 'shared_resource_review') {
              const outcome = transferOutcome(data);
              showToast(outcome.message, outcome.type);
              await openSharedResource(video);
            } else if (data.success) {
              const outcome = transferOutcome(data, 'CD2 已接受离线任务，文件落盘待核验');
              showToast(outcome.message, outcome.type);
              video.download_status = 'success';
            } else {
              const outcome = transferOutcome(data, '转存失败');
              showToast(outcome.message, outcome.type);
              // A local protection response means the existing accepted task is
              // still authoritative; it is not a CD2 failure and must not make
              // the library card look like a failed transfer.
              if (data.transfer_outcome !== 'local_protected') {
                video.download_status = 'failed';
              }
            }
            fetchStats();
            fetchVideos(videoFilter.page);
            fetchTasks();
          } catch(e) {
            showToast('请求异常: ' + e, 'error');
          }
        };

        const archiveCollection = async (video) => {
          if (video.source_resource_count > 1 && !video.supplement_resource_count) {
            await openSourceResources(video);
            return;
          }
          const countText = video.collection_count ? (video.collection_count + ' 部') : '多部';
          if (!confirm('确定将该' + countText + '合集归档到独立目录吗？\n合集不会进入 MDC-NG，也不会自动拆分成单片。')) return;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/push-download', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ archive_collection: true })
            });
            const data = await res.json();
            if (data.success) {
              showToast(data.message || '合集已提交到独立归档目录', 'success');
              video.download_status = 'success';
              video.mdc_status = 'collection_archived';
            } else {
              const outcome = transferOutcome(data, data.detail || '合集归档失败');
              showToast(outcome.message, outcome.type);
            }
            fetchStats();
            fetchVideos(videoFilter.page);
            fetchTasks();
          } catch(e) {
            showToast('合集归档请求异常: ' + e, 'error');
          }
        };

        let collectionReviewRequest = 0;
        const clearCollectionPreview = () => {
          const player = document.getElementById('collection-review-preview');
          if (player) { player.pause?.(); player.removeAttribute?.('src'); player.load?.(); }
          collectionReview.preview_path = '';
          collectionReview.preview_name = '';
          collectionReview.preview_error = '';
        };
        const closeCollectionReview = () => {
          collectionReviewRequest++;
          clearPrimaryResourcePreview();
          const returnToSource = collectionReview.review_scope === 'supplement' && sourceResources.video?.code === collectionReview.code;
          collectionReview.show = false;
          clearCollectionPreview();
          if (returnToSource) {
            sourceResources.show = true;
            Vue.nextTick().then(() => (document.getElementById('source-supplement-review-' + collectionReview.supplement_member_id)
              || document.getElementById('source-resources-dialog'))?.focus());
          }
        };
        const collectionReviewDialogKey = event => {
          if (event.key === 'Escape') {
            event.stopPropagation();
            if (!collectionReview.saving) closeCollectionReview();
            return;
          }
          if (event.key === 'Tab') trapResourceDialogFocus(event);
        };

        const collectionPreviewUrl = (path) => collectionReview.review_scope === 'supplement'
          ? sourceSupplementPreviewUrl(collectionReview.supplement_member_id, path)
          : collectionReview.review_revision ? '/api/videos/' + encodeURIComponent(collectionReview.code) + '/collection-review/preview?path=' + encodeURIComponent(path)
            + '&review_revision=' + encodeURIComponent(collectionReview.review_revision) : '';

        const openCollectionPreview = (candidate) => {
          if (!candidate?.path) return;
          if (collectionReview.review_scope !== 'supplement' && !collectionReview.review_revision) {
            showToast('审核快照缺失，请重新核查候选后预览', 'warning');
            return;
          }
          if (collectionReview.review_scope === 'supplement' && !collectionPreviewUrl(candidate.path)) return;
          if (collectionReview.preview_path === candidate.path) {
            clearCollectionPreview();
            return;
          }
          clearCollectionPreview();
          collectionReview.preview_path = candidate.path;
          collectionReview.preview_name = candidate.name || candidate.path;
          collectionReview.preview_error = '';
        };

        const handleCollectionPreviewError = () => {
          collectionReview.preview_error = '浏览器无法直接播放该格式，建议使用“在 CD2 打开”检查。';
        };

        const openCollectionReview = async (video) => {
          const request = ++collectionReviewRequest;
          clearPrimaryResourcePreview();
          clearCollectionPreview();
          Object.assign(collectionReview, {review_scope: 'primary', supplement_member_id: 0, supplement_revision: '', review_revision: '', supplement_readonly: false, error: ''});
          collectionReview.show = true;
          collectionReview.loading = true;
          collectionReview.saving = false;
          collectionReview.code = video.code;
          collectionReview.title = video.title;
          collectionReview.candidates = [];
          collectionReview.resources = []; collectionReview.resources_ready = false; collectionReview.resource_warnings = [];
          collectionReview.selected_path = '';
          collectionReview.selected_paths = [];
          collectionReview.mode = 'single';
          collectionReview.mode_touched = false;
          collectionReview.preview_path = '';
          collectionReview.preview_name = '';
          collectionReview.preview_error = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/collection-review/refresh', {method: 'POST'});
            const data = await res.json();
            if (request !== collectionReviewRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '候选读取失败');
            collectionReview.review_revision = typeof data.review_revision === 'string' && /^[0-9a-f]{64}$/.test(data.review_revision) ? data.review_revision : '';
            collectionReview.source_folder = data.source_folder || '';
            collectionReview.target_folder = data.target_folder || '';
            collectionReview.collection_folder = data.collection_folder || '';
            collectionReview.candidate_count = data.candidate_count || 0;
            collectionReview.duplicate_candidates = data.duplicate_candidates || 0;
            collectionReview.candidates = data.candidates || [];
            collectionReview.resources = data.resources || [];
            collectionReview.resources_ready = data.resources_ready === true && Boolean(collectionReview.review_revision);
            collectionReview.resource_warnings = data.resource_warnings || [];
            if (data.resources_ready === undefined || !collectionReview.review_revision || typeof data.resources_ready !== 'boolean')
              collectionReview.resource_warnings = [...collectionReview.resource_warnings, '审核证据尚未完整返回，请关闭后重新核查当前候选。'];
            collectionReview.selected_paths = collectionReview.candidates.map(candidate => candidate.path);
            if (collectionReview.candidates.length === 1) {
              collectionReview.selected_path = collectionReview.candidates[0].path;
            }
          } catch(e) {
            if (request !== collectionReviewRequest) return;
            closeCollectionReview();
            showToast('读取合集候选失败: ' + e.message, 'error');
          } finally {
            if (request === collectionReviewRequest) collectionReview.loading = false;
          }
        };

        const setCollectionReviewMode = (mode) => {
          if (collectionReview.loading || collectionReview.saving || collectionReview.supplement_readonly
            || !['single', 'multipart', 'collection'].includes(mode)) return;
          collectionReview.mode = mode;
          collectionReview.mode_touched = true;
        };

        const collectionPartNumber = (path) => {
          const index = collectionReview.selected_paths.indexOf(path);
          return index >= 0 ? index + 1 : 0;
        };

        const toggleCollectionPart = (path) => {
          if (collectionReview.loading || collectionReview.saving || collectionReview.supplement_readonly
            || !collectionReview.candidates.some(candidate => candidate.path === path)) return;
          const index = collectionReview.selected_paths.indexOf(path);
          if (index >= 0) {
            collectionReview.selected_paths.splice(index, 1);
          } else {
            collectionReview.selected_paths.push(path);
          }
        };

        const moveCollectionPart = (path, offset) => {
          if (collectionReview.loading || collectionReview.saving || collectionReview.supplement_readonly
            || !Number.isInteger(offset) || ![-1, 1].includes(offset)
            || !collectionReview.candidates.some(candidate => candidate.path === path)) return;
          const index = collectionReview.selected_paths.indexOf(path);
          const target = index + offset;
          if (index < 0 || target < 0 || target >= collectionReview.selected_paths.length) return;
          const next = [...collectionReview.selected_paths];
          [next[index], next[target]] = [next[target], next[index]];
          collectionReview.selected_paths = next;
        };

        const resolveCollectionReview = async (action = collectionReview.mode, continueToPublication = false) => {
          if (collectionReview.review_scope === 'supplement') return resolveSourceSupplementReview(action, continueToPublication);
          if (!collectionReview.resources_ready) return showToast('请先核查尚未落盘或失败的磁链资源', 'warning');
          if (!collectionReview.review_revision) return showToast('请重新打开审核窗口核查当前候选', 'warning');
          if (action === 'single' && !collectionReview.selected_path) {
            showToast('请先选择一个主视频', 'warning');
            return;
          }
          if (action === 'multipart' && collectionReview.selected_paths.length < 2) {
            showToast('分集发布至少选择两个视频', 'warning');
            return;
          }
          if (action === 'multipart' && !confirm(
            '确认按当前顺序发布为 CD1–CD' + collectionReview.selected_paths.length + '？\nCNMuse 会先在暂存区完成全部改名，再将完整目录一次性移入 MDC-NG 监控范围。'
          )) return;
          if (action === 'collection' && !confirm(
            '确认将现有目录整体归档为合集？\n不会重新提交 Magnet，也不会进入 MDC-NG 单片流程。'
          )) return;
          collectionReview.saving = true;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(collectionReview.code) + '/resolve-collection-review', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                action,
                review_revision: collectionReview.review_revision,
                candidate_path: action === 'single' ? collectionReview.selected_path : null,
                candidate_paths: action === 'multipart' ? collectionReview.selected_paths : null
              })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '审核提交失败');
            closeCollectionReview();
            showToast((data.duplicate ? '已有任务在队列中' : '已加入队列') + ' · #' + data.job_id + '，发布结果稍后更新', 'info');
            noteQueuedJob(data, action === 'multipart' ? 'resolve_collection_parts' : action === 'collection' ? 'archive_detected_collection' : 'resolve_collection_main_video', { code: collectionReview.code });
          } catch(e) {
            showToast('合集审核失败: ' + e.message, 'error');
          } finally {
            collectionReview.saving = false;
          }
        };

        const archiveDetectedCollection = openCollectionReview;

        const organizeVideo = async (video) => {
          try {
            showToast('正在提交影片 [' + video.code + '] 的整理任务...', 'info');
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/organize', { method: 'POST' });
            const data = await res.json();
            if (data.success) {
              showToast(data.message || '已加入整理队列', 'info');
              noteQueuedJob(data, 'organize_video', { code: video.code });
            } else {
              showToast('洗版整理失败: ' + (data.error || '未知错误'), 'error');
            }
          } catch(e) {
            showToast('操作异常: ' + e, 'error');
          }
        };

        const organizeAllVideos = async () => {
          try {
            showToast('正在核查已提交 CD2 任务的目录并整理已落盘视频...', 'info');
            const res = await fetch('/api/videos/organize-all', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || '提交失败');
            showToast(data.message || '已加入批量整理队列', 'info');
            noteQueuedJob(data, 'organize_all');
          } catch(e) {
            showToast('触发失败: ' + e, 'error');
          }
        };

        const triggerRefreshActors = async () => {
          actionLoading.value = true;
          try {
            const res = await fetch('/api/actors/refresh-all', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '提交失败');
            showToast(data.message + ' (#' + data.job_id + ')', 'info');
            noteQueuedJob(data, 'refresh_all_actors');
          } catch(e) {
            showToast('提交失败: ' + e, 'error');
          } finally {
            actionLoading.value = false;
          }
        };

        const triggerSyncSubscribed = async () => {
          actionLoading.value = true;
          try {
            const res = await fetch('/api/actors/sync-subscribed', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '提交失败');
            showToast(data.message + ' (#' + data.job_id + ')', 'info');
            noteQueuedJob(data, 'sync_subscriptions');
          } catch(e) {
            showToast('提交失败: ' + e, 'error');
          } finally {
            actionLoading.value = false;
          }
        };

        const triggerReconcileSubscribed = async () => {
          actionLoading.value = true;
          try {
            const res = await fetch('/api/actors/reconcile-subscribed', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '提交失败');
            showToast(data.message + ' (#' + data.job_id + ')', 'info');
            noteQueuedJob(data, 'reconcile_subscriptions');
          } catch (e) {
            showToast('提交失败: ' + e, 'error');
          } finally {
            actionLoading.value = false;
          }
        };


        const backgroundJobs = ref([]);
        const jobSummary = ref({});
        const trackedStorageKey = 'cnmuse_recent_job_ids';
        let savedTrackedIds = [];
        try {
          const saved = JSON.parse(sessionStorage.getItem(trackedStorageKey) || '[]');
          if (Array.isArray(saved)) savedTrackedIds = [...new Set(saved.filter(id => Number.isSafeInteger(id) && id > 0))].slice(0, 6);
        } catch (_) {}
        const trackedJobs = ref(savedTrackedIds.map(id => ({ id, status: 'loading' })));
        const showAllTrackedJobs = ref(false);
        const visibleTrackedJobs = computed(() => showAllTrackedJobs.value ? trackedJobs.value : trackedJobs.value.slice(0, 2));
        const seenTrackedStates = new Map();
        const refreshedTerminalJobs = new Set();
        let trackedPollPending = false;
        const saveTrackedIds = () => {
          try { sessionStorage.setItem(trackedStorageKey, JSON.stringify(trackedJobs.value.map(job => job.id))); } catch (_) {}
        };
        const dismissTrackedJob = (id) => {
          trackedJobs.value = trackedJobs.value.filter(job => job.id !== id);
          seenTrackedStates.delete(id);
          saveTrackedIds();
        };
        const latestActiveJob = computed(() => backgroundJobs.value.find(job =>
          job.status === 'queued' || job.status === 'running'
        ) || null);
        const refreshTerminalSurfaces = (jobs) => {
          const newlyTerminal = jobs.filter(job => !refreshedTerminalJobs.has(job.id));
          if (!newlyTerminal.length) return;
          newlyTerminal.forEach(job => refreshedTerminalJobs.add(job.id));
          // Keep this bounded during a long-lived dashboard session.
          if (refreshedTerminalJobs.size > 200) refreshedTerminalJobs.clear();
          invalidateMetadata();
          if (typeof document !== 'undefined' && document.hidden) return;
          fetchNotifications(true);
          fetchStats();
          if (newlyTerminal.some(job => ['refresh_all_actors', 'sync_actor', 'sync_subscriptions', 'backfill_actor', 'reconcile_actor', 'reconcile_subscriptions'].includes(job.job_type))) {
            if (currentTab.value === 'actors' && !actorProfile.id) {
              fetchActors(actorFilter.page);
              ensureRead('recent', () => fetchSubscribedActors({ recentOnly: true }));
            }
            if (currentTab.value === 'videos') {
              ensureRead('libraryActors', fetchLibraryActors);
              ensureRead('allSubscribed', () => fetchSubscribedActors({ allOnly: true }));
              ensureRead('studios', fetchStudios);
            }
          }
          if (currentTab.value === 'videos') fetchVideos(videoFilter.page);
          if (currentTab.value === 'tasks') {
            workbenchRevision.value++;
            if (taskHistoryVisible.value) {
              fetchTasks(taskFilter.page, { clearSelection: false });
              ensureRead('taskActors', fetchTaskActors);
            }
          }
          if (currentTab.value === 'actors' && actorProfile.id) fetchActorProfile(actorProfile.page);
        };
        let previousJobStates = null;
        const fetchTrackedJobs = async () => {
          if (trackedPollPending || !trackedJobs.value.some(job => !['success', 'failed'].includes(job.status))) return;
          trackedPollPending = true;
          try {
            const ids = trackedJobs.value.filter(job => !['success', 'failed'].includes(job.status)).map(job => job.id);
            await Promise.all(ids.map(async id => {
              try {
                const response = await fetch('/api/jobs/' + id);
                if (response.status === 404) { dismissTrackedJob(id); return; }
                if (!response.ok) return;
                const job = await response.json();
                const previous = seenTrackedStates.get(id);
                if (!trackedJobs.value.some(item => item.id === id)) return;
                trackedJobs.value = trackedJobs.value.map(item => item.id === id ? job : item);
                seenTrackedStates.set(id, job.status);
                if (['success', 'failed'].includes(job.status) && previous && previous !== 'loading' && !['success', 'failed'].includes(previous)) {
                  refreshTerminalSurfaces([job]);
                  showToast(job.job_type === 'cache_xchina_screenshots' && job.status === 'success' ? '截图批次：新排队 ' + (job.result?.queued || 0) + '，已有缓存 ' + (job.result?.cached || 0) + '，冷却跳过 ' + (job.result?.policy_skipped || 0) + '；不代表图片下载成功'
                    : job.result?.partial ? '后台任务 #' + id + ' 部分完成，请核查'
                    : '后台任务 #' + id + ' ' + jobStatusLabel(job.status),
                    job.result?.partial ? 'warning' : (job.status === 'success' ? 'success' : 'error'));
                }
              } catch (error) { console.error('任务 #' + id + ' 状态读取失败', error); }
            }));
          } finally { trackedPollPending = false; }
        };
        const noteActorSourceJobs = (data, key, jobType, fallbackName) => {
          const fallbackId = key === 'backfill_jobs' ? data?.backfill_job_id : data?.job_id;
          const jobs = Array.isArray(data?.[key]) ? data[key]
            : fallbackId ? [{ id: fallbackId, name: fallbackName, duplicate: data?.duplicate }] : [];
          for (const job of jobs) {
            noteQueuedJob({ job_id: job.id, duplicate: job.duplicate }, jobType, { name: job.name || fallbackName });
            if (['queued', 'running'].includes(job.status)) {
              for (const item of [...trackedJobs.value, ...backgroundJobs.value]) {
                if (Number(item.id) === Number(job.id)) item.status = job.status;
              }
            }
          }
          return jobs;
        };
        const noteQueuedJob = (data, jobType, payload = {}) => {
          if (!data?.job_id) return;
          const id = Number(data.job_id);
          if (!Number.isSafeInteger(id) || id <= 0) return;
          const existing = backgroundJobs.value.find(job => job.id === id);
          if (!existing) backgroundJobs.value = [
            { id, job_type: jobType, status: 'queued', payload }, ...backgroundJobs.value
          ].slice(0, 20);
          const tracked = trackedJobs.value.find(job => job.id === id);
          trackedJobs.value = [tracked && data.duplicate ? tracked
            : { id, job_type: jobType, status: 'queued', payload },
            ...trackedJobs.value.filter(job => job.id !== id)].slice(0, 6);
          saveTrackedIds();
          if (!data.duplicate || !tracked) seenTrackedStates.set(id, 'queued');
          jobSummary.value = { ...jobSummary.value,
            queued: Math.max(Number(jobSummary.value.queued || 0), 1) };
          previousJobStates = new Map(previousJobStates || []);
          previousJobStates.set(id, 'queued');
          pollActivity();
        };
        let jobsRequestPending = false;
        const refreshAfterJobChange = (jobs) => {
          const nextStates = new Map(jobs.map(job => [job.id, job.status]));
          const terminal = previousJobStates && jobs.filter(job =>
            previousJobStates.has(job.id) &&
            !['success', 'failed'].includes(previousJobStates.get(job.id)) &&
            ['success', 'failed'].includes(job.status)
          );
          previousJobStates = nextStates;
          if (!terminal?.length) return;
          if (sourceResources.show) loadSourceResources();
          // Lock deferrals and running timestamps do not change library content.
          refreshTerminalSurfaces(terminal);
          const untracked = terminal.filter(job => !trackedJobs.value.some(item => item.id === job.id)
            && (job.job_type !== 'xchina_scan_page' || job.status === 'failed' || job.result?.complete));
          const job = untracked.find(item => item.status === 'failed') || untracked[0];
          if (job) showToast(
            job.result?.partial ? '后台同步部分完成；请核查后重试'
              : ('后台任务 #' + job.id + ' ' + jobStatusLabel(job.status)),
            job.result?.partial ? 'warning' : (job.status === 'success' ? 'success' : 'error')
          );
        };
        const fetchJobs = async () => {
          if (jobsRequestPending) return;
          jobsRequestPending = true;
          try {
            const response = await fetch('/api/jobs?limit=20');
            if (!response.ok) return;
            const data = await response.json();
            const jobs = data.jobs || [];
            backgroundJobs.value = jobs;
            jobSummary.value = data.summary || {};
            refreshAfterJobChange(jobs);
          } catch (error) {
            console.error('后台任务状态读取失败', error);
          } finally {
            jobsRequestPending = false;
          }
        };
        const retryBackgroundJob = async (job) => {
          if (!confirm('任务可能已对外部服务做过部分操作。确认检查后重新执行 #' + job.id + ' 吗？')) return;
          try {
            const response = await fetch('/api/jobs/' + job.id + '/retry', { method: 'POST' });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '重试失败');
            showToast('后台任务 #' + job.id + ' 已重新排队', 'info');
            noteQueuedJob({ job_id: job.id }, job.job_type, job.payload || {});
          } catch (error) {
            showToast('重试失败: ' + error, 'error');
          }
        };
        const coverVersion = reactive({});
        const refreshingCoverUrl = ref('');
        const getCoverUrl = (url, size = 'card') => {
          if (!url) return '';
          const version = coverVersion[url];
          return '/api/image-proxy?url=' + encodeURIComponent(url) + '&size=' + size + (version ? '&v=' + version : '');
        };
        const refreshCover = async (item) => {
          const url = item?.cover_url;
          if (!url || refreshingCoverUrl.value) return;
          refreshingCoverUrl.value = url;
          try {
            const response = await fetch('/api/image-proxy/refresh', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ url })
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '封面来源暂不可用');
            for (const entry of [...actors.value, ...allSubscribedActors.value, ...recentSubscribedVideos.value, ...videos.value, actorProfile.data?.actor]) {
              if (entry?.cover_url === url) entry.imageFailed = false;
            }
            const prefix = '/api/image-proxy?url=' + encodeURIComponent(url) + '&';
            for (const failedUrl of Object.keys(failedActorImages)) if (failedUrl.startsWith(prefix)) delete failedActorImages[failedUrl];
            coverVersion[url] = Date.now();
            showToast('封面已重新获取', 'success');
          } catch (error) {
            showToast('刷新封面失败，旧缓存已保留：' + error.message, 'error');
          } finally {
            refreshingCoverUrl.value = '';
          }
        };

        const copyText = (text, successMsg = '已复制到剪贴板') => {
          if (!text) return;
          navigator.clipboard.writeText(text).then(() => {
            showToast(typeof successMsg === 'string' ? successMsg : '已复制到剪贴板', 'success');
          }).catch(() => {
            prompt('请手动复制:', text);
          });
        };

        const loadTab = (tab) => {
          if (pageDisposed) return;
          if (tab === 'actors' && !actorProfile.id) {
            fetchActors(actorFilter.page);
            ensureRead('recent', () => fetchSubscribedActors({ recentOnly: true }));
          } else if (tab === 'actors' && actorProfile.id) {
            if (!actorProfile.loading) fetchActorProfile(actorProfile.page);
          } else if (tab === 'videos') {
            fetchVideos(videoFilter.page);
            ensureRead('libraryActors', fetchLibraryActors);
            ensureRead('allSubscribed', () => fetchSubscribedActors({ allOnly: true }));
            ensureRead('studios', fetchStudios);
          } else if (tab === 'tasks' && taskHistoryVisible.value) {
            fetchTasks(taskFilter.page);
            ensureRead('taskActors', fetchTaskActors);
          } else if (tab === 'logs') {
            fetchLogs();
          } else if (tab === 'settings') {
            ensureRead('account', fetchAccount, Infinity);
          }
          // Do not overwrite an unsaved settings form when returning to the tab.
          if (['videos', 'tasks', 'settings'].includes(tab) && !settingsLoaded.value) ensureRead('settings', fetchSettings, Infinity);
        };
        let activityTimer = null;
        let logPollTimer = null;
        let activityPending = false;
        const pageIsHidden = () => typeof document !== 'undefined' && document.hidden;
        const hasActiveJobs = () => Number(jobSummary.value.queued || 0) + Number(jobSummary.value.running || 0) > 0
          || trackedJobs.value.some(job => !['success', 'failed'].includes(job.status));
        const pollActivity = async () => {
          if (pageDisposed || activityPending) return;
          clearTimeout(activityTimer);
          if (pageIsHidden()) return;
          activityPending = true;
          try {
            await Promise.all([fetchJobs(), fetchTrackedJobs(), fetchNotifications()]);
          } finally {
            activityPending = false;
            if (!pageDisposed && !pageIsHidden()) activityTimer = setTimeout(pollActivity, hasActiveJobs() ? 3000 : 30000);
          }
        };
        const scheduleLogPoll = () => {
          clearTimeout(logPollTimer);
          if (pageDisposed || pageIsHidden() || currentTab.value !== 'logs') return;
          logPollTimer = setTimeout(async () => {
            await fetchLogs();
            scheduleLogPoll();
          }, 10000);
        };
        const onVisibilityChange = () => {
          clearTimeout(activityTimer);
          clearTimeout(logPollTimer);
          if (pageDisposed || pageIsHidden()) return;
          fetchNotifications(true);
          fetchStats();
          loadTab(currentTab.value);
          pollActivity();
          scheduleLogPoll();
        };
        const applyInitialDeepLink = () => {
          if (typeof window === 'undefined' || !window.location?.search) return false;
          const target = parseDeepLinkQuery(window.location.search);
          if (!target) return false;
          if (window.history?.replaceState) {
            const cleanUrl = window.location.pathname + (window.location.hash || '');
            window.history.replaceState({}, '', cleanUrl);
          }
          if (target.tab === 'workbench') {
            openWorkbench(target.q ? { code: target.q } : {});
            return true;
          }
          if (target.tab === 'library') {
            currentTab.value = 'library';
            if (target.q) {
              videoFilter.q = target.q;
              videoFilter.page = 1;
            }
            loadTab('library');
            return true;
          }
          if (target.tab === 'actors') {
            currentTab.value = 'actors';
            if (target.q) {
              actorFilter.q = target.q;
              actorFilter.page = 1;
            }
            loadTab('actors');
            return true;
          }
          currentTab.value = target.tab;
          loadTab(target.tab);
          return true;
        };

        onMounted(() => {
          pageMounted = true;
          applyTheme(theme.value);
          window.addEventListener('keydown', onScreenshotKeydown);
          fetchVersion();
          fetchStats();
          syncActorProfileUrl();
          if (!applyInitialDeepLink()) {
            loadTab(currentTab.value);
          }
          pollActivity();
          scheduleLogPoll();
          window.addEventListener('popstate', syncActorProfileUrl);
          document.addEventListener('visibilitychange', onVisibilityChange);

          // Listen for system appearance change
          if (window.matchMedia) {
            window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
              if (theme.value === 'auto') {
                applyTheme('auto');
              }
            });
          }

          window.addEventListener('resize', repositionVideoFilterMenu);

          // Click outside to dismiss all popovers
          document.addEventListener('click', (e) => {
            if (themeMenuRef.value && !themeMenuRef.value.contains(e.target)) {
              themeMenuOpen.value = false;
            }
            if (versionMenuRef.value && !versionMenuRef.value.contains(e.target)) {
              versionMenuOpen.value = false;
            }
            if (actorMenuRef.value && !actorMenuRef.value.contains(e.target)) {
              actorMenuOpen.value = false;
            }
            if (actorSortMenuRef.value && !actorSortMenuRef.value.contains(e.target)) {
              actorSortMenuOpen.value = false;
            }
            if (studioMenuRef.value && !studioMenuRef.value.contains(e.target)) {
              studioMenuOpen.value = false;
            }
            if (sortMenuRef.value && !sortMenuRef.value.contains(e.target)) {
              sortMenuOpen.value = false;
            }
            if (timeMenuRef.value && !timeMenuRef.value.contains(e.target)) {
              timeMenuOpen.value = false;
            }
            if (webhookMenuRef.value && !webhookMenuRef.value.contains(e.target)) {
              webhookMenuOpen.value = false;
            }
            if (cd2AuthMenuRef.value && !cd2AuthMenuRef.value.contains(e.target)) {
              cd2AuthMenuOpen.value = false;
            }
            if (taskActorMenuRef.value && !taskActorMenuRef.value.contains(e.target)) {
              taskActorMenuOpen.value = false;
            }
            activeActionMenu.value = null;
          });

          // Keyboard shortcut 'T' or 'Escape'
          window.addEventListener('keydown', (e) => {
            if (notifications.show) {
              if (e.key === 'Escape') closeNotifications();
              return;
            }
            if (screenshotViewer.show) return;
            if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
            if (e.key === 't' || e.key === 'T') {
              toggleThemeNext();
            } else if (e.key === 'Escape') {
              themeMenuOpen.value = false;
              versionMenuOpen.value = false;
              studioMenuOpen.value = false;
              if (!collectionReview.saving) closeCollectionReview();
              if (!leftoverReview.saving) closeLeftoverReview();
              if (!subscribeModal.saving) subscribeModal.show = false;
              if (!videoMagnetEditor.saving) videoMagnetEditor.show = false;
            }
          });
        });

        if (typeof onBeforeUnmount === 'function') {
          onBeforeUnmount(() => window.removeEventListener('popstate', syncActorProfileUrl));
          onBeforeUnmount(() => releaseScreenshotDialog());
          onBeforeUnmount(() => {
            pageDisposed = true;
            disposeActorIdentity();
            clearPrimaryResourcePreview();
            disposeSupplementPublication();
            disposeNotifications();
            document.removeEventListener('visibilitychange', onVisibilityChange);
            clearTimeout(activityTimer);
            clearTimeout(logPollTimer);
            clearTimeout(actorTimer); clearTimeout(videoTimer);
            ++actorRequestId; ++videoRequestId;
            actorAbortController?.abort(); videoAbortController?.abort();
            disposeTasks();
            disposeLogs();
            disposeSourceSearch();
            window.removeEventListener('resize', repositionVideoFilterMenu);
            window.removeEventListener('keydown', onScreenshotKeydown);
            metricAnimationFrames.forEach(frame => cancelFrame(frame));
            metricAnimationFrames.clear();
            clearTimeout(videoResultsAnimationTimer);
          });
        }

        return {
          theme,
          themeMenuOpen,
          themeMenuRef,
          versionMenuOpen,
          versionMenuRef,
          notifications, notificationLevels, notificationLevelLabel, formatDeliveryBadge,
          fetchNotifications, openNotifications, closeNotifications, notificationKeydown,
          filterNotifications, markNotificationsRead, deleteNotifications, retryNotificationDelivery, openNotificationTarget,
          versionInfo,
          themeList,
          currentThemeMeta,
          selectTheme,
          toggleThemeMenu,
          toggleVersionMenu,
          toggleTheme,
          toggleThemeNext,
          currentTab,
          taskHistoryVisible, workbenchRequest, workbenchRevision, workbenchOverlayOpen, openWorkbench, openTaskHistory, handleWorkbenchAction, noteQueuedJob,
          attributionReview, openAttributionReview, navigateAttributionReview, closeAttributionReview, onAttributionMutated, openAttributionFallback, markVideoDuplicateCovered, unmarkVideoDuplicateCovered,
          helpWiki, openHelpWiki, closeHelpWiki,
          actorProfile,
          actorProfileStages,
          actorIdentity, actorIdentityDialogRef, actorIdentityAliases, actorIdentitySources, actorIdentitySourceCount,
          actorIdentitySourceUrl, actorIdentityMergeIds, actorIdentityReady, openActorIdentity, closeActorIdentity,
          readActorIdentity, resetActorIdentitySearch, searchActorIdentity, selectActorIdentityTarget,
          selectActorIdentityPrimary, previewActorIdentity, previewActorIdentityDetach, cancelActorIdentityPreview,
          confirmActorIdentity, actorIdentityKeydown,
          actorPortraitUrl,
          screenshotViewer, screenshotDialogRef, currentScreenshot, openScreenshotViewer, viewVideoScreenshots, closeScreenshotViewer, stepScreenshot,
          getActorPortraitUrl, actorCoverUrl, actorImageError,
          openActorProfile,
          closeActorProfile,
          fetchActorProfile,
          selectActorProfileScope,
          selectActorProfileStage,
          openActorProfileLibrary,
          activeTabInfo,
          tabs,
          stats,
          animatedStats,
          actors,
          actorTotal,
          actorFacets,
          actorSegments,
          actorFilter, actorSortMenuOpen, actorSortMenuRef, actorSortOptions, currentActorSortLabel, selectActorSort,
          videos,
          videoTotal,
          videoLoading,
          videoResultsAnimating,
          videoFilter,
          tasks,
          taskTotal, taskLoading, taskError,
          taskActors,
          taskFilter,
          selectedTaskIds,
          selectedTaskCount,
          selectedProtectedTaskCount,
          allVisibleTasksSelected,
          taskStatusOptions,
          taskStatusLabel,
          taskActorMenuOpen,
          taskActorMenuRef,
          settings, settingsLoaded, settingsLoading, fetchSettings,
          networkTest, testNetwork, clearNetworkProxy,
          accountInfo,
          accountForm,
          normalizeSourceUrls,
          accountSaving,
          updateAccountCredentials,
          logs,
          includeLegacyLogs,
          backgroundJobs,
          jobSummary,
          latestActiveJob,
          trackedJobs,
          visibleTrackedJobs,
          showAllTrackedJobs,
          dismissTrackedJob,
          fetchJobs,
          retryBackgroundJob,
          jobTypeLabel,
          jobStatusLabel,
          jobDurationLabel,
          jobResultLabel,
          subscribeModal,
          subDateOptions,
          openSubscribeModal,
          confirmSubscribe,
          confirmUnsubscribe,
          formatSubDateRange,
          embyStatus,
          webhookUrl,
          cd2ConsoleUrl,
          embyConsoleUrl,
          mdcConsoleUrl,
          cd2AuthMenuOpen,
          cd2AuthMenuRef,
          cd2AuthList,
          currentCd2AuthMeta,
          selectCd2AuthType,
          webhookMenuOpen,
          webhookMenuRef,
          webhookChannelList,
          notificationChannels,
          notificationEventGroups,
          expandedNotificationChannels,
          testingNotificationChannel,
          enabledNotificationChannelsSummary,
          toggleNotificationChannel,
          toggleChannelEventGroup,
          toggleChannelExpand,
          currentWebhookMeta,
          selectWebhookType,
          mdcSuggestedWatchDir,
          mdcSuggestedKeyword,
          collectionFolderPreview,
          cd2DestFolderPreview,
          cd2StagingFolderPreview,
          cd2StagingWarnings,
          isLoopbackUrl,
          setupGuideDismissed,
          setupGuideOptionalOpen,
          highlightedSettingSection,
          setupChecklist,
          dismissSetupGuide,
          reopenSetupGuide,
          jumpToSettingSection,
          runSetupStepAction,
          resetActorFilters,
          partSuffixPreview,
          testMDC,
          testEmby,
          syncEmby,
          testNotification,
          libraryActors,
          studios,
          studioDistribution,
          videoViewMode,
          videoBatchBusy,
          setVideoViewMode,
          selectedVideoCodes,
          selectedVideoCount,
          allVisibleVideosSelected,
          actorDropdownQuery,
          filteredLibraryActors,
          studioDropdownQuery,
          filteredStudios,
          selectedStudio,
          allSubscribedActors,
          recentSubscribedVideos,
          recentVideosLoading,
          recentVideosError,
          fetchRecentSubscribedVideos,
          openRecentVideo,
          fetchSubscribedActors,
          fetchLibraryActors,
          fetchStudios,
          actorMenuOpen,
          studioMenuOpen,
          sortMenuOpen,
          timeMenuOpen,
          toggleVideoFilterMenu,
          videoFilterMenuStyle,
          actorMenuRef,
          studioMenuRef,
          sortMenuRef,
          timeMenuRef,
          activeActionMenu,
          toggleActionMenu,
          sortLabelMap,
          timeLabelMap,
          selectActorFilter,
          selectStudioFilter,
          selectSortFilter,
          selectTimeFilter,
          toggleCachedScreenshotsFilter,
          selectQuickStatus,
          selectSubscriptionPendingFilter,
          toggleSubscriptionPendingFilter,
          selectSubscriptionStage,
          subscriptionStageFilters,
          selectCollectionReviewFilter,
          subscriptionStageMeta,
          mdcStatusMeta,
          inferVideoPipelineState,
          isMdcShortCode,
          isMdcShortCodeReviewable,
          openMdcShortCodeReview,
          mdcShortCodeHandoffText,
          copyMdcShortCodeHandoff,
          saveMdcShortCodeReview,
          mdcShortCodeReview,
          openVideoStatusEditor,
          resourceReplacement, openResourceReplacement, closeResourceReplacement, saveResourceReplacement, replacementDialogKey,
          libraryIntakeMeta, workbenchPreview, closeWorkbenchPreview, workbenchPreviewKey,
          primaryResourcePreview, loadPrimaryResourcePreview, primaryResourcePreviewUrl, openPrimaryResourcePreview,
          clearPrimaryResourcePlayer, handlePrimaryResourcePreviewError,
          sourceResources, openSourceResources, closeSourceResources, loadSourceResources,
          changeSourceResource, keepSourcePrimary, sourceResourceStatus, sourceResourceCheckFailed, sourcePrimaryPresence,
          sourceFreshness, sourceFreshnessMessage, sourceLastCheckedLabel, sourceTransferNotice, sourceSupplementWorkflow,
          sourceSupplementDecisionLabel, sourceSupplementPendingCount, sourceResourceKey, reviewSourceResources, reviewSourceSupplement, canTransferSourceSupplements,
          inspectSourceSupplements, saveSourceSupplement, continueSourceSupplementPublication, sourceSupplementPreviewUrl,
          openSourceSupplementPreview, clearSourceSupplementPreview, handleSourceSupplementPreviewError,
          supplementPublication, openSupplementPublication, closeSupplementPublication, loadSupplementPublications,
          supplementPublicationCandidates, supplementPublicationIncorporatedFiles,
          supplementPublicationPrimaryCandidates, supplementPublicationSelectionReady,
          supplementPublicationStateLabel, supplementPublicationCanConfirm, supplementPublicationKind, supplementPublicationKindLabel,
          supplementPublicationCanEditSelection, supplementPublicationCanStartNewPlan, startNewSupplementPublicationPlan,
          isSupplementPublicationSelected, toggleSupplementPublicationFile, setSupplementPublicationOption,
          moveSupplementPublicationFile, setSupplementPublicationPart, supplementPublicationFileName, supplementPublicationFileSource,
          supplementPublicationFileKey, prepareSupplementPublication,
          confirmSupplementPublication, viewSupplementPublication, supplementPublicationDialogKey,
          supplementPublicationPreviewUrl, openSupplementPublicationPreview, handleSupplementPublicationPreviewError,
          openVideoMagnetEditor,
          saveVideoMagnet,
          videoMagnetEditor,
          saveVideoStatus,
          schedulerJob,
          schedulerLastRun,
          schedulerLastRunLabel,
          schedulerNextRunLabel,
          toggleVideoSelection,
          toggleAllVisibleVideos,
          batchPushVideos,
          batchOrganizeVideos,
          batchDeleteVideos,
          archiveCollection,
          archiveDetectedCollection,
          openCollectionReview,
          closeCollectionReview, collectionReviewDialogKey,
          openCollectionLeftovers,
          closeLeftoverReview,
          openSharedResource,
          closeSharedResource,
          openSharedCandidateSource,
          sharedRefreshSources, refreshSharedCandidateSource,
          sharedResourceDialogKey, sharedCandidateKey, sharedCandidateDisabled,
          sharedSelectedCandidates, sharedConfirmationReady, toggleSharedCandidate,
          moveSharedCandidate, confirmSharedCandidates,
          sharedCandidatePreviewUrl, openSharedPreview, handleSharedPreviewError,
          leftoverPreviewUrl,
          openLeftoverPreview,
          handleLeftoverPreviewError,
          ignoreCollectionLeftover,
          toggleLeftoverCandidate,
          assignCollectionLeftovers,
          publishAssignedCollectionLeftovers,
          collectionPreviewUrl,
          openCollectionPreview,
          handleCollectionPreviewError,
          resolveCollectionReview,
          setCollectionReviewMode,
          collectionPartNumber,
          toggleCollectionPart,
          moveCollectionPart,
          collectionReview,
          leftoverReview,
          sharedResourceReview,
          collectionReviewProgressStep,
          collectionReviewSelectionReady,
          videoStatusOptions,
          videoStatusEditor,
          formatFileSize,
          isFiltered,
          resetFilters,
          actionLoading,
          toasts,
          subscribedActorList,
          subscribedActorsList,
          backfillStatusText,
          reconcileStatusText,
          filterByActorDirect,
          fetchActors,
          debounceFetchActors,
          clearActorSearch,
          actorLoading,
          actorError,
          actorSearchInput,
          toggleSubscribe,
          syncSingleActor,
          deleteActor,
          fetchVideos,
          debounceFetchVideos,
          videoSearchInput,
          clearVideoSearch,
          pushSingleVideo,
          deleteActorFromLibrary,
          deleteVideo,
          organizeVideo,
          organizeAllVideos,
          fetchTasks,
          fetchTaskActors,
          debounceFetchTasks,
          selectTaskStatus,
          selectTaskActor,
          toggleTaskSelection,
          toggleAllVisibleTasks,
          batchReleaseTasks,
          batchDeleteTasks,
          releaseTask,
          retryTask,
          saveSettings,
          mcpInfo,
          mcpLoading,
          mcpClientTab,
          showMcpDoc,
          mcpTestStatus,
          fetchMcpInfo,
          testMcp,
          testCD2,
          triggerRefreshActors,
          triggerSyncSubscribed,
          triggerReconcileSubscribed,
          fetchLogs,
          clearLogs,
          logQuery,
          logModuleFilter,
          logLevelFilter,
          filteredLogs,
          formatLogMessage,
          copyAllLogs,
          formatTime,
          formatWaitingSince,
          getCoverUrl,
          refreshCover,
          refreshingCoverUrl,
          copyText,
          showToast,
          sourceActorSearch, sourceVideoSearch, searchSourceActors, closeSourceActorSearch,
          importSourceActor, searchSourceVideos, closeSourceVideoSearch, importSourceVideo, locateSourceVideoInLibrary
        };
      }
    });
    if (typeof window !== 'undefined' && window.CNMuseWorkbench) app.component('intake-workbench', window.CNMuseWorkbench);
    if (typeof window !== 'undefined' && window.CNMuseGroupReview) app.component('group-review', window.CNMuseGroupReview);
    if (typeof window !== 'undefined' && window.CNMuseAttributionReview) app.component('attribution-review', window.CNMuseAttributionReview);
    if (typeof window !== 'undefined' && window.CNMuseIssueInspector) app.component('issue-inspector', window.CNMuseIssueInspector);
    if (typeof window !== 'undefined' && window.CNMuseHelpWiki) app.component('help-wiki', window.CNMuseHelpWiki);
    console.log('MOUNTING APP...');
    app.mount('#app');
    console.log('MOUNT SUCCESSFUL!');
