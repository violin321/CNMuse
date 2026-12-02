    const { createApp, ref, reactive, onMounted, onBeforeUnmount, computed, watch } = Vue;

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
        const notifications = reactive({
          show: false, loading: false, saving: false, loaded: false, error: '', notice: '',
          items: [], total: 0, total_count: 0, read_count: 0, unread_count: 0, latest_id: 0,
          unread_only: false, level: 'all', page: 1, limit: 20, has_more: false
        });
        let notificationRequest = 0;
        let notificationAbortController = null;
        let notificationLastFetch = 0;
        let notificationSeenId = null;
        let notificationFocus = null;
        let notificationBodyOverflow = null;
        const notificationLevels = [
          {value: 'all', label: '全部消息'}, {value: 'success', label: '成功'},
          {value: 'warning', label: '待处理'}, {value: 'error', label: '错误'}, {value: 'info', label: '其他'}
        ];
        const notificationLevelLabel = (level) => ({success: '成功', warning: '待处理', error: '错误', info: '消息'})[level] || '消息';
        const fetchNotifications = async (force = false, afterMutation = false) => {
          if (pageDisposed || (notifications.saving && !afterMutation) || (!force && (notifications.loading || Date.now() - notificationLastFetch < 30000))) return;
          notificationAbortController?.abort();
          const request = ++notificationRequest;
          const controller = new AbortController();
          notificationAbortController = controller;
          notifications.loading = true;
          try {
            const params = new URLSearchParams({unread_only: String(notifications.unread_only), level: notifications.level,
              page: String(notifications.page), limit: String(notifications.limit)});
            const response = await fetch('/api/notifications?' + params, {signal: controller.signal});
            const data = await response.json();
            if (request !== notificationRequest || pageDisposed) return false;
            if (!response.ok || !data.success) throw new Error(data.detail || '通知读取失败');
            const lastPage = Math.max(1, Math.ceil((data.total || 0) / notifications.limit));
            if (notifications.page > lastPage) {
              notifications.page = lastPage;
              return await fetchNotifications(true, afterMutation);
            }
            if (notificationSeenId !== null && data.latest_id > notificationSeenId && data.unread_count > 0 && !document.hidden) {
              showToast('收到新消息，可在顶部通知中查看', 'info');
            }
            notificationSeenId = Math.max(notificationSeenId || 0, data.latest_id || 0);
            Object.assign(notifications, {items: data.items || [], total: data.total || 0,
              total_count: data.total_count || 0, read_count: data.read_count || 0,
              unread_count: data.unread_count || 0, latest_id: data.latest_id || 0, has_more: !!data.has_more,
              loaded: true, error: ''});
            notificationLastFetch = Date.now();
            return true;
          } catch (error) {
            if (request === notificationRequest && !pageDisposed && error.name !== 'AbortError') notifications.error = '暂时无法读取通知，请重试';
            return false;
          } finally {
            if (request === notificationRequest) notifications.loading = false;
          }
        };
        const closeNotifications = (restoreFocus = true) => {
          notifications.show = false;
          if (notificationBodyOverflow !== null) {
            document.body.style.overflow = notificationBodyOverflow;
            notificationBodyOverflow = null;
          }
          if (restoreFocus) notificationFocus?.focus();
        };
        const openNotifications = async () => {
          notificationFocus = document.activeElement;
          notifications.show = true;
          themeMenuOpen.value = false;
          versionMenuOpen.value = false;
          if (notificationBodyOverflow === null) {
            notificationBodyOverflow = document.body.style.overflow || '';
            document.body.style.overflow = 'hidden';
          }
          await Vue.nextTick();
          document.getElementById('notifications-dialog')?.focus();
          await fetchNotifications(true);
        };
        const notificationKeydown = (event) => {
          if (event.key === 'Escape') { event.stopPropagation(); closeNotifications(); return; }
          if (event.key !== 'Tab') return;
          const nodes = [...event.currentTarget.querySelectorAll('button:not(:disabled),select:not(:disabled),input:not(:disabled),summary')];
          const first = nodes[0], last = nodes[nodes.length - 1];
          if (!first) { event.preventDefault(); return; }
          if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        };
        const filterNotifications = (page = 1) => {
          if (notifications.saving) return;
          notifications.page = page;
          notifications.notice = '';
          return fetchNotifications(true);
        };
        const markNotificationsRead = async (item = null) => {
          if (notifications.saving || !notifications.loaded) return;
          notificationAbortController?.abort();
          ++notificationRequest;
          notifications.loading = false;
          notifications.saving = true;
          notifications.error = '';
          notifications.notice = '';
          try {
            const response = await fetch('/api/notifications/read', {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify(item ? {ids: [item.id]} : {through_id: notifications.latest_id})});
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.detail || '已读状态保存失败');
            if (pageDisposed) return;
            if (!item || (notifications.unread_only && notifications.items.length === 1)) notifications.page = 1;
            await fetchNotifications(true, true);
          } catch (error) {
            if (!pageDisposed) notifications.error = '已读状态保存失败，请重试';
            return;
          } finally { notifications.saving = false; }
        };
        const deleteNotifications = async (scope, item = null) => {
          if (pageDisposed || notifications.saving || !notifications.loaded) return;
          if (!['single', 'read', 'all'].includes(scope)) return;
          if (scope === 'single' && !Number.isSafeInteger(item?.id)) return;
          if (scope === 'read' && !notifications.read_count) return;
          if (scope === 'all' && !notifications.total_count) return;
          const payload = scope === 'single' ? {scope, id: item.id} : {scope, through_id: notifications.latest_id};
          if (scope === 'all' && !window.confirm('确定清空截至本次刷新时已存在的全部通知吗？\n覆盖所有类型及全部分页，包括未读通知。\n之后新到达的通知会保留；影片、任务和日志不会受影响。')) return;
          notificationAbortController?.abort();
          ++notificationRequest;
          notifications.loading = false;
          notifications.saving = true;
          notifications.error = '';
          notifications.notice = '';
          try {
            const response = await fetch('/api/notifications/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify(payload)});
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.detail || '通知删除失败');
            const deletedCount = Math.max(0, Number(data.deleted_count) || 0);
            if (pageDisposed) return;
            const refreshed = await fetchNotifications(true, true);
            if (pageDisposed) return;
            notifications.notice = deletedCount ? '已删除 ' + deletedCount + ' 条通知' : '没有需要删除的通知';
            if (refreshed === false) notifications.error = '删除已完成，但暂时无法刷新通知，请重试';
          } catch (error) {
            if (!pageDisposed) notifications.error = '暂时无法确认删除结果，列表暂时保留；请刷新核对后重试';
            return;
          } finally { notifications.saving = false; }
        };
        const openNotificationTarget = (item) => {
          closeNotifications(false);
          if (item.video_code) {
            openWorkbench({code: item.video_code});
          } else if (item.job_id) {
            currentTab.value = 'logs';
            fetchJobs();
            fetchLogs();
          } else {
            currentTab.value = 'logs';
            fetchLogs();
          }
        };
        const versionInfo = reactive({
          name: 'CNMuse',
          version: '…',
          channel: 'stable',
          build: 'loading'
        });

        const themeList = [
          {
            id: 'dark',
            name: '暗夜极夜',
            desc: 'OLED 纯黑极致沉浸',
            icon: 'ph-fill ph-moon',
            outlineIcon: 'ph ph-moon',
            iconColor: '#818cf8',
            previewBg: '#000000',
            previewBorder: 'rgba(255,255,255,0.15)',
            colors: ['#000000', '#141416', '#ff2d55'],
            badge: 'OLED',
            badgeBg: 'rgba(255,45,85,0.15)',
            badgeColor: '#ff2d55'
          },
          {
            id: 'light',
            name: '日光晨曦',
            desc: '明亮纯净通透视野',
            icon: 'ph-fill ph-sun',
            outlineIcon: 'ph ph-sun',
            iconColor: '#f59e0b',
            previewBg: '#f4f5f8',
            previewBorder: 'rgba(0,0,0,0.1)',
            colors: ['#f4f5f8', '#ffffff', '#e11d48'],
            badge: 'Light',
            badgeBg: 'rgba(245,158,11,0.15)',
            badgeColor: '#d97706'
          },
          {
            id: 'midnight',
            name: '午夜流光',
            desc: '深邃靛蓝科技冷调',
            icon: 'ph-fill ph-sparkle',
            outlineIcon: 'ph ph-sparkle',
            iconColor: '#818cf8',
            previewBg: '#080c14',
            previewBorder: 'rgba(99,102,241,0.25)',
            colors: ['#080c14', '#101626', '#6366f1'],
            badge: 'Slate',
            badgeBg: 'rgba(99,102,241,0.15)',
            badgeColor: '#818cf8'
          },
          {
            id: 'cinema',
            name: '胶片影院',
            desc: '温暖胶片复古琥珀',
            icon: 'ph-fill ph-film-strip',
            outlineIcon: 'ph ph-film-strip',
            iconColor: '#f59e0b',
            previewBg: '#100e0c',
            previewBorder: 'rgba(245,158,11,0.25)',
            colors: ['#100e0c', '#1a1613', '#f59e0b'],
            badge: 'Cinema',
            badgeBg: 'rgba(245,158,11,0.15)',
            badgeColor: '#f59e0b'
          },
          {
            id: 'cyberpunk',
            name: '极光魅影',
            desc: '赛博霓虹电光紫粉',
            icon: 'ph-fill ph-lightning',
            outlineIcon: 'ph ph-lightning',
            iconColor: '#ec4899',
            previewBg: '#090611',
            previewBorder: 'rgba(236,72,153,0.3)',
            colors: ['#090611', '#130d22', '#ec4899'],
            badge: 'Neon',
            badgeBg: 'rgba(236,72,153,0.15)',
            badgeColor: '#ec4899'
          },
          {
            id: 'auto',
            name: '跟随系统',
            desc: '智能同步设备外观',
            icon: 'ph-fill ph-desktop',
            outlineIcon: 'ph ph-desktop',
            iconColor: '#38bdf8',
            previewBg: '#1e293b',
            previewBorder: 'rgba(56,189,248,0.25)',
            colors: ['#0f172a', '#334155', '#38bdf8'],
            badge: 'Auto',
            badgeBg: 'rgba(56,189,248,0.15)',
            badgeColor: '#38bdf8'
          }
        ];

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
        const handleWorkbenchAction = async (action, video) => {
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
        const actorReferenceEditor = reactive({ saving: false, url: '', aliases: '', error: '' });
        const actorNameSearch = reactive({ query: '', loading: false, candidates: [], error: '', searched: false, hasMore: false, cached: false, selectedName: '' });
        let actorNameSearchRequest = 0;
        let actorNameSearchController = null;
        const actorExternalDialog = reactive({ show: false, tab: 'profile' });
        const actorIdentity = reactive({ show: false, loading: false, saving: false, searching: false,
          actor: null, query: '', candidates: [], searched: false, target: null, primary: 'current',
          preview: null, detachSource: null, error: '' });
        const actorIdentityDialogRef = ref(null);
        let actorIdentityRequest = 0;
        let actorIdentitySearchRequest = 0;
        let actorIdentitySearchController = null;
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

        const actorExternalDialogRef = ref(null);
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
          { id: 'actors', name: '艺人名录', icon: 'ph ph-users-three', activeIcon: 'ph-bold ph-users-three' },
          { id: 'videos', name: '影视片库', icon: 'ph ph-film-strip', activeIcon: 'ph-bold ph-film-strip' },
          { id: 'tasks', name: '入库工作台', icon: 'ph ph-download-simple', activeIcon: 'ph-bold ph-cloud-arrow-down' },
          { id: 'settings', name: '系统配置', icon: 'ph ph-gear', activeIcon: 'ph-bold ph-gear' },
          { id: 'logs', name: '活动日志', icon: 'ph ph-terminal-window', activeIcon: 'ph-bold ph-terminal-window' }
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
          { id: 'active', label: '有作品', icon: 'ph ph-film-strip' },
          { id: 'featured', label: '高频', icon: 'ph ph-fire' },
          { id: 'long_tail', label: '长尾', icon: 'ph ph-sparkle' },
          { id: 'new', label: '近 7 天新增', icon: 'ph ph-clock-countdown' },
          { id: 'empty', label: '暂无作品', icon: 'ph ph-folder-dashed' },
          { id: 'all', label: '全部', icon: 'ph ph-stack' }
        ];
        const actorFilter = reactive({ q: '', subscribed_only: false, segment: 'active', page: 1, limit: 30 });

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

        const subDateOptions = [
          { value: 'today', label: '从今日起（推荐）', desc: '按发布日期从关注当天起；同日早些时候发布的作品也包含', badge: '防爆仓' },
          { value: '30_days', label: '近 30 天作品', desc: '从关注时确定的 30 天前起，不是每天滚动的时间窗口', badge: '近1月' },
          { value: '90_days', label: '近 90 天作品', desc: '从关注时确定的 90 天前起，不是每天滚动的时间窗口', badge: '近1季' },
          { value: 'all', label: '不限发布日期', desc: '勾选补录后，扫描全历史并逐部排队转存；可能产生大量任务', badge: '谨慎' },
          { value: 'custom', label: '自定义起始日期', desc: '从指定的具体日期开始转存', badge: '指定' }
        ];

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

        const formatSubDateRange = (dateVal) => {
          if (!dateVal) return '全部';
          if (dateVal === 'all') return '不限日期（补录可转存全历史）';
          return dateVal + ' 起';
        };

        const embyStatus = reactive({
          testing: false,
          syncing: false
        });


        // CD2 认证方式自定义菜单
        const cd2AuthMenuOpen = ref(false);
        const cd2AuthMenuRef = ref(null);
        const cd2AuthList = [
          { value: 'token', label: 'Bearer Token (推荐)', icon: 'ph-bold ph-key', desc: '在 CD2 设置中获取永久 Token，免密码更安全' },
          { value: 'user_pass', label: '账号密码登录', icon: 'ph-bold ph-user-circle', desc: '使用 CloudDrive2 账号与密码认证登录' }
        ];
        const currentCd2AuthMeta = computed(() => {
          return cd2AuthList.find(a => a.value === (settings.value ? settings.value.cd2_auth_type : "")) || cd2AuthList[0];
        });
        const selectCd2AuthType = (val) => {
          if (settings.value) settings.value.cd2_auth_type = val;
          cd2AuthMenuOpen.value = false;
        };

        // 通知通道自定义菜单
        const webhookMenuOpen = ref(false);
        const webhookMenuRef = ref(null);
        const webhookChannelList = [
          { value: 'bark', label: 'Bark (iOS 最佳推荐推送)', icon: 'ph-bold ph-bell-simple', desc: '即时推送至 iPhone / iPad 锁屏与角标' },
          { value: 'wecom', label: '企业微信群机器人 (Markdown)', icon: 'ph-bold ph-chat-circle-dots', desc: '企业微信群机器人 Markdown 卡片消息' },
          { value: 'telegram', label: 'Telegram Bot', icon: 'ph-bold ph-paper-plane-tilt', desc: 'Telegram 机器人推送群组或私聊' },
          { value: 'feishu', label: '飞书群机器人', icon: 'ph-bold ph-airplane', desc: '飞书群自定义 Bot 富文本消息' },
          { value: 'dingtalk', label: '钉钉群机器人', icon: 'ph-bold ph-lightning', desc: '钉钉群自定义机器人即时消息' },
          { value: 'serverchan', label: 'Server酱 (微信推送)', icon: 'ph-bold ph-wechat-logo', desc: '微信服务号推送通道' },
          { value: 'generic', label: '通用 Webhook (HTTP POST)', icon: 'ph-bold ph-brackets-curly', desc: '标准 JSON 结构化数据包推送' }
        ];
        const currentWebhookMeta = computed(() => {
          return webhookChannelList.find(c => c.value === (settings.value ? settings.value.webhook_type : "")) || webhookChannelList[0];
        });
        const selectWebhookType = (val) => {
          if (settings.value) settings.value.webhook_type = val;
          webhookMenuOpen.value = false;
        };

        const webhookUrl = computed(() => {
          return (typeof window !== 'undefined' ? window.location.origin : '') + '/api/webhook/mdcng';
        });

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

        // 依据目标网盘路径模板动态推算 MDC-NG 需设置的监控目录
        const mdcSuggestedWatchDir = computed(() => {
          const folder = (settings.value?.cd2_dest_folder || '').trim();
          if (!folder) return '/115open/媒体库';
          const braceIdx = folder.indexOf('{');
          let base = braceIdx !== -1 ? folder.substring(0, braceIdx) : folder;
          base = base.replace(/\/+$/, '');
          return base || '/115open/媒体库/madouni';
        });

        // 依据监控目录最后一级名称动态推算 MDC-NG 国产分类 (cn) 路径关键字
        const mdcSuggestedKeyword = computed(() => {
          const dir = mdcSuggestedWatchDir.value;
          const parts = dir.split('/').filter(Boolean);
          return parts.length > 0 ? parts[parts.length - 1] : 'madouni';
        });

        const collectionFolderPreview = computed(() => {
          const template = (settings.value?.cd2_collection_folder || '').trim();
          if (!template) return '尚未设置合集归档目录';
          return template
            .replaceAll('{actor}', '示例艺人')
            .replaceAll('{code}', 'xb0000')
            .replaceAll('{title}', '示例合集');
        });

        const partSuffixPreview = computed(() => {
          const template = (settings.value?.mdcng_part_suffix_template || '-cd{part}').trim();
          return template.replaceAll('{part}', '1').replaceAll('{part_letter}', 'A');
        });

        const testMDC = async () => {
          try {
            if (!await saveSettings(true)) return;
            showToast('正在测试与 MDC-NG 服务的连通性...', 'info');
            const res = await fetch('/api/mdcng/test', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                server_url: settings.value?.mdcng_server_url,
                api_key: settings.value?.mdcng_api_key
              })
            });
            const data = await res.json();
            if (data.success && data.authenticated) {
              showToast(data.message || 'MDC-NG 网络可达，认证通过', data.usable ? 'success' : 'info');
            } else if (data.success && data.reachable) {
              showToast(data.message || 'MDC-NG 网络可达，但认证未通过', 'warning');
            } else {
              showToast(data.error || '无法连接 MDC-NG 服务', 'error');
            }
          } catch(e) {
            showToast('连接异常: ' + e, 'error');
          }
        };

        const testEmby = async () => {
          embyStatus.testing = true;
          try {
            if (!await saveSettings(true)) return;
            const resp = await fetch('/api/emby/test', { method: 'POST' });
            const data = await resp.json();
            if (data.success) {
              showToast(data.message || 'Emby 连接成功', 'success');
            } else {
              showToast('Emby 连接失败: ' + (data.error || '未知错误'), 'error');
            }
          } catch(e) {
            showToast('请求异常: ' + e, 'error');
          } finally {
            embyStatus.testing = false;
          }
        };

        const syncEmby = async () => {
          embyStatus.syncing = true;
          try {
            if (!await saveSettings(true)) return;
            showToast('正在提交 Emby 全量入库比对...', 'info');
            const resp = await fetch('/api/emby/sync', { method: 'POST' });
            const data = await resp.json();
            if (resp.ok && data.success) {
              const suffix = data.job_id ? ' (#' + data.job_id + ')' : '';
              showToast((data.message || '已进入任务队列') + suffix, 'info');
              noteQueuedJob(data, 'emby_sync');
            } else {
              showToast('同步失败: ' + (data.detail || data.error || '未知错误'), 'error');
            }
          } catch(e) {
            showToast('请求异常: ' + e, 'error');
          } finally {
            embyStatus.syncing = false;
          }
        };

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
              icon: 'ph-cloud-arrow-down',
              className: 'bg-amber-500/95 text-black'
            },
            transfer_failed: {
              label: '订阅转存失败',
              title: '订阅范围内作品转存失败，需要重试或人工核查',
              icon: 'ph-warning',
              className: 'bg-rose-600/95 text-white'
            },
            awaiting_file: {
              label: '订阅待落盘',
              title: 'CD2 已接受任务，但主视频尚未确认落盘',
              icon: 'ph-hourglass-medium',
              className: 'bg-amber-500/95 text-black'
            },
            awaiting_mdc: {
              label: '订阅待刮削',
              title: '主视频已落盘，等待 MDC-NG 完成刮削',
              icon: 'ph-radar',
              className: 'bg-sky-600/95 text-white'
            },
            awaiting_metadata: {
              label: '待核验元数据',
              title: 'MDC-NG 已回调成功，但尚未确认 NFO 属于当前番号',
              icon: 'ph-shield-warning',
              className: 'bg-orange-500/95 text-black'
            },
            metadata_conflict: {
              label: '元数据冲突',
              title: '已拦截疑似错配元数据，需要人工核查',
              icon: 'ph-shield-warning',
              className: 'bg-rose-600/95 text-white'
            },
            mdc_failed: {
              label: '订阅刮削失败',
              title: 'MDC-NG 刮削失败，需要兜底或人工核查',
              icon: 'ph-warning',
              className: 'bg-rose-600/95 text-white'
            },
            awaiting_emby: {
              label: '订阅待入库',
              title: '作品已整理完成，但 Emby 尚未确认入库',
              icon: 'ph-film-strip',
              className: 'bg-purple-600/95 text-white'
            },
            review: {
              label: '订阅待核验',
              title: '订阅范围内作品尚未入库，当前状态需要人工核验',
              icon: 'ph-magnifying-glass',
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
          pending: { label: '核查 CD2', icon: 'ph-hourglass-medium', className: 'bg-amber-500/15 text-amber-600 dark:text-amber-300 border-amber-500/30 hover:bg-amber-500/25', title: 'CD2 已接受任务，点击核查主视频是否已经落盘' },
          ready_for_mdc: { label: '等待 MDC', icon: 'ph-radar', className: 'bg-sky-500/15 text-sky-600 dark:text-sky-300 border-sky-500/25 hover:bg-sky-500/25', title: '主视频已落盘，等待 MDC-NG 刮削' },
          verification_pending: { label: '待核验元数据', icon: 'ph-shield-warning', className: 'bg-orange-500/15 text-orange-600 dark:text-orange-300 border-orange-500/30 hover:bg-orange-500/25', title: 'MDC-NG 已回调成功，但尚未确认 NFO 属于当前番号' },
          metadata_conflict: { label: '元数据冲突', icon: 'ph-shield-warning', className: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30 hover:bg-rose-500/25', title: '已拦截疑似错配元数据，需要人工核查' },
          failed: { label: '刮削失败', icon: 'ph-warning', className: 'bg-rose-500/15 text-rose-600 dark:text-rose-300 border-rose-500/30 hover:bg-rose-500/25', title: 'MDC-NG 已报告刮削失败，等待兜底或人工核查' },
          success: { label: 'CD2 已接受', icon: 'ph-check-circle', className: 'bg-emerald-600/15 text-emerald-500 dark:text-emerald-400 border-emerald-500/25 hover:bg-emerald-600/25', title: 'CD2 已接受任务，点击前往 CloudDrive2 核查文件' },
          fallback_cleaned: { label: '已清理·待刮削', icon: 'ph-shield-check', className: 'bg-teal-500/15 text-teal-600 dark:text-teal-300 border-teal-500/30 hover:bg-teal-500/25', title: '仅完成回退清理，不代表 MDC 刮削成功或 Emby 入库' }
        })[status] || { label: 'CD2 已接受', icon: 'ph-check-circle', className: 'bg-emerald-600/15 text-emerald-500 dark:text-emerald-400 border-emerald-500/25 hover:bg-emerald-600/25', title: 'CD2 已接受任务，点击前往 CloudDrive2 核查文件' };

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

        const testNotification = async () => {
          try {
            if (!await saveSettings(true)) return;
            const resp = await fetch('/api/settings/test-notification', { method: 'POST' });
            const data = await resp.json();
            if (data.success) {
              showToast(data.message, 'success');
            } else {
              showToast('通知发送失败: ' + (data.error || '未知错误'), 'error');
            }
          } catch(e) {
            showToast('请求异常: ' + e, 'error');
          }
        };

        const tasks = ref([]);
        const taskTotal = ref(0);
        const taskLoading = ref(false);
        const taskError = ref('');
        const taskActors = ref([]);
        const taskFilter = reactive({ q: '', status: 'all', actor: '', page: 1, limit: 50 });
        const selectedTaskIds = reactive(new Set());
        const taskActorMenuOpen = ref(false);
        const taskActorMenuRef = ref(null);
        const taskStatusOptions = [
          { value: 'all', label: '全部' },
          { value: 'success', label: '已接受' },
          { value: 'active', label: '排队中' },
          { value: 'failed', label: '失败' },
          { value: 'released', label: '已解除保护' },
          { value: 'superseded', label: '已更换资源' }
        ];
        const selectedTaskCount = computed(() => selectedTaskIds.size);
        const selectedTaskRows = computed(() => tasks.value.filter(task => selectedTaskIds.has(task.id)));
        const selectedProtectedTaskCount = computed(() => selectedTaskRows.value.filter(task =>
          ['pending', 'queued', 'running', 'success'].includes(task.status)
        ).length);
        const allVisibleTasksSelected = computed(() =>
          tasks.value.length > 0 && tasks.value.every(task => selectedTaskIds.has(task.id))
        );
        const taskStatusLabel = (status) => ({
          success: '已接受', pending: '排队中', queued: '排队中', running: '处理中',
          superseded: '已更换资源（旧文件保留）', failed: '失败', released: '已解除保护', skipped: '已跳过', dry_run: '历史模拟'
        })[status] || status;

        const settings = ref({});
        const settingsLoaded = ref(false);
        const settingsLoading = ref(false);
        const networkTest = reactive({ testing: false, result: null });
        const mcpInfo = ref(null);
        const mcpLoading = ref(false);
        const mcpClientTab = ref('codex');
        const showMcpDoc = ref(false);
        const mcpTestStatus = reactive({ testing: false, message: '', success: null });
        const accountInfo = ref({ username: '', credential_source: 'environment' });
        const accountForm = reactive({
          new_username: '',
          current_password: '',
          new_password: '',
          confirm_password: ''
        });
        const accountSaving = ref(false);
        const logs = ref([]);
        const includeLegacyLogs = ref(false);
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
        const leftoverReview = reactive({
          show: false,
          loading: false,
          saving: false,
          code: '',
          resource_id: 0,
          title: '',
          source_folder: '',
          candidates: [],
          selected_ids: [],
          target_code: '',
          warning: '',
          preview_path: '',
          preview_name: '',
          preview_error: ''
        });
        const sharedResourceReview = reactive({
          show: false,
          mode: 'current',
          groupSelected: 0,
          loading: false,
          refreshing_source: '',
          saving: false,
          code: '',
          title: '',
          message: '',
          warning: '',
          error: '',
          selected_keys: [],
          preview_key: '',
          preview_error: '',
          related_videos: [],
          same_title_in_library: [],
          source_reads: {},
          candidates: []
        });
        const sharedSourceKey = source => JSON.stringify([source?.code, source?.resource_id ?? 0]);
        const sharedRefreshSources = computed(() => sharedResourceReview.related_videos
          .filter(source => source?.has_staging === true && typeof source.code === 'string' && source.code.trim()
            && Number.isSafeInteger(source.resource_id ?? 0) && (source.resource_id ?? 0) >= 0)
          .map(source => ({...source, scan_result: sharedResourceReview.source_reads[sharedSourceKey(source)] || null})));
        const applySharedScanEvidence = candidates => {
          const sourceReads = {...sharedResourceReview.source_reads};
          const scannedPaths = new Map(Object.entries(sourceReads)
            .filter(([, result]) => Array.isArray(result.scanned_candidate_paths))
            .map(([key, result]) => {
              sourceReads[key] = {...result, missing_count: 0};
              return [key, new Set(result.scanned_candidate_paths)];
            }));
          const checked = candidates.map(item => {
            const key = sharedSourceKey({code: item.source_code, resource_id: item.resource_id ?? 0});
            if (!scannedPaths.has(key) || scannedPaths.get(key).has(item.candidate_path)) return item;
            sourceReads[key].missing_count++;
            return {...item, eligible: false,
              blocked_reason: '本次暂存目录未读到该文件，这是历史记录，请重新核查来源'};
          });
          sharedResourceReview.source_reads = sourceReads;
          return checked;
        };
        const sharedCandidateKey = item => JSON.stringify([item?.source_code, Number(item?.resource_id || 0), Number(item?.id)]);
        const sharedCandidateGroup = item => JSON.stringify([item?.source_code, Number(item?.resource_id || 0)]);
        const sharedSelectedCandidates = computed(() => sharedResourceReview.selected_keys
          .map(key => sharedResourceReview.candidates.find(item => sharedCandidateKey(item) === key)).filter(Boolean));
        const sharedCandidateValid = item => Boolean(item && item.eligible === true
          && typeof item.source_code === 'string' && item.source_code.trim()
          && Number.isSafeInteger(item.id) && item.id > 0
          && Number.isSafeInteger(item.resource_id ?? 0) && (item.resource_id ?? 0) >= 0
          && typeof item.review_revision === 'string' && /^[a-f0-9]{64}$/.test(item.review_revision)
          && ['pending_review', 'assigned_pending'].includes(item.state)
          && (!item.assigned_code || item.assigned_code === sharedResourceReview.code));
        const sharedCandidateDisabled = item => sharedResourceReview.loading || sharedResourceReview.saving
          || !sharedCandidateValid(item) || Boolean(sharedSelectedCandidates.value.length
            && sharedCandidateGroup(item) !== sharedCandidateGroup(sharedSelectedCandidates.value[0]));
        const sharedConfirmationReady = computed(() => !sharedResourceReview.loading && !sharedResourceReview.saving
          && sharedSelectedCandidates.value.length > 0 && sharedSelectedCandidates.value.length <= 50
          && sharedSelectedCandidates.value.length === sharedResourceReview.selected_keys.length
          && new Set(sharedResourceReview.selected_keys).size === sharedResourceReview.selected_keys.length
          && sharedSelectedCandidates.value.every(item => sharedCandidateValid(item)
            && sharedCandidateGroup(item) === sharedCandidateGroup(sharedSelectedCandidates.value[0])
            && item.review_revision === sharedSelectedCandidates.value[0].review_revision));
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
          { value: 'pending', label: '待转存', desc: '尚未提交或需要重新进入转存流程', icon: 'ph-cloud-arrow-down', tone: 'amber' },
          { value: 'transfer_failed', label: '转存失败', desc: 'CD2 提交或离线下载失败，等待人工处理', icon: 'ph-warning', tone: 'rose' },
          { value: 'awaiting_file', label: '待落盘', desc: 'CD2 已接受任务，等待主视频实际出现', icon: 'ph-hourglass-medium', tone: 'amber' },
          { value: 'awaiting_mdc', label: '待刮削', desc: '主视频已发布，等待 MDC-NG 处理', icon: 'ph-radar', tone: 'sky' },
          { value: 'mdc_failed', label: '刮削失败', desc: '影片已落盘，但 MDC-NG 处理失败', icon: 'ph-warning-circle', tone: 'rose' },
          { value: 'awaiting_emby', label: '待入库', desc: '刮削完成，等待 Emby 媒体库确认', icon: 'ph-film-strip', tone: 'purple' },
          { value: 'in_emby', label: '已入库', desc: '已人工确认在 Emby 中可见', icon: 'ph-check-circle', tone: 'emerald' }
        ];
        const isSupportedResourceLink = (value) => {
          const raw = String(value || '');
          if (/[\u0000-\u001f\u007f-\u009f]/.test(raw)) return false;
          const link = raw.trim();
          if (!link || link.length > 4096) return false;
          // Decode escapes for validation while preserving literal + and & in
          // ED2K names; URLSearchParams also handles incomplete escapes safely.
          const decodeEscapes = text => new URLSearchParams('link=' + text.replace(/&/g, '%26').replace(/\+/g, '%2B')).get('link');
          const decoded = decodeEscapes(link);
          if (/[\u0000-\u001f\u007f-\u009f]/.test(decoded)
            || (decoded.match(/(?:magnet:|ed2k:\/\/)/gi) || []).length !== 1) return false;
          if (/^ed2k:\/\/\|file\|/i.test(link)) {
            const fields = link.split('|');
            if (fields.length < 6 || !decodeEscapes(fields[2]).trim() || !/^\d+$/.test(fields[3])
              || !/[1-9]/.test(fields[3]) || !/^[a-f0-9]{32}$/i.test(fields[4])) return false;
            const tail = fields.slice(5), ending = tail.indexOf('/');
            if (ending < 0 || !tail.slice(0, ending).every(field => /^[a-z][a-z0-9_-]*=.+$/i.test(field))) return false;
            const sources = tail.slice(ending + 1);
            return !sources.length || (sources.length === 2 && sources[1] === '/'
              && /^sources(?:@[0-9]{8})?,[^|]+$/i.test(sources[0]));
          }
          if (!/^magnet:\?/i.test(link) || /\s/.test(link)) return false;
          const params = new URLSearchParams(link.slice(link.indexOf('?') + 1));
          return [...params].some(([key, value]) => key.toLowerCase() === 'xt'
            && /^urn:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})$/i.test(value));
        };
        const resourceReplacement = reactive({show: false, loading: false, saving: false,
          video: null, context: null, magnet: '', confirmed: false, error: ''});
        const workbenchPreview = reactive({show: false, video: null});
        const openWorkbenchPreview = async video => {
          clearPrimaryResourcePreview();
          Object.assign(workbenchPreview, {show: true, video});
          await Vue.nextTick();
          document.getElementById('workbench-resource-preview-dialog')?.focus();
        };
        const closeWorkbenchPreview = () => {
          clearPrimaryResourcePreview(); workbenchPreview.show = false;
        };
        const workbenchPreviewKey = event => {
          if (event.key === 'Escape') { event.stopPropagation(); closeWorkbenchPreview(); }
          if (event.key === 'Tab') trapResourceDialogFocus(event);
        };
        const primaryResourcePreview = reactive({owner: '', code: '', loading: false, loaded: false,
          revision: '', candidates: [], warnings: [], message: '', error: '',
          candidate_id: '', preview_name: '', preview_error: ''});
        let primaryPreviewRequest = 0;
        let primaryPreviewController = null;
        const primaryPreviewVideo = (owner) => owner === 'workbench' && workbenchPreview.show ? workbenchPreview.video
          : owner === 'source' && sourceResources.show ? sourceResources.video
          : owner === 'replacement' && resourceReplacement.show ? resourceReplacement.video
          : owner === 'publication' && supplementPublication.show ? supplementPublication.video
          : owner === 'review' && collectionReview.show && collectionReview.review_scope === 'supplement'
            ? {code: collectionReview.code} : null;
        const clearPrimaryResourcePlayer = () => {
          const player = document.getElementById('primary-resource-preview-' + primaryResourcePreview.owner);
          if (player) { player.pause?.(); player.removeAttribute?.('src'); player.load?.(); }
          Object.assign(primaryResourcePreview, {candidate_id: '', preview_name: '', preview_error: ''});
        };
        const clearPrimaryResourcePreview = () => {
          primaryPreviewRequest++;
          primaryPreviewController?.abort();
          primaryPreviewController = null;
          clearPrimaryResourcePlayer();
          Object.assign(primaryResourcePreview, {owner: '', code: '', loading: false, loaded: false,
            revision: '', candidates: [], warnings: [], message: '', error: ''});
        };
        const loadPrimaryResourcePreview = async (owner) => {
          const video = primaryPreviewVideo(owner);
          if (!video?.code || (primaryResourcePreview.owner === owner && primaryResourcePreview.loading)) return;
          clearPrimaryResourcePreview();
          const request = primaryPreviewRequest, code = video.code;
          const controller = new AbortController();
          primaryPreviewController = controller;
          Object.assign(primaryResourcePreview, {owner, code, loading: true});
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/primary-resource', {signal: controller.signal});
            const data = await res.json();
            if (request !== primaryPreviewRequest || primaryPreviewVideo(owner)?.code !== code) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '原主资源读取失败');
            Object.assign(primaryResourcePreview, {loaded: true, revision: data.revision || '',
              candidates: data.candidates || [], warnings: data.warnings || [], message: data.message || ''});
          } catch (error) {
            if (request === primaryPreviewRequest && primaryPreviewVideo(owner)?.code === code && error.name !== 'AbortError') {
              primaryResourcePreview.error = error.message || '原主资源读取失败，请重试';
            }
          } finally {
            if (request === primaryPreviewRequest) { primaryResourcePreview.loading = false; primaryPreviewController = null; }
          }
        };
        const primaryResourcePreviewUrl = (owner) => {
          const state = primaryResourcePreview;
          if (state.owner !== owner || primaryPreviewVideo(owner)?.code !== state.code || !state.revision
            || !state.candidates.some(candidate => candidate.id === state.candidate_id)) return '';
          return '/api/videos/' + encodeURIComponent(state.code) + '/primary-resource/preview?candidate_id='
            + encodeURIComponent(state.candidate_id) + '&revision=' + encodeURIComponent(state.revision);
        };
        const openPrimaryResourcePreview = (owner, candidate) => {
          const state = primaryResourcePreview;
          if (state.loading || state.owner !== owner || primaryPreviewVideo(owner)?.code !== state.code
            || !state.candidates.some(item => item.id === candidate?.id)) return;
          const same = state.candidate_id === candidate.id;
          clearPrimaryResourcePlayer();
          if (!same) Object.assign(state, {candidate_id: candidate.id, preview_name: candidate.name || candidate.path});
        };
        const handlePrimaryResourcePreviewError = (owner, event) => {
          const state = primaryResourcePreview, data = event?.currentTarget?.dataset;
          if (!primaryResourcePreviewUrl(owner) || (data && (data.previewOwner !== owner || data.previewCandidate !== state.candidate_id))) return;
          state.preview_error = '浏览器暂时无法播放，可单独打开播放或在 CD2 核查原主资源。';
        };
        let replacementReturnFocus = null;
        let replacementRequest = 0;
        const closeResourceReplacement = () => {
          if (resourceReplacement.saving) return;
          replacementRequest++;
          clearPrimaryResourcePreview();
          resourceReplacement.show = false;
          replacementReturnFocus?.focus();
        };
        const replacementDialogKey = (event) => {
          if (event.key === 'Escape') { event.stopPropagation(); closeResourceReplacement(); }
          if (event.key !== 'Tab') return;
          trapResourceDialogFocus(event);
        };
        const openResourceReplacement = async (video) => {
          clearPrimaryResourcePreview();
          replacementReturnFocus = document.activeElement;
          const request = ++replacementRequest;
          Object.assign(resourceReplacement, {show: true, loading: true, saving: false,
            video, context: null, magnet: '', confirmed: false, error: ''});
          activeActionMenu.value = null;
          await Vue.nextTick();
          document.getElementById('resource-replacement-dialog')?.focus();
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/resource-replacement');
            const data = await res.json();
            if (request !== replacementRequest) return;
            if (!res.ok) throw new Error(data.detail || '暂时无法更换资源');
            resourceReplacement.context = data;
          } catch (error) {
            if (request === replacementRequest) resourceReplacement.error = error.message || '核查失败，请重新打开';
          } finally {
            if (request === replacementRequest) resourceReplacement.loading = false;
          }
        };
        const saveResourceReplacement = async () => {
          const form = resourceReplacement;
          if (form.saving || !form.context || !form.confirmed) return;
          const magnet = form.magnet.trim();
          if (!isSupportedResourceLink(form.magnet)) {
            form.error = '请填写有效的单条 Magnet（BTIH）或 ed2k 文件链接'; return;
          }
          form.saving = true; form.error = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(form.video.code) + '/resource-replacement', {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({magnet, revision: form.context.revision, confirmed: form.confirmed})
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || '更换失败');
            noteQueuedJob(data, 'push_video', {code: form.video.code});
            workbenchRevision.value++;
            showToast('已更换并排队转存；旧文件保留，使用新暂存目录', 'success');
            form.saving = false; closeResourceReplacement();
            fetchVideos(videoFilter.page); fetchTasks(taskFilter.page); fetchStats();
          } catch (error) {
            form.error = error.message || '更换失败，请核查后重试';
          } finally { form.saving = false; }
        };

        const videoMagnetEditor = reactive({ show: false, saving: false, video: null, magnet: '', error: '' });

        const sourceResources = reactive({show: false, loading: false, saving: false, video: null, resources: [], batch: null, check: null, source_review: null, confirm_source_change: false, supplements: null, supplementForms: {}, error: '',
          notice: '', publication_retry_batch: 0, publication_member: 0,
          preview_member: 0, preview_path: '', preview_name: '', preview_error: ''});
        let sourceResourceRequest = 0;
        let sourceResourceFocus = null;
        const sourceResourceStatus = (status) => ({unsubmitted: '未提交', pending: '提交中', queued: '排队中', running: '提交中', success: 'CD2 已接受', rejected: 'CD2 拒绝', uncertain: '结果待核查', failed: '提交失败', shared: '其他影片已提交', invalid: '磁链无效', released: '已解除保护', superseded: '旧资源'})[status] || status;
        const sourceResourceCheckFailed = computed(() => Number(sourceResources.check?.failures) > 0
          || ['network_error', 'invalid_page'].includes(sourceResources.check?.state));
        const sourceFreshness = computed(() => {
          const freshness = sourceResources.source_review?.source_freshness;
          if (['fresh', 'expired', 'missing', 'invalid_time'].includes(freshness?.status)) return freshness;
          const lastChecked = sourceResources.check?.last_checked_at || null;
          const checked = lastChecked ? Date.parse(lastChecked) : NaN;
          const age = Date.now() - checked;
          return {status: !lastChecked ? 'missing' : !Number.isFinite(checked) || age < -300000 ? 'invalid_time'
            : age > 86400000 ? 'expired' : 'unverified', last_checked_at: lastChecked,
            expires_at: Number.isFinite(checked) ? new Date(checked + 86400000).toISOString() : null, ttl_hours: 24};
        });
        const sourceFreshnessMessage = computed(() => ({
          expired: '源页核查已过期，当前显示上次保存的来源记录。',
          missing: '尚无有效源页核查记录，当前来源状态尚未确认。',
          invalid_time: '源页核查时间无效，当前来源状态尚未确认。',
          unverified: '源页核查时效尚未确认，当前显示已存来源记录。',
        })[sourceFreshness.value.status] || '');
        const sourceLastCheckedLabel = computed(() => {
          const checked = sourceFreshness.value.last_checked_at;
          return checked && Number.isFinite(Date.parse(checked)) ? formatTime(checked) : '尚无有效时间记录';
        });
        const sourcePrimaryPresence = computed(() => {
          const review = sourceResources.source_review;
          if (['present', 'not_listed', 'unknown'].includes(review?.primary_presence)
            && typeof review.primary_presence_message === 'string'
            && (review.primary_presence === 'present' || review.primary_presence_message.trim())) {
            return {status: review.primary_presence, message: review.primary_presence_message};
          }
          return {status: 'unknown', message: '当前源页与原主链接的关系尚未核验，原入库版本保留。'};
        });
        const sourceSupplementDecisionLabel = decision => ({pending: '待审核', alternative: '同作版本 / 花絮', parts: '连续分段',
          collection: '合集', duplicate: '与原片重复', unrelated: '其他作品', deferred: '暂缓确认'})[decision] || '待审核';
        const sourceSupplementPendingCount = computed(() => (sourceResources.supplements?.resources || [])
          .filter(item => !item.decision || item.decision === 'pending').length);
        const applySourceReview = (data) => {
          const review = data.source_review || data.supplements?.source_review || null;
          if (sourceResources.source_review?.source_revision !== review?.source_revision) sourceResources.confirm_source_change = false;
          sourceResources.source_review = review;
        };
        const canTransferSourceSupplements = computed(() => {
          const review = sourceResources.source_review;
          if (typeof review?.source_revision !== 'string' || !/^[0-9a-f]{64}$/.test(review.source_revision)
            || sourceResourceCheckFailed.value || review.source_freshness?.status !== 'fresh'
            || !['ok', 'magnet_conflict'].includes(sourceResources.check?.state)) return false;
          return review.can_transfer === true || (review.requires_source_change_confirmation === true
            && review.can_confirm_source_change === true && sourceResources.confirm_source_change === true);
        });
        const sourceTransferNotice = computed(() => {
          const supplements = sourceResources.supplements;
          const available = Number(supplements?.available_count) > 0;
          const rejected = Number(supplements?.rejected_count) > 0;
          if ((!available && !rejected) || canTransferSourceSupplements.value) return null;
          const review = sourceResources.source_review;
          const confirmation = review?.transfer_blocked_code === 'source_change_confirmation_required'
            || (review?.requires_source_change_confirmation && review.can_confirm_source_change && sourceFreshness.value.status === 'fresh'
              && !sourceResourceCheckFailed.value);
          return {label: available ? (rejected ? '仅新增转存与重试受限' : '仅新增转存受限') : '仅补充重试受限',
            reason: review?.blocked_reason || (confirmation ? '请核对并确认当前新链接后再提交。' : '请先重新读取源站，核对当前链接后再提交。'),
            recheck: !confirmation};
        });
        const sourceSupplementWorkflow = computed(() => {
          const video = sourceResources.video;
          if (Number(video?.publication_review_count) > 0) return {kind: 'publication_review', message: '已有补充发布结果待核查，请查看发布记录。'};
          if (Number(video?.publication_pending_count) > 0 || Number(video?.publication_awaiting_emby_count) > 0)
            return {kind: 'publication_progress', message: '已有补充发布正在处理或等待入库核验，可查看发布进度。'};
          const supplements = sourceResources.supplements;
          if (!supplements?.batch) return null;
          if (supplements.batch.state === 'review' && sourceSupplementPendingCount.value)
            return {kind: 'review', message: '已有补充资源可继续核查与审核；源页有效期仅影响新的转存提交。'};
          if (supplements.batch.state === 'reviewed') {
            const eligible = supplements.resources?.some(item => ['success', 'uncertain'].includes(item.status)
              && ['alternative', 'parts'].includes(item.decision) && item.selected_paths?.length);
            return {kind: 'reviewed', message: eligible ? '已有补充资源已审核，可继续确认发布文件。'
              : '本批内容已审核，文件继续保留；可查看历史批次与发布记录。'};
          }
          return {kind: 'decided', message: '本批判断已齐，可继续确认审核与发布文件。'};
        });
        const keepSourcePrimary = async () => {
          const review = sourceResources.source_review;
          if (!sourceResources.show || sourceResources.loading || sourceResources.saving || !review?.can_keep_primary || !review.source_revision) return;
          const request = ++sourceResourceRequest;
          const code = sourceResources.video.code;
          sourceResources.saving = true; sourceResources.error = ''; sourceResources.notice = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/source-decision', {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({source_revision: review.source_revision, decision: 'keep_primary'})
            });
            const data = await res.json();
            if (request !== sourceResourceRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '来源核对未保存');
            sourceResources.resources = data.resources || [];
            sourceResources.batch = data.batch || null;
            sourceResources.check = data.source_check || null;
            sourceResources.supplements = data.supplements || null;
            applySourceReview(data);
            sourceResources.notice = '已保留原资源，完成本次来源核对';
            workbenchRevision.value++;
            fetchStats(); fetchVideos(videoFilter.page);
          } catch (error) {
            if (request === sourceResourceRequest) sourceResources.error = error.message || '来源核对未保存，请刷新后重试';
          } finally {
            if (request === sourceResourceRequest) sourceResources.saving = false;
          }
        };
        const clearSourceSupplementPreview = () => {
          const player = document.getElementById('source-supplement-preview');
          if (player) {
            player.pause?.();
            player.removeAttribute?.('src');
            player.load?.();
          }
          Object.assign(sourceResources, {preview_member: 0, preview_path: '', preview_name: '', preview_error: ''});
        };
        const sourceSupplementCandidate = (memberId, path) => {
          const member = sourceResources.supplements?.resources?.find(item => String(item.id) === String(memberId));
          return member?.candidates?.find(candidate => candidate.path === path);
        };
        const sourceSupplementPreviewUrl = (memberId = sourceResources.preview_member, path = sourceResources.preview_path) => {
          const reviewing = collectionReview.show && collectionReview.review_scope === 'supplement'
            && collectionReview.code === sourceResources.video?.code && String(collectionReview.supplement_member_id) === String(memberId)
            && collectionReview.supplement_revision === sourceResources.supplements?.revision;
          if ((!sourceResources.show && !reviewing) || !sourceResources.supplements?.revision || !sourceSupplementCandidate(memberId, path)) return '';
          return '/api/videos/' + encodeURIComponent(sourceResources.video.code)
            + '/source-resources/supplements/' + encodeURIComponent(memberId) + '/preview?path=' + encodeURIComponent(path)
            + '&revision=' + encodeURIComponent(sourceResources.supplements.revision);
        };
        const openSourceSupplementPreview = (member, candidate) => {
          if (sourceResources.loading || sourceResources.saving || !sourceSupplementCandidate(member?.id, candidate?.path)) return;
          const same = sourceResources.preview_member === member.id && sourceResources.preview_path === candidate.path;
          clearSourceSupplementPreview();
          if (!same) Object.assign(sourceResources, {preview_member: member.id, preview_path: candidate.path,
            preview_name: candidate.name || candidate.path});
        };
        const handleSourceSupplementPreviewError = (event) => {
          if (!sourceResources.preview_path) return;
          const data = event?.currentTarget?.dataset;
          if (data && (data.previewPath !== sourceResources.preview_path || String(data.previewMember) !== String(sourceResources.preview_member))) return;
          sourceResources.preview_error = '浏览器无法直接播放该格式，请单独打开播放或在 CD2 核查内容后再确认。';
        };
        const closeSourceResources = () => {
          if (sourceResources.saving) return;
          sourceResourceRequest++;
          clearPrimaryResourcePreview();
          clearSourceSupplementPreview();
          sourceResources.confirm_source_change = false;
          sourceResources.show = false;
          sourceResourceFocus?.focus();
        };
        const trapResourceDialogFocus = event => {
          const nodes = [...event.currentTarget.querySelectorAll('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],summary,video[controls]')]
            .filter(node => {
              if (node.tabIndex < 0 || !node.getClientRects().length || node.hidden || node.getAttribute?.('aria-hidden') === 'true') return false;
              // Closed details can retain layout rectangles for their hidden controls.
              for (let parent = node.parentElement; parent && parent !== event.currentTarget; parent = parent.parentElement) {
                if (parent.hidden || parent.getAttribute?.('aria-hidden') === 'true') return false;
                if (parent.tagName === 'DETAILS' && !parent.open && !parent.querySelector(':scope > summary')?.contains(node)) return false;
              }
              return true;
            });
          const first = nodes[0], last = nodes[nodes.length - 1];
          if (!first) { event.preventDefault(); return; }
          if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        };
        const sourceResourceKey = (event) => {
          if (event.key === 'Escape') { event.stopPropagation(); closeSourceResources(); return; }
          if (event.key === 'Tab') trapResourceDialogFocus(event);
        };
        const loadSourceResources = async () => {
          if (!sourceResources.show || sourceResources.loading || sourceResources.saving) return;
          clearPrimaryResourcePreview();
          clearSourceSupplementPreview();
          const request = ++sourceResourceRequest;
          const code = sourceResources.video.code;
          let loaded = false;
          sourceResources.loading = true; sourceResources.error = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources');
            const data = await res.json();
            if (request !== sourceResourceRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '磁链读取失败');
            sourceResources.resources = data.resources || [];
            sourceResources.batch = data.batch || null;
            sourceResources.check = data.source_check || null;
            sourceResources.supplements = data.supplements || null;
            applySourceReview(data);
            sourceResources.video.source_resource_count = data.resource_count;
            loaded = true;
          } catch (error) {
            if (request === sourceResourceRequest) sourceResources.error = error.message;
          } finally {
            if (request === sourceResourceRequest) sourceResources.loading = false;
          }
          if (loaded && request === sourceResourceRequest && sourceResources.supplements?.batch) await inspectSourceSupplements();
        };
        const openSourceResources = async (video) => {
          if (supplementPublication.show && !supplementPublication.saving) closeSupplementPublication(false);
          clearPrimaryResourcePreview();
          if (collectionReview.show && collectionReview.review_scope === 'supplement') {
            collectionReviewRequest++;
            clearCollectionPreview();
            collectionReview.show = false;
            collectionReview.saving = false;
          }
          clearSourceSupplementPreview();
          sourceResourceFocus = document.activeElement;
          sourceResourceRequest++;
          Object.assign(sourceResources, {show: true, loading: false, saving: false, video, resources: [], batch: null, check: null, source_review: null, confirm_source_change: false, supplements: null, supplementForms: {}, error: '', notice: '', publication_retry_batch: 0, publication_member: 0});
          activeActionMenu.value = null;
          await Vue.nextTick();
          document.getElementById('source-resources-dialog')?.focus();
          await loadSourceResources();
        };
        const changeSourceResource = async (action, resource = null) => {
          if (sourceResources.loading || sourceResources.saving) return;
          const supplementAction = ['supplements', 'retry_supplements'].includes(action);
          if (supplementAction && !canTransferSourceSupplements.value) {
            sourceResources.error = sourceResources.source_review?.blocked_reason || '请先核查源页变化并确认当前新链接'; return;
          }
          if (action === 'refresh') clearPrimaryResourcePreview();
          const supplementPayload = action === 'retry_supplements' ? {retry_rejected: true} : {};
          if (supplementAction && sourceResources.source_review?.source_revision) {
            supplementPayload.source_revision = sourceResources.source_review.source_revision;
            if (sourceResources.source_review.requires_source_change_confirmation) supplementPayload.confirm_source_change = true;
          }
          sourceResources.saving = true; sourceResources.error = '';
          const request = ++sourceResourceRequest;
          const code = sourceResources.video.code;
          try {
            const suffix = action === 'include' ? '/' + resource.id : '/' + (action === 'retry_supplements' ? 'supplements' : action);
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources' + suffix, {
              method: action === 'include' ? 'PATCH' : 'POST', headers: {'Content-Type': 'application/json'},
              ...(action === 'include' ? {body: JSON.stringify({included: !resource.included})} : supplementAction && Object.keys(supplementPayload).length ? {body: JSON.stringify(supplementPayload)} : {})
            });
            const data = await res.json();
            if (request !== sourceResourceRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '操作失败');
            if (action === 'include') { sourceResources.resources = data.resources || []; sourceResources.batch = data.batch; }
            else {
              noteQueuedJob(data, action === 'refresh' ? 'refresh_source_resources' : (['supplements','retry_supplements'].includes(action) ? 'push_source_supplements' : 'push_source_resources'), {code});
              showToast(data.message, 'success');
            }
          } catch (error) {
            if (request === sourceResourceRequest) sourceResources.error = error.message;
          } finally {
            if (request === sourceResourceRequest) sourceResources.saving = false;
          }
        };
        const reviewSourceResources = () => {
          const video = {...sourceResources.video, mdc_status: 'collection_review'};
          closeSourceResources();
          openCollectionReview(video);
        };
        const reviewSourceSupplement = async (item) => {
          if (!sourceResources.show || sourceResources.loading || sourceResources.saving) return;
          const member = sourceResources.supplements?.resources?.find(candidate => candidate.id === item?.id);
          if (!member?.candidates?.length) { sourceResources.error = '尚未确认视频落盘，请先核查候选'; return; }
          const form = sourceResources.supplementForms[member.id] || member;
          clearPrimaryResourcePreview();
          clearSourceSupplementPreview();
          sourceResourceRequest++;
          collectionReviewRequest++;
          const paths = new Set(member.candidates.map(candidate => candidate.path));
          const selected = (form.selected_paths || []).filter(path => paths.has(path));
          Object.assign(collectionReview, {show: true, loading: false, saving: false, review_scope: 'supplement',
            supplement_member_id: member.id, supplement_revision: sourceResources.supplements.revision,
            supplement_readonly: sourceResources.supplements.batch?.state !== 'review', supplement_note: form.note || '', error: '',
            code: sourceResources.video.code, title: sourceResources.video.title,
            source_folder: member.staging_folder || '', target_folder: '', collection_folder: '',
            candidates: member.candidates.map(candidate => ({...candidate})), candidate_count: member.candidates.length,
            duplicate_candidates: 0, resources: [], resources_ready: true, resource_warnings: [],
            selected_path: selected.length === 1 ? selected[0] : (member.candidates.length === 1 ? member.candidates[0].path : ''),
            selected_paths: selected.length ? selected : member.candidates.map(candidate => candidate.path),
            mode: form.decision === 'parts' ? 'multipart' : form.decision === 'collection' ? 'collection' : 'single',
            mode_touched: form.decision !== 'pending', preview_path: '', preview_name: '', preview_error: ''});
          sourceResources.show = false;
          await Vue.nextTick();
          document.getElementById('collection-review-dialog')?.focus();
        };
        const applySupplementSnapshot = (data, preserveCandidates = true) => {
          const previous = new Map((sourceResources.supplements?.resources || []).map(item => [item.id, item.candidates || []]));
          sourceResources.supplements = {...data, resources: (data.resources || []).map(item => ({...item,
            candidates: preserveCandidates ? previous.get(item.id) || item.candidates || [] : item.candidates || []}))};
          applySourceReview(data);
          if (data.source_check) sourceResources.check = data.source_check;
          for (const item of sourceResources.supplements.resources) {
            sourceResources.supplementForms[item.id] = {decision: item.decision || 'pending', note: item.note || '',
              selected_paths: [...(item.selected_paths || [])]};
          }
        };
        const resolveSourceSupplementReview = async (action, continueToPublication = false) => {
          if (collectionReview.saving || collectionReview.supplement_readonly) return;
          const code = collectionReview.code, memberId = collectionReview.supplement_member_id;
          const revision = collectionReview.supplement_revision, sourceRequest = sourceResourceRequest;
          const member = sourceResources.supplements?.resources?.find(item => item.id === memberId);
          if (sourceResources.video?.code !== code || sourceResources.supplements?.revision !== revision || !member) {
            collectionReview.error = '补充资源状态已变化，请返回刷新后确认'; return;
          }
          const paths = action === 'single' ? [collectionReview.selected_path]
            : action === 'multipart' ? [...collectionReview.selected_paths] : action === 'collection' ? member.candidates.map(item => item.path) : [];
          if (!paths.length || paths.some(path => !sourceSupplementCandidate(memberId, path))) {
            collectionReview.error = '请先选择当前补充资源的视频'; return;
          }
          const request = ++collectionReviewRequest;
          collectionReview.saving = true; collectionReview.error = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/supplements/' + encodeURIComponent(memberId), {
              method: 'PATCH', headers: {'Content-Type':'application/json'}, body: JSON.stringify({revision,
                decision: action === 'single' ? 'alternative' : action === 'multipart' ? 'parts' : 'collection',
                selected_paths: paths, note: collectionReview.supplement_note})
            });
            const data = await res.json();
            if (request !== collectionReviewRequest || sourceRequest !== sourceResourceRequest || sourceResources.video?.code !== code) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '补充内容判断保存失败');
            applySupplementSnapshot(data);
            sourceResources.notice = '';
            collectionReview.saving = false;
            closeCollectionReview();
            if (continueToPublication) {
              sourceResources.notice = '内容判断已保存。';
              await continueSourceSupplementPublication(memberId);
              return;
            }
            await inspectSourceSupplements();
            if (sourceResources.video?.code === code) showToast('已保存补充内容判断，文件保留在暂存区，原入库版本保留', 'success');
          } catch (error) {
            if (request === collectionReviewRequest && sourceRequest === sourceResourceRequest) collectionReview.error = error.message;
          } finally {
            if (request === collectionReviewRequest) collectionReview.saving = false;
          }
        };

        const continueSourceSupplementPublication = async (memberId = sourceResources.publication_member) => {
          if (!sourceResources.show || sourceResources.loading || sourceResources.saving || !sourceResources.supplements?.batch?.id) return;
          const code = sourceResources.video?.code, batchId = sourceResources.supplements.batch.id;
          const request = ++sourceResourceRequest;
          const current = () => request === sourceResourceRequest && sourceResources.show && sourceResources.video?.code === code;
          sourceResources.saving = true; sourceResources.error = '';
          sourceResources.publication_member = memberId;
          try {
            // A failed finish response may hide a committed review. Read the exact batch before retrying.
            if (sourceResources.publication_retry_batch === batchId) {
              const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications?batch_id=' + encodeURIComponent(batchId));
              const data = await res.json();
              if (!current()) return;
              if (!res.ok || !data.success || data.supplements?.batch?.id !== batchId) throw new Error(data.detail || '暂时无法核查本批审核状态，请重试');
              applySupplementSnapshot(data.supplements, false);
              sourceResources.publication_retry_batch = 0;
            }
            const snapshot = sourceResources.supplements;
            const pending = snapshot.resources.filter(item => !item.decision || item.decision === 'pending').length;
            if (pending) {
              sourceResources.notice = '本批还有 ' + pending + ' 条资源待审核。已保存的判断会保留，请逐条确认后继续发布。';
              return;
            }
            const eligible = snapshot.resources.filter(item => ['success', 'uncertain'].includes(item.status)
              && ['alternative', 'parts'].includes(item.decision) && item.selected_paths?.length);
            const preferred = eligible.find(item => item.id === memberId) || eligible.find(item => item.decision === 'parts') || eligible[0];
            const layout = preferred?.decision === 'parts' ? 'parts' : 'single';
            const selected = layout === 'parts' ? eligible.filter(item => item.decision === 'parts').flatMap(item =>
              item.selected_paths.map(path => ({member_id: item.id, path}))) : preferred ? [{member_id: preferred.id, path: preferred.selected_paths[0]}] : [];
            if (selected.length && (!sourceResources.video.in_emby || sourceResources.video.mdc_status !== 'success')) {
              sourceResources.notice = '判断已保存。原主资源尚未完成正式入库，请先完成原片入库，再继续发布补充文件。';
              return;
            }
            if (layout === 'parts' && selected.length > 50) {
              sourceResources.notice = '判断已保存。分段发布每次最多选择 50 个视频，请仅完成审核后在发布页选择本次文件。';
              return;
            }
            if (snapshot.batch.state === 'review') {
              sourceResources.publication_retry_batch = batchId;
              const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/supplements/finish', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({revision: snapshot.revision})
              });
              const data = await res.json();
              if (!current()) return;
              if (!res.ok || !data.success || data.batch?.id !== batchId || data.batch.state !== 'reviewed') throw new Error(data.detail || '尚未确认本批审核完成');
              applySupplementSnapshot(data);
              sourceResources.publication_retry_batch = 0;
              workbenchRevision.value++; fetchNotifications(true); fetchVideos(videoFilter.page);
            }
            if (!selected.length) {
              sourceResources.notice = '本批内容审核已完成。重复、合集、其他作品和暂缓内容不进入补充发布，文件继续保留。';
              return;
            }
            if (sourceResources.supplements.batch.state !== 'reviewed') throw new Error('当前批次尚未完成审核，请刷新后核查');
            sourceResources.notice = '';
            sourceResources.saving = false;
            await openSupplementPublication(sourceResources.video, {batch_id: batchId, selected, layout,
              ...(layout === 'parts' ? {kind: 'merge_parts'} : {})});
          } catch (error) {
            if (current()) sourceResources.error = '内容判断已保存，尚未进入发布：' + (error.message || '请重试') + '。可点击“继续发布已审核文件”重试。';
          } finally {
            if (request === sourceResourceRequest) sourceResources.saving = false;
          }
        };

        const inspectSourceSupplements = async () => {
          if (sourceResources.loading || sourceResources.saving) return;
          clearPrimaryResourcePreview();
          clearSourceSupplementPreview();
          const request = ++sourceResourceRequest;
          const code = sourceResources.video.code;
          sourceResources.loading = true; sourceResources.error = '';
          try {
            const batchId = sourceResources.video?.supplement_review_batch_id;
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/supplements'
              + (batchId ? '?batch_id=' + encodeURIComponent(batchId) : ''));
            const data = await res.json();
            if (request !== sourceResourceRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '补充资源读取失败');
            sourceResources.supplements = data;
            applySourceReview(data);
            if (data.source_check) sourceResources.check = data.source_check;
            for (const item of data.resources || []) {
              sourceResources.supplementForms[item.id] = {decision: item.decision || 'pending', note: item.note || '',
                selected_paths: item.selected_paths?.length ? [...item.selected_paths] : (item.candidates?.length === 1 ? [item.candidates[0].path] : [])};
            }
          } catch (error) {
            if (request === sourceResourceRequest) sourceResources.error = error.message;
          } finally {
            if (request === sourceResourceRequest) sourceResources.loading = false;
          }
        };
        const saveSourceSupplement = async (member = null) => {
          if (sourceResources.loading || sourceResources.saving) return;
          const form = member ? sourceResources.supplementForms[member.id] : null;
          if (member && (!form || form.decision === 'pending')) { sourceResources.error = '请先选择内容分类'; return; }
          clearSourceSupplementPreview();
          const request = ++sourceResourceRequest;
          const code = sourceResources.video.code;
          sourceResources.saving = true; sourceResources.error = '';
          try {
            const revision = sourceResources.supplements.revision;
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/supplements/' + (member ? member.id : 'finish'), {
              method: member ? 'PATCH' : 'POST', headers: {'Content-Type':'application/json'},
              body: JSON.stringify(member ? {...form, revision} : {revision})
            });
            const data = await res.json();
            if (request !== sourceResourceRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '补充资源确认失败');
            const candidates = new Map((sourceResources.supplements.resources || []).map(item => [item.id, item.candidates || []]));
            sourceResources.supplements = {...data, resources: (data.resources || []).map(item => ({...item, candidates: candidates.get(item.id) || []}))};
            applySourceReview(data);
            showToast(member ? '已记录内容判断，原影片保留' : '本批内容已确认，补充文件保留', 'success');
            workbenchRevision.value++;
            if (!member) {
              sourceResources.saving = false;
              closeSourceResources();
            }
            fetchNotifications(true);
            fetchVideos(videoFilter.page);
          } catch (error) {
            if (request === sourceResourceRequest) sourceResources.error = error.message;
          } finally {
            if (request === sourceResourceRequest) sourceResources.saving = false;
          }
        };

        const supplementPublication = reactive({show: false, loading: false, saving: false, video: null,
          batches: [], batch_id: 0, supplements: null, publications: [], selected: [], kind: 'supplement',
          primary_files: {candidates: [], error: ''}, incorporated_files: [],
          layout: 'single', plan: null, confirmed: false, error: '', review_seed: null, notice: '',
          preview_member: 0, preview_path: '', preview_name: '', preview_error: ''});
        let supplementPublicationRequest = 0;
        let supplementPublicationController = null;
        let supplementPublicationFocus = null;
        const supplementPublicationStateLabel = state => ({draft: '待确认发布', queued: '发布排队中',
          publishing: '正在发布文件', files_published: '文件已发布，等待 Emby 核验',
          library_confirmed: 'Emby 已确认入库', needs_review: '结果待核查'})[state] || state;
        const supplementPublicationCanConfirm = plan => (plan?.state === 'draft' && supplementPublicationPlanCurrent(plan))
          || plan?.state === 'needs_review' || (plan?.state === 'queued' && !plan.job_id);
        const supplementPublicationKind = publication => publication?.manifest?.operation === 'merge_parts' || publication?.operation === 'merge_parts'
          ? 'merge_parts' : typeof publication === 'string' ? publication : publication?.kind;
        const supplementPublicationKindLabel = publication => ({supplement: '另存补充版本', replace: '替换原版',
          merge_parts: '原片与补充合并分段'})[supplementPublicationKind(publication)] || '补充发布';
        const supplementPublicationKey = (memberId, path) => JSON.stringify([memberId, path]);
        const supplementPublicationFileKey = ref => ref?.primary_id ? JSON.stringify(['primary', ref.primary_id])
          : supplementPublicationKey(ref?.member_id, ref?.path);
        const supplementPublicationIncorporatedKeys = computed(() => new Set((supplementPublication.incorporated_files || [])
          .map(ref => supplementPublicationKey(ref.member_id, ref.path))));
        const supplementPublicationReviewedCandidates = computed(() => {
          if (supplementPublication.supplements?.batch?.state !== 'reviewed') return [];
          return (supplementPublication.supplements.resources || []).flatMap(member => {
            if (!['success', 'uncertain'].includes(member.status) || !['alternative', 'parts'].includes(member.decision)) return [];
            const reviewed = new Set(member.selected_paths || []);
            return (member.candidates || []).filter(candidate => reviewed.has(candidate.path)).map(candidate => ({
              ...candidate, member_id: member.id, decision: member.decision,
              incorporated: candidate.incorporated === true
                || supplementPublicationIncorporatedKeys.value.has(supplementPublicationKey(member.id, candidate.path)),
              key: supplementPublicationKey(member.id, candidate.path)
            }));
          });
        });
        const supplementPublicationCandidates = computed(() => supplementPublicationReviewedCandidates.value
          .filter(candidate => supplementPublication.kind === 'replace' || !candidate.incorporated));
        const supplementPublicationIncorporatedFiles = computed(() => supplementPublicationReviewedCandidates.value.filter(candidate => candidate.incorporated));
        const supplementPublicationPrimaryCandidates = computed(() => {
          const seen = new Set();
          return (supplementPublication.primary_files?.candidates || []).filter(candidate => {
            if (typeof candidate?.id !== 'string' || !/^[a-f0-9]{64}$/i.test(candidate.id) || seen.has(candidate.id)) return false;
            seen.add(candidate.id); return true;
          }).map(candidate => ({...candidate, primary_id: candidate.id, key: supplementPublicationFileKey({primary_id: candidate.id})}));
        });
        const supplementPublicationCandidate = ref => ref?.primary_id
          ? (ref.member_id === undefined && ref.path === undefined
            ? supplementPublicationPrimaryCandidates.value.find(candidate => candidate.primary_id === ref.primary_id) : null)
          : supplementPublicationCandidates.value.find(candidate => candidate.member_id === ref?.member_id && candidate.path === ref?.path);
        const supplementPublicationRef = candidate => candidate.primary_id ? {primary_id: candidate.primary_id}
          : {member_id: candidate.member_id, path: candidate.path};
        const supplementPublicationPlanCurrent = plan => {
          if (plan?.manifest?.batch_revision && plan.manifest.batch_revision !== supplementPublication.supplements?.revision) return false;
          if (supplementPublicationKind(plan) !== 'replace' && (plan?.manifest?.selection || []).some(ref => !ref.primary_id
            && supplementPublicationIncorporatedFiles.value.some(candidate => candidate.key === supplementPublicationFileKey(ref)))) return false;
          if (supplementPublicationKind(plan) !== 'merge_parts') return true;
          const primary = (plan.manifest?.selection || []).filter(ref => ref.primary_id);
          return !supplementPublication.primary_files?.error && primary.length > 0
            && primary.length === supplementPublicationPrimaryCandidates.value.length
            && primary.every(ref => supplementPublicationPrimaryCandidates.value.some(candidate => candidate.primary_id === ref.primary_id));
        };
        const supplementPublicationHasActivePlan = () => [supplementPublication.plan, ...supplementPublication.publications]
          .some(plan => ['queued', 'publishing', 'needs_review'].includes(plan?.state));
        const supplementPublicationCanEditSelection = computed(() => !supplementPublication.loading && !supplementPublication.saving
          && !supplementPublicationHasActivePlan()
          && (!supplementPublication.plan || (supplementPublication.plan.state === 'draft'
            && supplementPublicationPlanCurrent(supplementPublication.plan))));
        const supplementPublicationCanStartNewPlan = computed(() => !supplementPublication.loading && !supplementPublication.saving
          && !supplementPublicationHasActivePlan());
        const supplementPublicationSelectionReady = computed(() => {
          const form = supplementPublication, selected = form.selected;
          if (form.supplements?.batch?.state !== 'reviewed' || !selected.every(ref => supplementPublicationCandidate(ref))
            || new Set(selected.map(supplementPublicationFileKey)).size !== selected.length) return false;
          if (form.kind === 'merge_parts') {
            const primary = supplementPublicationPrimaryCandidates.value;
            return form.layout === 'parts' && !form.primary_files?.error && primary.length > 0
              && selected.length >= 2 && selected.length <= 50 && selected.some(ref => !ref.primary_id)
              && primary.every(candidate => selected.some(ref => ref.primary_id === candidate.primary_id));
          }
          return ['supplement', 'replace'].includes(form.kind) && !selected.some(ref => ref.primary_id)
            && (form.layout === 'single' ? selected.length === 1 : form.layout === 'parts' && selected.length >= 2 && selected.length <= 50);
        });
        const clearSupplementPublicationPlayer = () => {
          const player = document.getElementById('supplement-publication-preview');
          if (player) { player.pause?.(); player.removeAttribute?.('src'); player.load?.(); }
          Object.assign(supplementPublication, {preview_member: 0, preview_path: '', preview_name: '', preview_error: ''});
        };
        const invalidateSupplementPublicationPlan = () => {
          supplementPublication.plan = null; supplementPublication.confirmed = false; supplementPublication.error = '';
        };
        const isSupplementPublicationSelected = candidate => supplementPublication.selected.some(ref =>
          supplementPublicationFileKey(ref) === candidate?.key);
        const toggleSupplementPublicationFile = candidate => {
          if (!supplementPublicationCanEditSelection.value) return;
          const actual = supplementPublicationCandidates.value.find(item => item.key === candidate?.key);
          if (!actual) return;
          const index = supplementPublication.selected.findIndex(ref => supplementPublicationFileKey(ref) === actual.key);
          if (index >= 0) supplementPublication.selected.splice(index, 1);
          else if (supplementPublication.layout === 'single') supplementPublication.selected = [supplementPublicationRef(actual)];
          else if (supplementPublication.selected.length < 50) supplementPublication.selected.push(supplementPublicationRef(actual));
          else return;
          invalidateSupplementPublicationPlan();
        };
        const setSupplementPublicationOption = (key, value) => {
          if (!supplementPublicationCanEditSelection.value) return;
          if ((key === 'kind' && !['supplement', 'replace', 'merge_parts'].includes(value)) || (key === 'layout' && !['single', 'parts'].includes(value)) || !['kind', 'layout'].includes(key)) return;
          if (supplementPublication[key] === value || (key === 'layout' && supplementPublication.kind === 'merge_parts')) return;
          supplementPublication[key] = value;
          if (key === 'kind') { supplementPublication.notice = ''; clearSupplementPublicationPlayer(); }
          const incorporated = key === 'kind' && value !== 'replace' ? supplementPublication.selected.filter(ref => !ref.primary_id
            && supplementPublicationIncorporatedFiles.value.some(candidate => candidate.key === supplementPublicationFileKey(ref))).length : 0;
          if (key === 'kind' && value === 'merge_parts') {
            supplementPublication.layout = 'parts';
            supplementPublication.selected = [...supplementPublicationPrimaryCandidates.value.map(supplementPublicationRef),
              ...supplementPublication.selected.filter(ref => !ref.primary_id && supplementPublicationCandidate(ref))];
          } else if (key === 'kind') supplementPublication.selected = supplementPublication.selected.filter(ref => !ref.primary_id && supplementPublicationCandidate(ref));
          if (key === 'layout' && value === 'single' && supplementPublication.selected.length > 1) supplementPublication.selected = supplementPublication.selected.slice(0, 1);
          invalidateSupplementPublicationPlan();
          if (incorporated) supplementPublication.notice = '已移除 ' + incorporated + ' 个已整合到当前原片的补充文件。追加或合并时只能选择新增文件；替换原版可重新选择已整合来源。';
        };
        const setSupplementPublicationPart = (index, next) => {
          if (!supplementPublicationCanEditSelection.value || !Number.isInteger(index) || !Number.isInteger(next)
            || index < 0 || index >= supplementPublication.selected.length || next < 0 || next >= supplementPublication.selected.length || index === next) return;
          const item = supplementPublication.selected.splice(index, 1)[0];
          supplementPublication.selected.splice(next, 0, item);
          invalidateSupplementPublicationPlan();
        };
        const moveSupplementPublicationFile = (index, offset) => {
          if (!Number.isInteger(index) || !Number.isInteger(offset) || ![-1, 1].includes(offset)) return;
          setSupplementPublicationPart(index, index + offset);
        };
        const supplementPublicationFileName = ref => supplementPublicationCandidate(ref)?.name
          || (ref?.primary_id ? '原主资源文件（请重新核查）' : ref?.path || '文件暂不可用');
        const supplementPublicationFileSource = ref => ref?.primary_id
          ? supplementPublicationCandidate(ref)?.source_label || '原主资源' : '补充资源 #' + ref?.member_id;
        const supplementPublicationPreviewUrl = () => {
          const form = supplementPublication, data = form.supplements;
          if (!form.show || !form.video?.code || !data?.revision || !data.batch?.id
            || !supplementPublicationCandidates.value.some(candidate => candidate.member_id === form.preview_member && candidate.path === form.preview_path)) return '';
          return '/api/videos/' + encodeURIComponent(form.video.code) + '/source-resources/supplements/'
            + encodeURIComponent(form.preview_member) + '/preview?path=' + encodeURIComponent(form.preview_path)
            + '&revision=' + encodeURIComponent(data.revision) + '&batch_id=' + encodeURIComponent(data.batch.id);
        };
        const openSupplementPublicationPreview = candidate => {
          if (supplementPublication.loading || supplementPublication.saving) return;
          const actual = supplementPublicationCandidates.value.find(item => item.key === candidate?.key);
          if (!actual) return;
          const same = supplementPublication.preview_member === actual.member_id && supplementPublication.preview_path === actual.path;
          clearSupplementPublicationPlayer();
          if (!same) Object.assign(supplementPublication, {preview_member: actual.member_id,
            preview_path: actual.path, preview_name: actual.name || actual.path});
        };
        const handleSupplementPublicationPreviewError = event => {
          const data = event?.currentTarget?.dataset, form = supplementPublication;
          if (!supplementPublicationPreviewUrl() || (data && (String(data.previewMember) !== String(form.preview_member) || data.previewPath !== form.preview_path))) return;
          form.preview_error = '浏览器暂时无法播放，请单独打开播放或在 CD2 核查内容。';
        };
        const closeSupplementPublication = (returnToSource = true) => {
          if (supplementPublication.saving) return;
          supplementPublicationRequest++;
          supplementPublicationController?.abort(); supplementPublicationController = null;
          clearPrimaryResourcePreview(); clearSupplementPublicationPlayer();
          supplementPublication.show = false;
          if (returnToSource && sourceResources.video?.code === supplementPublication.video?.code) {
            sourceResources.show = true;
            Vue.nextTick().then(() => document.getElementById('source-resources-dialog')?.focus());
          } else supplementPublicationFocus?.focus();
        };
        const supplementPublicationDialogKey = event => {
          if (event.key === 'Escape') { event.stopPropagation(); closeSupplementPublication(); return; }
          if (event.key === 'Tab') trapResourceDialogFocus(event);
        };
        const loadSupplementPublications = async (batchId = supplementPublication.batch_id) => {
          const form = supplementPublication;
          if (!form.show || !form.video?.code || form.saving) return;
          supplementPublicationController?.abort();
          const controller = new AbortController(); supplementPublicationController = controller;
          const request = ++supplementPublicationRequest, code = form.video.code;
          clearPrimaryResourcePreview(); clearSupplementPublicationPlayer(); invalidateSupplementPublicationPlan();
          form.loading = true; form.selected = []; form.notice = ''; form.batch_id = Number(batchId) || 0;
          form.primary_files = {candidates: [], error: ''}; form.incorporated_files = [];
          if (form.review_seed && form.review_seed.batch_id !== form.batch_id) form.review_seed = null;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications'
              + (batchId ? '?batch_id=' + encodeURIComponent(batchId) : ''), {signal: controller.signal});
            const data = await res.json();
            if (request !== supplementPublicationRequest || !form.show || form.video?.code !== code) return;
            if (!res.ok || !data.success) throw new Error(data.detail || '补充发布记录读取失败');
            if (batchId && data.supplements?.batch?.id !== Number(batchId)) throw new Error('发布批次已变化，请重新核查');
            form.batches = data.batches || []; form.supplements = data.supplements || null;
            form.primary_files = data.primary_files || {candidates: [], error: ''};
            form.incorporated_files = data.incorporated_files || [];
            form.batch_id = data.supplements?.batch?.id || Number(batchId) || 0;
            form.publications = data.publications || [];
            if (form.review_seed && form.review_seed.batch_id === form.batch_id) {
              const seed = form.review_seed;
              form.kind = ['supplement', 'replace', 'merge_parts'].includes(seed.kind) ? seed.kind : form.kind;
              const valid = seed.selected.filter(ref => supplementPublicationCandidate(ref));
              const incorporated = form.kind === 'replace' ? 0 : seed.selected.filter(ref => !ref.primary_id && supplementPublicationIncorporatedFiles.value
                .some(candidate => candidate.key === supplementPublicationFileKey(ref))).length;
              form.layout = form.kind === 'merge_parts' ? 'parts' : seed.layout;
              form.selected = valid.filter(ref => form.kind === 'merge_parts' || !ref.primary_id)
                .map(ref => supplementPublicationRef(supplementPublicationCandidate(ref)));
              if (form.kind === 'merge_parts') {
                const missing = supplementPublicationPrimaryCandidates.value.filter(candidate => !form.selected.some(ref => ref.primary_id === candidate.primary_id));
                form.selected = [...missing.map(supplementPublicationRef), ...form.selected];
              }
              form.notice = incorporated
                ? '已移除 ' + incorporated + ' 个已整合到当前原片的补充文件。请只选择新增文件，并核对完整顺序。'
                : valid.length === seed.selected.length
                ? (seed.new_plan ? '已刷新文件并保留可用的选择与顺序。请重新生成发布确认，旧发布记录保持不变。'
                  : form.kind === 'merge_parts' ? '已带入原片与刚审核的补充文件。请在完整顺序中指定 CD1、CD2，再生成发布确认。'
                    : '已带入刚才审核的文件与段内顺序。请核对发布方式和完整顺序，再生成发布确认。')
                : '已审核的部分文件暂时不可用，请重新核查并选择本次发布文件。';
              form.review_seed = null;
            } else if (form.kind === 'merge_parts') form.selected = supplementPublicationPrimaryCandidates.value.map(supplementPublicationRef);
          } catch (error) {
            if (request === supplementPublicationRequest && error.name !== 'AbortError') form.error = error.message || '读取失败，请重试';
          } finally {
            if (request === supplementPublicationRequest) { form.loading = false; supplementPublicationController = null; }
          }
        };
        const openSupplementPublication = async (video = sourceResources.video, reviewSeed = null, requestedBatchId = 0) => {
          if (!video?.code || supplementPublication.saving || sourceResources.loading || sourceResources.saving) return;
          supplementPublicationFocus = document.activeElement;
          supplementPublicationController?.abort(); supplementPublicationRequest++;
          sourceResourceRequest++; clearSourceSupplementPreview(); clearPrimaryResourcePreview();
          sourceResources.show = false;
          Object.assign(supplementPublication, {show: true, loading: false, saving: false, video: {...video},
            batches: [], batch_id: requestedBatchId || reviewSeed?.batch_id || 0, supplements: null, publications: [], selected: [], kind: 'supplement',
            primary_files: {candidates: [], error: ''}, incorporated_files: [],
            layout: 'single', plan: null, confirmed: false, error: '', review_seed: reviewSeed, notice: ''});
          await Vue.nextTick(); document.getElementById('supplement-publication-dialog')?.focus();
          await loadSupplementPublications();
        };
        const prepareSupplementPublication = async () => {
          const form = supplementPublication;
          if (!supplementPublicationCanEditSelection.value || !supplementPublicationSelectionReady.value) return;
          const request = ++supplementPublicationRequest, code = form.video.code;
          form.saving = true; invalidateSupplementPublicationPlan();
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications/plan', {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({batch_id: form.supplements.batch.id, revision: form.supplements.revision,
                selected: form.selected.map(supplementPublicationRef), kind: form.kind, layout: form.layout})
            });
            const data = await res.json();
            if (request !== supplementPublicationRequest || !form.show || form.video?.code !== code) return;
            if (!res.ok || !data.success || !data.publication?.id || !data.publication?.revision) throw new Error(data.detail || '未取得完整发布确认，请重试');
            form.plan = data.publication; form.confirmed = false;
          } catch (error) {
            if (request === supplementPublicationRequest) form.error = error.message || '生成发布确认失败';
          } finally { if (request === supplementPublicationRequest) form.saving = false; }
        };
        const viewSupplementPublication = async publication => {
          const form = supplementPublication;
          if (form.loading || form.saving || !publication?.id) return;
          const code = form.video?.code;
          form.confirmed = false; form.error = '';
          clearPrimaryResourcePreview(); clearSupplementPublicationPlayer();
          if (publication.batch_id !== form.batch_id) await loadSupplementPublications(publication.batch_id);
          if (!form.show || form.video?.code !== code || publication.batch_id !== form.batch_id || form.error) return;
          form.kind = supplementPublicationKind(publication); form.layout = publication.layout;
          form.selected = (publication.manifest?.selection || []).map(supplementPublicationRef);
          form.plan = publication; form.confirmed = false; form.error = '';
        };
        const startNewSupplementPublicationPlan = async () => {
          const form = supplementPublication;
          if (!supplementPublicationCanStartNewPlan.value || !form.show || !form.video?.code) return;
          form.review_seed = {batch_id: form.batch_id, selected: form.selected.map(supplementPublicationRef),
            kind: form.kind, layout: form.layout, new_plan: true};
          await loadSupplementPublications(form.batch_id);
        };
        const confirmSupplementPublication = async () => {
          const form = supplementPublication, plan = form.plan;
          if (form.loading || form.saving || !form.confirmed || !supplementPublicationCanConfirm(plan)) return;
          const request = ++supplementPublicationRequest, code = form.video.code;
          form.saving = true; form.error = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications/' + encodeURIComponent(plan.id) + (plan.state === 'needs_review' ? '/resume' : '/confirm'), {
              method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({revision: plan.revision, confirmed: true})
            });
            const data = await res.json();
            if (request !== supplementPublicationRequest || !form.show || form.video?.code !== code) return;
            if (!res.ok || !data.success || data.queued !== true || !Number.isInteger(data.job_id) || data.job_id <= 0) throw new Error(data.detail || '未取得发布队列回执，请刷新记录后核查');
            noteQueuedJob(data, 'publish_supplement', {code});
            showToast('已排队正式发布；文件发布与 Emby 入库将分别核验', 'success');
            form.saving = false; closeSupplementPublication(false);
            workbenchRevision.value++; fetchVideos(videoFilter.page); fetchTasks(taskFilter.page); fetchNotifications(true);
          } catch (error) {
            if (request === supplementPublicationRequest) form.error = error.message || '发布未排队，请核查后重试';
          } finally { if (request === supplementPublicationRequest) form.saving = false; }
        };

        const openVideoMagnetEditor = (video) => {
          videoMagnetEditor.video = video;
          videoMagnetEditor.magnet = video.magnet || '';
          videoMagnetEditor.error = '';
          videoMagnetEditor.show = true;
          activeActionMenu.value = null;
        };

        const saveVideoMagnet = async () => {
          const video = videoMagnetEditor.video;
          if (!video || videoMagnetEditor.saving) return;
          const magnet = videoMagnetEditor.magnet.trim();
          const autoTransfer = video.media_type !== 'collection';
          if (!isSupportedResourceLink(videoMagnetEditor.magnet)) {
            videoMagnetEditor.error = '请粘贴有效的单条 Magnet（BTIH）或 ed2k 文件链接';
            return;
          }
          videoMagnetEditor.error = '';
          videoMagnetEditor.saving = true;
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/magnet', {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ magnet, auto_transfer: autoTransfer })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || '保存资源链接失败');
            video.magnet = data.magnet;
            if (autoTransfer) {
              const jobId = Number(data.job_id);
              if (data.queued !== true || !Number.isSafeInteger(jobId) || jobId <= 0) {
                throw new Error('资源链接已保存，但未确认转存排队，请核查入库工作台后重试');
              }
              noteQueuedJob(data, 'push_video', {code: video.code});
              video.download_status = 'pending';
            }
            videoMagnetEditor.show = false;
            workbenchRevision.value++;
            showToast(!autoTransfer ? '合集资源链接已保存，请点击“归档合集”继续' : data.duplicate ? '资源链接已保存，转存任务已在队列中' : '资源链接已保存并排队转存，CD2 接受结果待核查', 'success');
            fetchVideos(videoFilter.page);
          } catch (error) {
            videoMagnetEditor.error = error.message || '保存资源链接失败，请稍后重试';
          } finally {
            videoMagnetEditor.saving = false;
          }
        };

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

        const workbenchOverlayOpen = computed(() => workbenchPreview.show || collectionReview.show || sharedResourceReview.show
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

        const transferOutcome = (data, fallback = '转存结果待核验') => {
          const outcome = data?.transfer_outcome;
          if (outcome === 'shared_resource_review' || data?.shared_resource) {
            return { message: data.message || data.error || '遇到相同磁链，请核对已有暂存候选；未重复转存', type: 'warning' };
          }
          if (outcome === 'submitted') {
            return { message: data.message || '新任务已提交至 CD2，文件落盘待核验', type: 'success' };
          }
          if (outcome === 'remote_existing_final' || data?.already_present) {
            return { message: data.message || 'CD2 任务已存在，已检测到媒体库文件，无需重复转存', type: 'info' };
          }
          if (outcome === 'remote_existing_staging' || data?.staging_present) {
            return { message: data.message || 'CD2 任务已存在，已检测到暂存视频，等待整理发布', type: 'warning' };
          }
          if (outcome === 'remote_existing_conflict') {
            return { message: data.error || 'CD2 任务已存在，暂存区和媒体库均有视频，请人工确认', type: 'error' };
          }
          if (outcome === 'remote_existing_missing') {
            return { message: data.error || 'CD2 任务已存在，但未检测到实际视频，未标记为已转存', type: 'error' };
          }
          if (outcome === 'local_protected') {
            return { message: data.message || 'CNMuse 本地记录仍受保护，请先解除本地重复保护', type: 'warning' };
          }
          return { message: data.message || data.error || fallback, type: data.success ? 'success' : 'error' };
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
              ++actorExternalRequest;
              fetchActorExternal(1);
            }
          } catch (error) {
            if (requestId === actorProfileRequest) actorProfile.error = error.message || '加载失败，请稍后重试';
          } finally {
            if (requestId === actorProfileRequest) actorProfile.loading = false;
          }
        };

        const actorIdentityAliases = (actor) => [...new Set((actor?.aliases || [])
          .map(alias => typeof alias === 'string' ? alias : alias?.name).filter(name => name && name !== actor?.name))];
        const actorIdentitySources = (actor) => actor?.identity_sources?.length ? actor.identity_sources : actor ? [actor] : [];
        const actorIdentitySourceCount = (actor) => Number(actor?.source_count) || actorIdentitySources(actor).length;
        const actorIdentitySourceUrl = (source) => /^https?:\/\//i.test(source?.tag_url || '') ? source.tag_url : '';
        const actorIdentityMergeIds = computed(() => {
          const current = Number(actorIdentity.actor?.canonical_actor_id || actorIdentity.actor?.id);
          const target = Number(actorIdentity.target?.canonical_actor_id || actorIdentity.target?.id);
          return actorIdentity.primary === 'target' ? { source: current, target } : { source: target, target: current };
        });
        const actorIdentityReady = computed(() => actorIdentity.show && !actorIdentity.loading && !actorIdentity.saving
          && !!actorIdentity.preview && !actorIdentity.searching
          && (actorIdentity.detachSource ? !!actorIdentity.actor?.identity_revision
            : !!actorIdentity.preview.review_revision));
        const resetActorIdentitySearch = () => {
          ++actorIdentitySearchRequest;
          actorIdentitySearchController?.abort();
          actorIdentitySearchController = null;
          Object.assign(actorIdentity, { searching: false, searched: false, candidates: [], target: null,
            preview: null, detachSource: null, error: '' });
        };
        const closeActorIdentity = (force = false) => {
          if (force !== true && actorIdentity.saving) return;
          ++actorIdentityRequest;
          resetActorIdentitySearch();
          Object.assign(actorIdentity, { show: false, loading: false, saving: false, actor: null });
        };
        const readActorIdentity = async () => {
          const id = actorProfile.id;
          if (!id || !actorIdentity.show || actorIdentity.saving) return;
          const request = ++actorIdentityRequest;
          actorIdentity.loading = true;
          actorIdentity.error = '';
          actorIdentity.preview = null;
          actorIdentity.detachSource = null;
          try {
            const res = await fetch('/api/actors/' + id + '/identity');
            const data = await res.json();
            if (!res.ok || !data.success || !data.actor) throw new Error(data.detail || '无法读取演员身份');
            if (request !== actorIdentityRequest || !actorIdentity.show || id !== actorProfile.id) return;
            actorIdentity.actor = data.actor;
          } catch (error) {
            if (request === actorIdentityRequest && actorIdentity.show) actorIdentity.error = error.message || '无法读取演员身份';
          } finally {
            if (request === actorIdentityRequest) actorIdentity.loading = false;
          }
        };
        const openActorIdentity = async () => {
          if (!actorProfile.data?.actor || actorIdentity.saving || actorReferenceEditor.saving) return;
          closeActorExternalDialog(true);
          closeActorIdentity(true);
          Object.assign(actorIdentity, { show: true, actor: actorProfile.data.actor, query: '', primary: 'current' });
          await readActorIdentity();
        };
        const searchActorIdentity = async () => {
          if (!actorIdentity.show || actorIdentity.loading || actorIdentity.saving) return;
          resetActorIdentitySearch();
          const query = actorIdentity.query.trim();
          if (!query) { actorIdentity.error = '请输入要关联的现有演员姓名或别名'; return; }
          const request = actorIdentitySearchRequest;
          const context = actorIdentityRequest;
          const controller = new AbortController();
          actorIdentitySearchController = controller;
          actorIdentity.searching = true;
          try {
            const res = await fetch('/api/actors?' + new URLSearchParams({ q: query, include_aliases: 'true', limit: '30' }), { signal: controller.signal });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '搜索失败，请重试');
            if (request !== actorIdentitySearchRequest || context !== actorIdentityRequest || !actorIdentity.show) return;
            const currentId = Number(actorIdentity.actor?.canonical_actor_id || actorIdentity.actor?.id);
            const grouped = new Map();
            for (const candidate of data.actors || []) {
              const id = Number(candidate.canonical_actor_id || candidate.id);
              if (!Number.isSafeInteger(id) || id < 1 || id === currentId) continue;
              if (!grouped.has(id)) grouped.set(id, { ...candidate, id, canonical_actor_id: id,
                matched_name: candidate.name, name: candidate.canonical_name || candidate.name });
            }
            actorIdentity.candidates = [...grouped.values()];
            actorIdentity.searched = true;
          } catch (error) {
            if (error.name !== 'AbortError' && request === actorIdentitySearchRequest && context === actorIdentityRequest && actorIdentity.show)
              actorIdentity.error = error.message || '搜索失败，请重试';
          } finally {
            if (request === actorIdentitySearchRequest && context === actorIdentityRequest) {
              actorIdentity.searching = false;
              actorIdentitySearchController = null;
            }
          }
        };
        const selectActorIdentityTarget = (candidate) => {
          if (actorIdentity.saving || actorIdentity.loading) return;
          ++actorIdentityRequest;
          actorIdentity.target = candidate;
          actorIdentity.primary = 'current';
          actorIdentity.preview = null;
          actorIdentity.detachSource = null;
          actorIdentity.error = '';
        };
        const selectActorIdentityPrimary = (primary) => {
          if (actorIdentity.saving || actorIdentity.loading || !['current', 'target'].includes(primary)) return;
          ++actorIdentityRequest;
          actorIdentity.primary = primary;
          actorIdentity.preview = null;
          actorIdentity.error = '';
        };
        const previewActorIdentity = async () => {
          if (!actorIdentity.show || actorIdentity.loading || actorIdentity.saving || actorIdentity.searching || !actorIdentity.target) return;
          const ids = actorIdentityMergeIds.value;
          if (!Number.isSafeInteger(ids.source) || !Number.isSafeInteger(ids.target) || ids.source === ids.target) return;
          const request = ++actorIdentityRequest;
          actorIdentity.loading = true;
          actorIdentity.error = '';
          actorIdentity.preview = null;
          actorIdentity.detachSource = null;
          try {
            const res = await fetch('/api/actors/' + ids.source + '/identity/preview', { method: 'POST',
              headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ target_actor_id: ids.target }) });
            const data = await res.json();
            if (!res.ok || !data.success || !data.preview) throw new Error(data.detail || '无法预览关联结果');
            if (request !== actorIdentityRequest || !actorIdentity.show) return;
            actorIdentity.preview = data.preview;
          } catch (error) {
            if (request === actorIdentityRequest && actorIdentity.show) actorIdentity.error = error.message || '无法预览关联结果';
          } finally { if (request === actorIdentityRequest) actorIdentity.loading = false; }
        };
        const previewActorIdentityDetach = (source) => {
          if (actorIdentity.loading || actorIdentity.saving) return;
          const rootId = Number(actorIdentity.actor?.canonical_actor_id || actorIdentity.actor?.id);
          if (!source?.id || Number(source.id) === rootId || !actorIdentity.actor?.identity_revision) return;
          ++actorIdentityRequest;
          actorIdentity.detachSource = source;
          actorIdentity.preview = { detach: true };
          actorIdentity.error = '';
        };
        const cancelActorIdentityPreview = () => {
          if (actorIdentity.saving || actorIdentity.loading) return;
          ++actorIdentityRequest;
          actorIdentity.preview = null;
          actorIdentity.detachSource = null;
          actorIdentity.error = '';
        };
        const confirmActorIdentity = async () => {
          if (!actorIdentityReady.value) return;
          const request = ++actorIdentityRequest;
          const profileId = actorProfile.id;
          const detached = actorIdentity.detachSource;
          const ids = actorIdentityMergeIds.value;
          const id = detached ? Number(detached.id) : ids.source;
          const payload = detached ? { review_revision: actorIdentity.actor.identity_revision }
            : { target_actor_id: ids.target, review_revision: actorIdentity.preview.review_revision };
          actorIdentity.saving = true;
          actorIdentity.error = '';
          try {
            const res = await fetch('/api/actors/' + id + '/identity/' + (detached ? 'detach' : 'merge'), {
              method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
            const data = await res.json();
            if (!res.ok || !data.success || !data.actor) {
              if (res.status === 409 && request === actorIdentityRequest) {
                actorIdentity.preview = null;
                actorIdentity.detachSource = null;
                actorIdentity.actor = null;
              }
              throw new Error(res.status === 409 ? '演员资料或订阅已变化，请重新读取身份并预览后确认' : data.detail || '保存演员身份失败');
            }
            workbenchRevision.value++;
            await Promise.allSettled([fetchActors(actorFilter.page), fetchLibraryActors(), fetchSubscribedActors(), fetchTaskActors(), fetchStats()]);
            if (request !== actorIdentityRequest || !actorIdentity.show || profileId !== actorProfile.id) return;
            const actor = data.actor;
            closeActorIdentity(true);
            openActorProfile(actor);
            showToast(detached ? '已解除关联；来源、订阅和作品进度已保留' : '已设为同一演员；已保留各来源与同步进度', 'success');
          } catch (error) {
            if (request === actorIdentityRequest && actorIdentity.show) actorIdentity.error = error.message || '保存演员身份失败';
          } finally { if (request === actorIdentityRequest) actorIdentity.saving = false; }
        };
        let releaseActorIdentityDialog = () => {};
        watch(() => actorIdentity.show, (open) => {
          releaseActorIdentityDialog();
          releaseActorIdentityDialog = () => {};
          if (!open) return;
          const previousFocus = document.activeElement;
          const root = document.getElementById('app');
          const wasInert = root?.inert;
          const overflow = document.body.style.overflow;
          document.body.style.overflow = 'hidden';
          if (root) root.inert = true;
          actorIdentityDialogRef.value?.focus({ preventScroll: true });
          releaseActorIdentityDialog = () => {
            document.body.style.overflow = overflow;
            if (root) root.inert = wasInert;
            if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
          };
        }, { flush: 'post' });
        const actorIdentityKeydown = (event) => {
          if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeActorIdentity(); }
          else if (event.key === 'Tab') {
            const panel = actorIdentityDialogRef.value;
            const controls = [...(panel?.querySelectorAll('button:not(:disabled), a[href], input:not(:disabled), summary, [tabindex="0"]') || [])]
              .filter(node => node.tabIndex >= 0 && node.getClientRects().length);
            const first = controls[0], last = controls[controls.length - 1];
            if (!first) { event.preventDefault(); panel?.focus(); }
            else if (event.shiftKey && (document.activeElement === first || document.activeElement === panel || !panel.contains(document.activeElement))) {
              event.preventDefault(); last.focus();
            } else if (!event.shiftKey && (document.activeElement === last || !panel.contains(document.activeElement))) { event.preventDefault(); first.focus(); }
          }
        };

        const actorExternal = reactive({ data: null, loading: false, error: '', busy: '', notice: '', reviewNotice: '', reviewJump: '', page: 1, filter: 'review' });
        let actorExternalRequest = 0;
        let actorExternalAction = 0;
        const externalProfileBusy = computed(() => ['queued', 'running'].includes(actorExternal.data?.profile?.job_status));
        const externalScanBusy = computed(() => ['queued', 'running'].includes(actorExternal.data?.scan?.status));
        const actorBiography = computed(() => {
          const linkedUrl = actorProfile.data?.actor?.xchina_url;
          const profile = actorExternal.data?.profile;
          if (!linkedUrl || profile?.source_url !== linkedUrl || typeof profile?.description !== 'string') return '';
          const text = profile.description.trim();
          return /^这个人很懒[，,\s]*什么都没留下[。.!！\s]*$/.test(text) ? '' : text;
        });
        const actorBiographyLong = computed(() => Array.from(actorBiography.value).length > 96);
        // Key expansion to the actor, association and text, not to the shared view.
        const expandedActorBiography = ref('');
        const actorBiographyKey = computed(() => JSON.stringify([actorProfile.id, actorProfile.data?.actor?.xchina_url, actorBiography.value]));
        const actorBiographyExpanded = computed(() => expandedActorBiography.value === actorBiographyKey.value);
        const actorBiographyText = computed(() => actorBiographyLong.value && !actorBiographyExpanded.value
          ? Array.from(actorBiography.value).slice(0, 96).join('') + '…' : actorBiography.value);
        const toggleActorBiography = () => { expandedActorBiography.value = actorBiographyExpanded.value ? '' : actorBiographyKey.value; };
        // Share one portrait policy across the directory, recent follows and profile.
        // A broken external image falls back to the existing cover, never a broken <img>.
        const failedActorImages = reactive({});
        const actorCoverUrl = (actor, size = 'avatar') => {
          const url = actor?.cover_url ? getCoverUrl(actor.cover_url, size) : '';
          return failedActorImages[url] ? '' : url;
        };
        const usableExternalAvatar = (actor) => {
          const url = actor?.external_avatar_url || '';
          return url.startsWith('/api/actors/' + actor?.id + '/external-avatar?') && !failedActorImages[url] ? url : '';
        };
        const getActorPortraitUrl = (actor, size = 'avatar') => (actor?.avatar_selected && usableExternalAvatar(actor)) || actorCoverUrl(actor, size);
        const actorImageError = (event) => {
          const url = event.target.getAttribute('src');
          if (url) failedActorImages[url] = true;
        };
        const applyActorPortrait = (id, profile) => {
          const fields = { external_avatar_url: profile?.avatar_url || null, avatar_selected: !!profile?.avatar_selected };
          for (const actor of [...actors.value, ...allSubscribedActors.value, actorProfile.data?.actor]) {
            if (actor && actor.id === id) Object.assign(actor, fields);
          }
        };
        const actorUsesExternalAvatar = computed(() => !!(actorProfile.data?.actor?.avatar_selected && usableExternalAvatar(actorProfile.data.actor)));
        const actorPortraitUrl = computed(() => getActorPortraitUrl(actorProfile.data?.actor, 'card'));
        const externalAvatarAvailable = computed(() => !!usableExternalAvatar({
          id: actorProfile.id, external_avatar_url: actorExternal.data?.profile?.avatar_url
        }));
        let releaseActorDialog = () => {};
        watch(() => actorExternalDialog.show, (open) => {
          releaseActorDialog();
          releaseActorDialog = () => {};
          if (!open) return;
          const panel = actorExternalDialogRef.value;
          const previousFocus = document.activeElement;
          const root = document.getElementById('app');
          const wasInert = root?.inert;
          const overflow = document.body.style.overflow;
          document.body.style.overflow = 'hidden';
          if (root) root.inert = true;
          panel?.focus({ preventScroll: true });
          releaseActorDialog = () => {
            document.body.style.overflow = overflow;
            if (root) root.inert = wasInert;
            if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
          };
        }, { flush: 'post' });
        const closeActorExternalDialog = (force = false) => {
          if (force !== true && actorReferenceEditor.saving) return;
          resetActorNameSearch();
          actorExternalDialog.show = false;
        };
        const actorExternalDialogKeydown = (event) => {
          if (event.target.getAttribute?.('role') === 'tab' && ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
            event.preventDefault();
            const tabs = ['profile', 'scan', 'link'];
            const index = tabs.indexOf(actorExternalDialog.tab);
            const next = event.key === 'Home' ? 0 : event.key === 'End' ? 2 : (index + (event.key === 'ArrowRight' ? 1 : 2)) % 3;
            actorExternalDialog.tab = tabs[next];
            document.getElementById('external-' + tabs[next] + '-tab')?.focus();
          } else if (event.key === 'Escape') {
            event.preventDefault(); event.stopPropagation();
            closeActorExternalDialog();
          } else if (event.key === 'Tab') {
            const panel = actorExternalDialogRef.value;
            const controls = [...panel.querySelectorAll('button:not(:disabled), a[href], input:not(:disabled), summary, [tabindex="0"]')]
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
        // Disabling a focused save/page button temporarily moves browser focus to body.
        // Restore a useful target rather than leaving keyboard users outside the dialog.
        watch(() => actorExternal.busy || actorExternal.loading || actorReferenceEditor.saving || actorNameSearch.loading, (busy) => {
          if (!busy && actorExternalDialog.show && document.activeElement === document.body) {
            document.getElementById('external-' + actorExternalDialog.tab + '-tab')?.focus({ preventScroll: true });
          }
        }, { flush: 'post' });
        const openActorExternalDialog = (tab = 'profile') => {
          const actor = actorProfile.data?.actor;
          if (!actor) return;
          closeActorIdentity(true);
          actorReferenceEditor.url = actor.xchina_url || '';
          actorReferenceEditor.aliases = (actor.xchina_aliases || []).join('、');
          actorReferenceEditor.error = '';
          resetActorNameSearch();
          actorNameSearch.query = actor.name || '';
          actorExternalDialog.tab = tab;
          actorExternalDialog.show = true;
          fetchActorExternal();
        };
        const externalScanLabel = computed(() => {
          const scan = actorExternal.data?.scan;
          if (!scan) return '尚未核查';
          if (scan.status === 'complete') return '列表遍历完成';
          if (scan.status === 'incomplete') return '核查未完成';
          if (scan.status === 'unverified') return '完整性未确认 · 已读取 ' + scan.pages_scanned + ' 页';
          return (scan.status === 'queued' ? '已排队' : '正在核查') + ' · ' + scan.pages_scanned + ' / ' + (scan.total_pages || '…') + ' 页';
        });
        const fetchActorExternal = async (page = actorExternal.page) => {
          const id = actorProfile.id;
          if (!id) return;
          const requestId = ++actorExternalRequest;
          actorExternal.loading = true;
          actorExternal.page = page;
          try {
            const res = await fetch('/api/actors/' + id + '/external-data?' + new URLSearchParams({ page: String(page), filter_by: actorExternal.filter }));
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '外部资料读取失败');
            if (requestId !== actorExternalRequest || id !== actorProfile.id) return;
            if (data.profile?.avatar_url && data.profile.updated_at !== actorExternal.data?.profile?.updated_at) {
              delete failedActorImages[data.profile.avatar_url];
            }
            actorExternal.data = data;
            if (Number.isSafeInteger(data.page)) actorExternal.page = data.page;
            applyActorPortrait(id, data.profile);
            actorExternal.error = '';
          } catch (error) {
            if (requestId === actorExternalRequest && id === actorProfile.id) actorExternal.error = error.message || '外部资料读取失败';
          } finally {
            if (requestId === actorExternalRequest) actorExternal.loading = false;
          }
        };
        const queueActorExternal = async (action) => {
          const id = actorProfile.id;
          if (!id || actorExternal.busy) return;
          actorExternal.busy = action;
          actorExternal.error = '';
          try {
            const res = await fetch('/api/actors/' + id + '/external/' + action, { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '提交失败');
            // A scan spans page-sized jobs. Its own progress panel, not page-one completion, is authoritative.
            if (action === 'profile') noteQueuedJob(data, 'xchina_profile', { actor_id: id, name: actorProfile.data?.actor?.name });
            showToast(data.duplicate ? '任务已在队列中，不会重复提交' : (action === 'scan' ? '查漏已排队，将逐页核查完整列表' : '外部资料刷新已排队'), 'info');
            if (id === actorProfile.id) await fetchActorExternal(1);
          } catch (error) {
            if (id === actorProfile.id) actorExternal.error = error.message || '提交失败';
          } finally {
            if (id === actorProfile.id) actorExternal.busy = '';
          }
        };
        const selectExternalAvatar = async (selected) => {
          const id = actorProfile.id;
          if (!id || actorExternal.busy || typeof selected !== 'boolean') return;
          if (selected && !externalAvatarAvailable.value) return;
          if (selected === !!actorProfile.data?.actor?.avatar_selected && !actorExternal.data?.profile?.avatar_auto_select) return;
          actorExternal.busy = 'avatar';
          actorExternal.notice = '';
          ++actorExternalRequest; // Invalidate an in-flight poll holding the previous selection.
          try {
            const res = await fetch('/api/actors/' + id + '/external-avatar', {
              method: 'PATCH', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ selected })
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '头像设置失败');
            if (id === actorProfile.id) {
              ++actorExternalRequest;
              applyActorPortrait(id, data);
              actorExternal.notice = data.avatar_selected ? '已保存：外部头像' : '已保存：作品封面';
              await fetchActorExternal();
            }
            showToast(data.avatar_selected ? '已使用外部头像，名录与追踪页同步更新' : '已恢复作品封面；外部头像仍保留');
          } catch (error) {
            if (id === actorProfile.id) actorExternal.error = error.message || '头像设置失败';
          } finally {
            if (id === actorProfile.id) actorExternal.busy = '';
          }
        };
        const reviewActorExternal = async (work, video, action) => {
          const id = actorProfile.id;
          const scanId = actorExternal.data?.scan?.id;
          if (!id || !scanId || !video?.review_token || actorExternal.busy || actorExternal.loading
              || !['confirm', 'reject', 'undo'].includes(action)) return;
          const operation = ++actorExternalAction;
          actorExternal.busy = 'match:' + work.url + ':' + video.id;
          actorExternal.error = '';
          actorExternal.reviewNotice = '';
          actorExternal.reviewJump = '';
          ++actorExternalRequest; // A poll predating this decision must not restore stale candidates.
          try {
            const res = await fetch('/api/actors/' + id + '/external-match', {
              method: 'PATCH', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ scan_id: scanId, work_url: work.url, video_id: video.id, action, review_token: video.review_token })
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '核对结果保存失败');
            if (id !== actorProfile.id || operation !== actorExternalAction) return;
            ++actorExternalRequest;
            actorExternal.reviewNotice = action === 'confirm'
              ? (data.screenshot_job ? '已确认同片；截图已排队自动缓存，完成后可在影视片库查看。入库状态未改变。'
                : '已确认同片；仅保存对应关系，入库状态未改变。')
              : action === 'reject' ? '已排除此候选，记录仍保留，可在待核对作品下撤销。' : '已撤销人工决定，按当前片库重新核对。';
            if (action === 'confirm' && data.screenshot_job) {
              noteQueuedJob(data.screenshot_job, 'xchina_screenshot', { actor_id: id, work_url: work.url });
            }
            actorExternal.reviewJump = action === 'confirm' ? 'confirmed' : 'review';
            await fetchActorExternal();
            // A confirmed relationship enriches the video payload with external screenshots.
            // Refresh an already-open library immediately instead of waiting for tab navigation.
            if (currentTab.value === 'videos') await fetchVideos(videoFilter.page);
          } catch (error) {
            if (id === actorProfile.id && operation === actorExternalAction) actorExternal.error = error.message || '核对结果保存失败';
          } finally {
            if (id === actorProfile.id && operation === actorExternalAction) actorExternal.busy = '';
          }
        };
        const filterExternalWorks = (filter) => { actorExternal.filter = filter; fetchActorExternal(1); };

        const actorNameSearchSuggestions = computed(() => [...new Set([
          actorProfile.data?.actor?.name || '',
          ...actorReferenceEditor.aliases.split(/[、,，\n]/)
        ].map(name => name.trim()).filter(name => name.length >= 2 && name.length <= 30))].slice(0, 5));
        const resetActorNameSearch = () => {
          ++actorNameSearchRequest;
          actorNameSearchController?.abort();
          actorNameSearchController = null;
          Object.assign(actorNameSearch, { loading: false, candidates: [], error: '', searched: false, hasMore: false, cached: false, selectedName: '' });
        };
        const useActorSearchName = (name) => {
          resetActorNameSearch();
          actorNameSearch.query = name;
        };
        const searchActorReference = async () => {
          const id = actorProfile.id;
          if (!id || !actorExternalDialog.show || actorNameSearch.loading || actorReferenceEditor.saving) return;
          resetActorNameSearch();
          const query = actorNameSearch.query.trim();
          if (query.length < 2 || query.length > 30) {
            actorNameSearch.error = '请填写 2–30 个字符的姓名或别名';
            return;
          }
          const requestId = actorNameSearchRequest;
          const controller = new AbortController();
          actorNameSearchController = controller;
          actorNameSearch.loading = true;
          let timedOut = false;
          const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 70000);
          try {
            const res = await fetch('/api/actors/' + id + '/external-search', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ query }), signal: controller.signal
            });
            const data = await res.json();
            if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '搜索失败，请稍后重试');
            if (requestId !== actorNameSearchRequest || id !== actorProfile.id || !actorExternalDialog.show) return;
            actorNameSearch.candidates = (Array.isArray(data.candidates) ? data.candidates : [])
              .filter(item => item && typeof item.name === 'string' && /^https:\/\/xchina\.co\/model\/id-[a-zA-Z0-9]+\.html$/.test(item.url))
              .map(item => ({ name: item.name, url: item.url, match: item.match,
                avatar_url: typeof item.avatar_url === 'string' && /^\/api\/xchina\/search-avatar\/[a-f0-9]{64}\.jpg$/.test(item.avatar_url) ? item.avatar_url : '',
                avatarFailed: false }));
            actorNameSearch.hasMore = !!data.has_more;
            actorNameSearch.cached = !!data.cached;
            actorNameSearch.searched = true;
          } catch (error) {
            if (requestId === actorNameSearchRequest && id === actorProfile.id && actorExternalDialog.show) {
              actorNameSearch.error = timedOut ? '搜索超时，可稍后重试或直接填写资料链接' : (error.name === 'AbortError' ? '搜索已取消' : error.message || '搜索失败，请稍后重试');
            }
          } finally {
            clearTimeout(timer);
            if (requestId === actorNameSearchRequest && id === actorProfile.id) {
              actorNameSearch.loading = false;
              actorNameSearchController = null;
            }
          }
        };
        const actorSearchAvatarError = (candidate) => {
          if (actorNameSearch.candidates.includes(candidate)) candidate.avatarFailed = true;
        };
        const chooseActorSearchCandidate = (candidate) => {
          if (actorReferenceEditor.saving || !actorNameSearch.candidates.includes(candidate)) return;
          // Selection edits the draft only. Saving is a separate, explicit write.
          actorReferenceEditor.url = candidate.url;
          actorReferenceEditor.error = '';
          actorNameSearch.selectedName = candidate.name;
        };

        const saveActorReference = async () => {
          if (!actorProfile.id || actorReferenceEditor.saving || actorExternal.busy) return;
          actorReferenceEditor.error = '';
          actorReferenceEditor.saving = true;
          const actorId = actorProfile.id;
          const actorName = actorProfile.data?.actor?.name || '';
          const linkedUrl = actorReferenceEditor.url.trim();
          try {
            const res = await fetch('/api/actors/' + actorId + '/external-reference', {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                xchina_url: linkedUrl,
                aliases: actorReferenceEditor.aliases.split(/[、,，\n]/).map(value => value.trim()).filter(Boolean),
                refresh_profile: !!linkedUrl
              })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || '保存失败');
            if (data.profile_refresh?.job_id) noteQueuedJob(data.profile_refresh, 'xchina_profile', { actor_id: actorId, name: actorName });
            if (actorProfile.id === actorId && actorProfile.data) {
              if ((actorProfile.data.actor.xchina_url || '') !== data.xchina_url) {
                applyActorPortrait(actorId, null);
                actorExternal.data = null;
                expandedActorBiography.value = '';
                actorExternal.notice = '';
                actorExternal.reviewNotice = '';
                actorExternal.reviewJump = '';
              }
              actorProfile.data.actor.xchina_url = data.xchina_url;
              actorProfile.data.actor.xchina_aliases = data.xchina_aliases;
              if (data.profile_refresh?.job_id) {
                actorExternal.data = { ...actorExternal.data, linked: true,
                  profile: { ...actorExternal.data?.profile, source_url: data.xchina_url, job_status: 'queued', avatar_auto_select: true, error: null } };
              }
              resetActorNameSearch();
              actorExternalDialog.tab = 'profile';
              ++actorExternalRequest;
              await fetchActorExternal(1);
            }
            showToast(!data.xchina_url ? '已取消关联，图片已恢复作品封面'
              : data.profile_refresh?.job_id ? (data.profile_refresh.duplicate
                ? '关联已保存；资料刷新已在队列中，完成后更新简介并优先使用可用外部头像'
                : '关联已保存；资料刷新已排队，完成后更新简介并优先使用可用外部头像')
                : '关联已保存；请点击刷新资料', data.profile_refresh?.job_id ? 'info' : 'success');
          } catch (error) {
            if (actorProfile.id === actorId) actorReferenceEditor.error = error.message || '保存失败';
          } finally {
            actorReferenceEditor.saving = false;
          }
        };

        const openActorProfile = (actor, updateUrl = true) => {
          const id = Number(actor?.id);
          if (!Number.isSafeInteger(id) || id < 1) return;
          closeActorIdentity(true);
          ++actorExternalRequest;
          ++actorExternalAction;
          Object.assign(actorExternal, { data: null, loading: false, error: '', busy: '', notice: '', reviewNotice: '', reviewJump: '', page: 1, filter: 'review' });
          expandedActorBiography.value = '';
          actorProfile.id = id;
          actorProfile.data = null;
          actorProfile.scope = 'pending';
          actorProfile.stage = 'all';
          closeActorExternalDialog(true);
          currentTab.value = 'actors';
          if (updateUrl) {
            const url = new URL(window.location.href);
            url.searchParams.set('actor', String(id));
            window.history.pushState({}, '', url);
          }
          fetchActorProfile(1);
          fetchActorExternal(1);
          window.scrollTo({ top: 0, behavior: 'auto' });
        };

        const closeActorProfile = () => {
          closeActorIdentity(true);
          ++actorProfileRequest;
          ++actorExternalRequest;
          actorProfile.id = null;
          expandedActorBiography.value = '';
          closeActorExternalDialog(true);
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
          subscribed_only: actorFilter.subscribed_only, segment: actorFilter.segment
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

        const formatFileSize = (bytes) => {
          const size = Number(bytes || 0);
          if (size >= 1024 ** 3) return (size / 1024 ** 3).toFixed(2) + ' GiB';
          if (size >= 1024 ** 2) return (size / 1024 ** 2).toFixed(1) + ' MiB';
          return size + ' B';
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

        let leftoverRequest = 0;
        const closeLeftoverReview = () => {
          leftoverRequest += 1;
          leftoverReview.show = false;
          leftoverReview.preview_path = '';
          leftoverReview.preview_name = '';
          leftoverReview.preview_error = '';
        };

        const leftoverResourceQuery = () => leftoverReview.resource_id
          ? '&resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
        const leftoverPreviewUrl = (path) => '/api/videos/' + encodeURIComponent(leftoverReview.code)
          + '/collection-leftovers/preview?path=' + encodeURIComponent(path) + leftoverResourceQuery();

        const openLeftoverPreview = (candidate) => {
          if (!candidate?.candidate_path) return;
          if (leftoverReview.preview_path === candidate.candidate_path) {
            leftoverReview.preview_path = '';
            leftoverReview.preview_name = '';
            leftoverReview.preview_error = '';
            return;
          }
          leftoverReview.preview_path = candidate.candidate_path;
          leftoverReview.preview_name = candidate.name || candidate.candidate_path;
          leftoverReview.preview_error = '';
        };

        const handleLeftoverPreviewError = () => {
          leftoverReview.preview_error = '浏览器无法直接播放该格式，建议使用“在 CD2 打开”检查。';
        };

        const openCollectionLeftovers = async (video, resourceId = 0) => {
          const requestId = ++leftoverRequest;
          leftoverReview.show = true;
          leftoverReview.loading = true;
          leftoverReview.code = video.code;
          leftoverReview.resource_id = Number(resourceId || video.resource_id || 0);
          leftoverReview.title = video.title;
          leftoverReview.candidates = [];
          leftoverReview.selected_ids = [];
          leftoverReview.target_code = '';
          leftoverReview.warning = '';
          leftoverReview.preview_path = '';
          leftoverReview.preview_name = '';
          leftoverReview.preview_error = '';
          activeActionMenu.value = null;
          try {
            const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/collection-leftovers/refresh' + suffix, {method: 'POST'});
            const data = await res.json();
            if (requestId !== leftoverRequest) return;
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '剩余候选读取失败');
            leftoverReview.source_folder = data.source_folder || '';
            leftoverReview.candidates = data.candidates || [];
            leftoverReview.selected_ids = leftoverReview.candidates
              .filter(item => item.state === 'assigned_pending')
              .map(item => item.id);
            const assignedTarget = leftoverReview.candidates.find(item => item.state === 'assigned_pending' && item.assigned_code);
            leftoverReview.target_code = assignedTarget?.assigned_code || '';
            leftoverReview.warning = data.warning || '';
          } catch(e) {
            if (requestId !== leftoverRequest) return;
            closeLeftoverReview();
            showToast('读取剩余候选失败: ' + e.message, 'error');
          } finally {
            if (requestId === leftoverRequest || !leftoverReview.show) leftoverReview.loading = false;
          }
        };

        let sharedResourceRequest = 0;
        let sharedResourceFocus = null;
        const closeSharedResource = () => {
          if (sharedResourceReview.saving) return;
          if (sharedResourceReview.mode === 'group') workbenchRevision.value++;
          sharedResourceRequest++;
          sharedResourceReview.show = false;
          sharedResourceReview.loading = false;
          sharedResourceReview.refreshing_source = '';
          sharedResourceReview.warning = '';
          sharedResourceReview.error = '';
          sharedResourceReview.selected_keys = [];
          sharedResourceReview.preview_key = '';
          sharedResourceReview.preview_error = '';
          sharedResourceReview.related_videos = [];
          sharedResourceReview.same_title_in_library = [];
          sharedResourceReview.source_reads = {};
          sharedResourceReview.candidates = [];
          sharedResourceFocus?.focus?.();
        };
        const sharedResourceDialogKey = event => {
          if (event.key === 'Escape') {
            event.stopPropagation();
            closeSharedResource();
          } else if (event.key === 'Tab') trapResourceDialogFocus(event);
        };

        const openSharedResource = async (video, mode = 'current') => {
          if (sharedResourceReview.saving) return;
          const request = ++sharedResourceRequest;
          if (!sharedResourceReview.show) sharedResourceFocus = document.activeElement;
          sharedResourceReview.show = true;
          sharedResourceReview.mode = mode;
          sharedResourceReview.groupSelected = 0;
          sharedResourceReview.loading = true;
          sharedResourceReview.refreshing_source = '';
          sharedResourceReview.code = video.code;
          sharedResourceReview.title = video.title;
          sharedResourceReview.message = '';
          sharedResourceReview.warning = '';
          sharedResourceReview.error = '';
          sharedResourceReview.selected_keys = [];
          sharedResourceReview.preview_key = '';
          sharedResourceReview.preview_error = '';
          sharedResourceReview.related_videos = [];
          sharedResourceReview.same_title_in_library = [];
          sharedResourceReview.source_reads = {};
          sharedResourceReview.candidates = [];
          activeActionMenu.value = null;
          Vue.nextTick().then(() => {
            if (request === sharedResourceRequest) document.getElementById('shared-resource-dialog')?.focus();
          });
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/shared-resource');
            const data = await res.json();
            if (request !== sharedResourceRequest) return;
            if (!res.ok || data.success !== true) throw new Error(data.detail || data.message || '共享资源读取失败');
            if (data.code && data.code !== video.code) throw new Error('返回的影片已变化，请重新打开审核');
            sharedResourceReview.message = data.message || '';
            sharedResourceReview.warning = data.warning || '';
            sharedResourceReview.related_videos = data.related_videos || [];
            sharedResourceReview.same_title_in_library = Array.isArray(data.same_title_in_library)
              ? [...new Set(data.same_title_in_library.filter(code => typeof code === 'string' && code.trim()))] : [];
            sharedResourceReview.candidates = applySharedScanEvidence(data.candidates || []);
          } catch(e) {
            if (request === sharedResourceRequest) sharedResourceReview.error = '读取共享资源失败：' + e.message;
          } finally {
            if (request === sharedResourceRequest) sharedResourceReview.loading = false;
          }
        };

        const refreshSharedCandidateSource = async (source) => {
          if (!sharedResourceReview.show || sharedResourceReview.loading || sharedResourceReview.saving) return;
          const sourceKey = sharedSourceKey(source);
          const currentSource = sharedRefreshSources.value.find(item => sharedSourceKey(item) === sourceKey);
          if (!currentSource) return;
          if (sharedResourceReview.groupSelected && !confirm('重新读取暂存文件将清除尚未保存的选择，继续读取？')) return;
          sharedResourceReview.groupSelected = 0;
          const sourceCode = currentSource.code;
          const resourceId = currentSource.resource_id ?? 0;
          const targetCode = sharedResourceReview.code;
          const request = ++sharedResourceRequest;
          sharedResourceReview.loading = true;
          sharedResourceReview.refreshing_source = sourceCode;
          sharedResourceReview.error = '';
          sharedResourceReview.selected_keys = [];
          sharedResourceReview.preview_key = '';
          sharedResourceReview.preview_error = '';
          try {
            const suffix = resourceId ? '?resource_id=' + encodeURIComponent(resourceId) : '';
            const refreshed = await fetch('/api/videos/' + encodeURIComponent(sourceCode)
              + '/collection-leftovers/refresh' + suffix, {method: 'POST'});
            const refreshData = await refreshed.json();
            if (request !== sharedResourceRequest) return;
            if (!refreshed.ok || refreshData.success !== true) {
              throw new Error(refreshData.detail || refreshData.message || '暂存文件读取失败');
            }
            sharedResourceReview.warning = [...new Set([sharedResourceReview.warning, refreshData.warning].filter(Boolean))].join('；');
            const res = await fetch('/api/videos/' + encodeURIComponent(targetCode) + '/shared-resource');
            const data = await res.json();
            if (request !== sharedResourceRequest) return;
            if (!res.ok || data.success !== true) throw new Error(data.detail || data.message || '共享资源读取失败');
            if (data.code && data.code !== targetCode) throw new Error('返回的影片已变化，请重新打开审核');
            sharedResourceReview.message = data.message || '';
            sharedResourceReview.warning = [...new Set([refreshData.warning, data.warning].filter(Boolean))].join('；');
            sharedResourceReview.related_videos = data.related_videos || [];
            sharedResourceReview.same_title_in_library = Array.isArray(data.same_title_in_library)
              ? [...new Set(data.same_title_in_library.filter(code => typeof code === 'string' && code.trim()))] : [];
            if (refreshData.scan_completed === true && !refreshData.warning
                && Number.isSafeInteger(refreshData.scanned_candidate_count) && refreshData.scanned_candidate_count >= 0
                && Array.isArray(refreshData.scanned_candidate_paths)
                && refreshData.scanned_candidate_paths.every(path => typeof path === 'string' && path)) {
              sharedResourceReview.source_reads = {...sharedResourceReview.source_reads, [sourceKey]: {
                scanned_candidate_count: refreshData.scanned_candidate_count,
                scanned_candidate_paths: [...refreshData.scanned_candidate_paths],
                missing_count: 0,
                no_pending: refreshData.pending_count === 0
                  || (Array.isArray(refreshData.candidates) && refreshData.candidates.length === 0)
              }};
            }
            sharedResourceReview.candidates = applySharedScanEvidence(data.candidates || []);
          } catch(e) {
            if (request === sharedResourceRequest) sharedResourceReview.error = '读取暂存文件失败：' + e.message;
          } finally {
            if (request === sharedResourceRequest) {
              sharedResourceReview.loading = false;
              sharedResourceReview.refreshing_source = '';
            }
          }
        };

        const openSharedCandidateSource = async (source) => {
          if (sharedResourceReview.saving) return;
          const targetCode = sharedResourceReview.code;
          closeSharedResource();
          const resourceId = Number(source.resource_id || 0);
          const opening = openCollectionLeftovers(source, resourceId);
          const requestId = leftoverRequest;
          await opening;
          // Suggest the record that hit the duplicate, but never overwrite a
          // saved grouping or save/publish anything without explicit review.
          if (requestId === leftoverRequest && leftoverReview.show
              && leftoverReview.code === source.code && leftoverReview.resource_id === resourceId
              && !leftoverReview.target_code && source.code !== targetCode) {
            leftoverReview.target_code = targetCode;
          }
        };

        const toggleSharedCandidate = item => {
          if (sharedCandidateDisabled(item)) return;
          const key = sharedCandidateKey(item);
          const selected = sharedResourceReview.selected_keys;
          const index = selected.indexOf(key);
          if (index >= 0) selected.splice(index, 1);
          else if (selected.length < 50) selected.push(key);
          else sharedResourceReview.error = '每次最多确认 50 个候选，请分批处理。';
        };
        const moveSharedCandidate = (item, direction) => {
          if (sharedResourceReview.saving || ![-1, 1].includes(direction)) return;
          const index = sharedResourceReview.selected_keys.indexOf(sharedCandidateKey(item));
          const next = index + direction;
          if (index < 0 || next < 0 || next >= sharedResourceReview.selected_keys.length) return;
          const keys = [...sharedResourceReview.selected_keys];
          [keys[index], keys[next]] = [keys[next], keys[index]];
          sharedResourceReview.selected_keys = keys;
        };
        const sharedCandidatePreviewUrl = item => '/api/videos/' + encodeURIComponent(item.source_code)
          + '/collection-leftovers/preview?path=' + encodeURIComponent(item.candidate_path)
          + (item.resource_id ? '&resource_id=' + encodeURIComponent(item.resource_id) : '');
        const openSharedPreview = item => {
          if (sharedResourceReview.loading || sharedResourceReview.saving || !item?.candidate_path) return;
          const key = sharedCandidateKey(item);
          sharedResourceReview.preview_key = sharedResourceReview.preview_key === key ? '' : key;
          sharedResourceReview.preview_error = '';
        };
        const handleSharedPreviewError = event => {
          if (!sharedResourceReview.preview_key
              || event?.currentTarget?.dataset?.previewKey !== sharedResourceReview.preview_key) return;
          sharedResourceReview.preview_error = '暂时无法播放此候选，可稍后重试或在 CD2 打开核查。';
        };
        const confirmSharedCandidates = async () => {
          if (sharedResourceReview.saving || sharedResourceReview.loading) return;
          if (!sharedConfirmationReady.value) {
            sharedResourceReview.error = '请从同一来源选择可确认的文件；状态已变化时，请重新读取审核记录。';
            return;
          }
          const selected = [...sharedSelectedCandidates.value];
          const target = sharedResourceReview.code;
          const action = selected.length === 1 ? 'single' : 'multipart';
          const order = selected.map((item, index) => (action === 'multipart' ? 'CD' + (index + 1) + ' · ' : '')
            + (item.name || item.candidate_path)).join('\n');
          if (!window.confirm('确认将以下文件归到当前影片 [' + target + '] 并排队发布？\n\n' + order
            + '\n\n将从现有暂存区移动所选文件，不会重新转存磁链。')) return;
          const request = sharedResourceRequest;
          sharedResourceReview.saving = true;
          sharedResourceReview.error = '';
          sharedResourceReview.preview_key = '';
          try {
            const res = await fetch('/api/videos/' + encodeURIComponent(target) + '/shared-resource/confirm', {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({source_code: selected[0].source_code, resource_id: selected[0].resource_id || 0,
                review_revision: selected[0].review_revision, candidate_ids: selected.map(item => item.id), action})
            });
            const data = await res.json();
            if (request !== sharedResourceRequest) return;
            if (!res.ok || data.success !== true || data.queued !== true
                || !Number.isSafeInteger(data.job_id) || data.job_id <= 0) {
              throw new Error(data.detail || data.message || '尚未确认排队结果，请重新读取审核记录后核查。');
            }
            noteQueuedJob(data, action === 'multipart' ? 'publish_assigned_collection_parts' : 'publish_assigned_collection_main',
              {source_code: selected[0].source_code, target_code: target, candidate_ids: selected.map(item => item.id)});
            workbenchRevision.value++;
            sharedResourceReview.saving = false;
            closeSharedResource();
            showToast(data.message || '已确认归属并进入发布队列', 'success');
          } catch(e) {
            if (request === sharedResourceRequest) sharedResourceReview.error = '确认未完成：' + e.message;
          } finally {
            if (request === sharedResourceRequest) sharedResourceReview.saving = false;
          }
        };

        const toggleLeftoverCandidate = (candidate) => {
          if (!candidate?.id || leftoverReview.saving) return;
          const id = Number(candidate.id);
          const index = leftoverReview.selected_ids.indexOf(id);
          if (index >= 0) leftoverReview.selected_ids.splice(index, 1);
          else leftoverReview.selected_ids.push(id);
          if (candidate.assigned_code && leftoverReview.target_code !== candidate.assigned_code) {
            leftoverReview.target_code = candidate.assigned_code;
          }
        };

        const assignCollectionLeftovers = async () => {
          const ids = leftoverReview.selected_ids.map(Number).filter(Number.isSafeInteger);
          const target = String(leftoverReview.target_code || '').trim();
          if (!ids.length) return showToast('请先选择要分组的候选', 'warning');
          if (!target) return showToast('请输入目标番号后再保存分组', 'warning');
          leftoverReview.saving = true;
          try {
            const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
            const res = await fetch('/api/videos/' + encodeURIComponent(leftoverReview.code) + '/collection-leftovers/assign' + suffix, {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({candidate_ids: ids, target_code: target})
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '分组保存失败');
            leftoverReview.candidates = leftoverReview.candidates.map(item => ids.includes(Number(item.id))
              ? {...item, state: 'assigned_pending', assigned_code: target,
                 note: '已保存分组，等待确认发布'} : item);
            showToast(data.message || '已保存分组，尚未移动文件', 'success');
          } catch(e) {
            showToast('保存共享资源分组失败: ' + e.message, 'error');
          } finally { leftoverReview.saving = false; }
        };

        const publishAssignedCollectionLeftovers = async (action = 'single') => {
          const ids = leftoverReview.selected_ids.map(Number).filter(Number.isSafeInteger);
          const target = String(leftoverReview.target_code || '').trim();
          if (!ids.length) return showToast('请先选择已分组的候选', 'warning');
          if (!target) return showToast('请输入目标番号后再排队发布', 'warning');
          if (action === 'single' && ids.length !== 1) return showToast('单片发布只能选择一个候选', 'warning');
          if (action === 'multipart' && ids.length < 2) return showToast('分集发布至少选择两个候选', 'warning');
          if (!window.confirm('确认将选中的候选发布到 [' + target + ']？\n不会重新提交磁链，会从现有暂存区移动已确认文件。')) return;
          leftoverReview.saving = true;
          try {
            const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
            const res = await fetch('/api/videos/' + encodeURIComponent(leftoverReview.code) + '/collection-leftovers/publish-assigned' + suffix, {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({candidate_ids: ids, target_code: target, action})
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '共享资源发布排队失败');
            noteQueuedJob(data, action === 'multipart' ? 'publish_assigned_collection_parts' : 'publish_assigned_collection_main', {
              source_code: leftoverReview.code, target_code: target, candidate_ids: ids
            });
            showToast(data.message || '已进入串行发布队列', 'success');
          } catch(e) {
            showToast('共享资源发布排队失败: ' + e.message, 'error');
          } finally { leftoverReview.saving = false; }
        };

        const ignoreCollectionLeftover = async (candidate) => {
          if (!candidate?.id || leftoverReview.saving) return;
          leftoverReview.saving = true;
          try {
            const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
            const res = await fetch('/api/videos/' + encodeURIComponent(leftoverReview.code)
              + '/collection-leftovers/' + encodeURIComponent(candidate.id) + '/ignore' + suffix, { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.message || '标记失败');
            leftoverReview.candidates = leftoverReview.candidates.filter(item => item.id !== candidate.id);
            const current = videos.value.find(item => item.code === leftoverReview.code);
            if (current && !leftoverReview.resource_id) current.leftover_candidate_count = Math.max(0, Number(current.leftover_candidate_count || 0) - 1);
            showToast('已标记暂不处理，CD2 文件仍保留', 'info');
          } catch(e) {
            showToast('标记剩余候选失败: ' + e.message, 'error');
          } finally {
            leftoverReview.saving = false;
          }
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

        const resetTaskSelection = () => {
          selectedTaskIds.clear();
        };

        const fetchTaskActors = async () => {
          try {
            const res = await fetch('/api/tasks/actors');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            taskActors.value = data.actors || [];
            return true;
          } catch(e) {
            console.error(e);
            return false;
          }
        };

        let taskRequestId = 0;
        let taskAbortController = null;
        let taskPendingKey = '';
        let taskTimer = null;
        const taskQueryKey = () => {
          const params = new URLSearchParams({ page: String(taskFilter.page), limit: String(taskFilter.limit) });
          if (taskFilter.status !== 'all') params.set('status', taskFilter.status);
          if (taskFilter.q.trim()) params.set('q', taskFilter.q.trim());
          if (taskFilter.actor) params.set('actor', taskFilter.actor);
          return params.toString();
        };
        const fetchTasks = async (page = taskFilter.page, { clearSelection = true } = {}) => {
          clearTimeout(taskTimer);
          taskTimer = null;
          taskFilter.page = page;
          const key = taskQueryKey();
          if (taskAbortController && taskPendingKey === key) return;
          if (clearSelection) resetTaskSelection();
          const requestId = ++taskRequestId;
          if (taskAbortController) taskAbortController.abort();
          const controller = new AbortController();
          taskAbortController = controller;
          taskPendingKey = key;
          taskLoading.value = true;
          taskError.value = '';
          const isCurrent = () => requestId === taskRequestId && key === taskQueryKey();
          try {
            const res = await fetch('/api/tasks?' + key, { signal: controller.signal });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            if (!isCurrent()) return;
            tasks.value = data.tasks || [];
            taskTotal.value = data.total || 0;
            const visible = new Set(tasks.value.map(task => task.id));
            for (const id of selectedTaskIds) if (!visible.has(id)) selectedTaskIds.delete(id);
          } catch(e) {
            if (e.name !== 'AbortError' && isCurrent()) taskError.value = '获取转存任务失败，请重试';
          } finally {
            if (requestId === taskRequestId) {
              taskLoading.value = false;
              taskAbortController = null;
              taskPendingKey = '';
            }
          }
        };
        const debounceFetchTasks = () => {
          clearTimeout(taskTimer);
          ++taskRequestId;
          if (taskAbortController) taskAbortController.abort();
          taskAbortController = null;
          taskPendingKey = '';
          taskFilter.page = 1;
          taskLoading.value = true;
          taskError.value = '';
          resetTaskSelection();
          taskTimer = setTimeout(() => fetchTasks(1), 250);
        };

        const selectTaskStatus = (status) => {
          taskFilter.status = status;
          fetchTasks(1);
        };

        const selectTaskActor = (actor) => {
          taskFilter.actor = actor;
          taskActorMenuOpen.value = false;
          fetchTasks(1);
        };

        const toggleTaskSelection = (taskId) => {
          if (taskLoading.value || taskError.value) return;
          if (selectedTaskIds.has(taskId)) selectedTaskIds.delete(taskId);
          else selectedTaskIds.add(taskId);
        };

        const toggleAllVisibleTasks = () => {
          if (taskLoading.value || taskError.value) return;
          if (allVisibleTasksSelected.value) {
            tasks.value.forEach(task => selectedTaskIds.delete(task.id));
          } else {
            tasks.value.forEach(task => selectedTaskIds.add(task.id));
          }
        };

        const batchReleaseTasks = async () => {
          if (taskLoading.value || taskError.value) return;
          const ids = [...selectedTaskIds];
          if (!ids.length) return;
          if (!confirm(
            '仅在你已经确认所选 CD2 后台任务和实际文件都已删除后执行。\n\n' +
            '解除后，CNMuse 会允许这些影片再次提交。\n\n确认批量解除本地重复保护？'
          )) return;
          try {
            const res = await fetch('/api/tasks/batch-release', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ ids })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '批量解除失败');
            showToast(data.message || '已批量解除本地保护', 'success');
            await fetchTasks(taskFilter.page);
            await fetchTaskActors();
            fetchStats();
          } catch(e) {
            showToast('批量解除失败: ' + e.message, 'error');
          }
        };

        const batchDeleteTasks = async () => {
          if (taskLoading.value || taskError.value) return;
          const ids = [...selectedTaskIds];
          if (!ids.length) return;
          if (selectedProtectedTaskCount.value > 0) {
            showToast('所选任务含仍受保护的提交记录，请先解除本地保护', 'warning');
            return;
          }
          if (!confirm('只删除 CNMuse 本地任务记录，不会删除 CD2 远端任务或文件。\n\n确认批量删除所选本地记录？')) return;
          try {
            const res = await fetch('/api/tasks/batch-delete', {
              method: 'DELETE',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ ids })
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '批量删除失败');
            showToast(data.message || '已批量删除本地任务记录', 'success');
            await fetchTasks(Math.min(taskFilter.page, Math.max(1, Math.ceil((taskTotal.value - ids.length) / taskFilter.limit))));
            await fetchTaskActors();
          } catch(e) {
            showToast('批量删除失败: ' + e.message, 'error');
          }
        };

        const releaseTask = async (task) => {
          if (!task || !confirm(
            '仅在你已经确认 CD2 后台中的离线任务和实际文件都删除后执行。\n\n' +
            '解除后，CNMuse 会允许再次提交「' + task.video_code + '」。\n' +
            '如果 CD2 中任务仍存在，重新提交仍可能被 CD2 拒绝。\n\n确认解除本地重复保护？'
          )) return;
          try {
            const res = await fetch('/api/tasks/' + task.id + '/release', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '解除失败');
            showToast(data.message || '已解除本地重复保护，可重新提交', 'success');
            fetchTasks();
            fetchStats();
            if (currentTab.value === 'videos') fetchVideos(videoFilter.page);
          } catch(e) {
            showToast('解除失败: ' + e.message, 'error');
          }
        };

        const retryTask = async (taskId) => {
          try {
            const res = await fetch('/api/tasks/' + taskId + '/retry', { method: 'POST' });
            const data = await res.json();
            if (data.success) {
              const outcome = transferOutcome(data, '已重新转存任务');
              showToast(outcome.message, outcome.type);
            } else {
              const outcome = transferOutcome(data, '重试失败');
              showToast(outcome.message, outcome.type);
            }
            fetchTasks();
          } catch(e) {
            showToast('重试异常: ' + e, 'error');
          }
        };

        const xchinaHealth = ref(null);
        const xchinaHealthError = ref('');
        const fetchXchinaHealth = async () => {
          try {
            const res = await fetch('/api/xchina/status');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            xchinaHealth.value = await res.json(); xchinaHealthError.value = '';
          } catch (_) { xchinaHealthError.value = '来源状态读取失败，可点击刷新重试'; }
        };
        const xchinaSourceLabel = (state) => ({ healthy: '可用', degraded: '部分异常', open: '网络故障 · 冷却中', incompatible: '结构变化 · 已暂停', unavailable: '来源暂不可用', half_open: '正在探测恢复', unknown: '尚未验证' })[state] || '尚未验证';
        const xchinaSourceTime = (seconds) => seconds ? new Date(seconds * 1000).toLocaleString('zh-CN', { hour12: false }) : '暂无';
        const fetchSettings = async () => {
          if (settingsLoading.value) return false;
          settingsLoading.value = true;
          try {
            const res = await fetch('/api/settings');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            settings.value = await res.json();
            settingsLoaded.value = true;
            fetchXchinaHealth();
            fetchMcpInfo();
            return true;
          } catch(e) {
            console.error(e);
            return false;
          } finally { settingsLoading.value = false; }
        };

        const fetchVersion = async () => {
          try {
            const res = await fetch('/api/version');
            if (!res.ok) return;
            Object.assign(versionInfo, await res.json());
          } catch(e) {
            console.error('读取版本信息失败', e);
          }
        };

        const fetchAccount = async () => {
          try {
            const res = await fetch('/api/account');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            accountInfo.value = data;
            accountForm.new_username = data.username || '';
            return true;
          } catch(e) {
            console.error(e);
            return false;
          }
        };

        const updateAccountCredentials = async () => {
          if (accountForm.new_password !== accountForm.confirm_password) {
            showToast('两次输入的新密码不一致', 'error');
            return;
          }
          if ((accountForm.new_password || '').length < 16) {
            showToast('新密码至少需要 16 个字符', 'error');
            return;
          }
          accountSaving.value = true;
          try {
            const res = await fetch('/api/account/credentials', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(accountForm)
            });
            const data = await res.json();
            if (!res.ok || !data.success) {
              showToast(data.detail || data.error || '登录信息更新失败', 'error');
              return;
            }
            accountForm.current_password = '';
            accountForm.new_password = '';
            accountForm.confirm_password = '';
            showToast(data.message || '登录信息已更新', 'success');
            setTimeout(() => window.location.replace('/login?changed=1'), 500);
          } catch(e) {
            showToast('登录信息更新失败: ' + e, 'error');
          } finally {
            accountSaving.value = false;
          }
        };

        const saveSettings = async (silent = false) => {
          if (!settingsLoaded.value || settingsLoading.value) return false;
          try {
            const res = await fetch('/api/settings', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ settings: settings.value })
            });
            const data = await res.json();
            if (data.success) {
              settings.value = data.settings;
              if (!silent) showToast('系统配置已成功保存', 'success');
              fetchStats();
              return true;
            }
            showToast('保存失败: ' + (data.detail || data.error || '服务拒绝保存'), 'error');
          } catch(e) {
            showToast('保存失败: ' + e, 'error');
          }
          return false;
        };

        const testNetwork = async (direct = false) => {
          if (networkTest.testing || !settingsLoaded.value) return;
          networkTest.testing = true;
          networkTest.result = null;
          const controller = new AbortController();
          const timeout = setTimeout(() => controller.abort(), 65000);
          try {
            const res = await fetch('/api/settings/test-network', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              signal: controller.signal,
              body: JSON.stringify({ base_url: settings.value.base_url,
                proxy: settings.value.proxy, direct })
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '连接测试失败');
            networkTest.result = data;
          } catch (e) {
            networkTest.result = { success: false, error: e.name === 'AbortError'
              ? '测试超时；检查服务器出口或代理可达性后重试'
              : (e.message || '无法连接 CNMuse，请重试') };
          } finally {
            clearTimeout(timeout);
            networkTest.testing = false;
          }
        };

        const clearNetworkProxy = () => {
          settings.value.proxy = null;
          networkTest.result = null;
        };

        const normalizeSourceUrls = async () => {
          try {
            const res = await fetch('/api/source-urls/normalize', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.detail || data.error || '规范化失败');
            showToast(data.message || '历史来源链接已规范化', 'success');
            fetchActors(actorFilter.page);
            fetchVideos(videoFilter.page);
          } catch (e) {
            showToast('规范化失败: ' + e.message, 'error');
          }
        };

        const fetchMcpInfo = async () => {
          if (mcpLoading.value) return;
          mcpLoading.value = true;
          try {
            const res = await fetch('/api/mcp/info');
            if (!res.ok) return;
            mcpInfo.value = await res.json();
          } catch (e) {
            console.error('读取 MCP 配置失败', e);
          } finally {
            mcpLoading.value = false;
          }
        };

        const testMcp = async () => {
          mcpTestStatus.testing = true;
          mcpTestStatus.message = '';
          mcpTestStatus.success = null;
          try {
            const res = await fetch('/api/mcp/test', { method: 'POST' });
            const data = await res.json();
            mcpTestStatus.success = !!data.success;
            mcpTestStatus.message = data.message || (data.success ? '检测通过' : '检测未通过');
            showToast(mcpTestStatus.message, data.success ? 'success' : 'error');
            await fetchMcpInfo();
          } catch (e) {
            mcpTestStatus.success = false;
            mcpTestStatus.message = '测试异常: ' + e;
            showToast(mcpTestStatus.message, 'error');
          } finally {
            mcpTestStatus.testing = false;
          }
        };

        const testCD2 = async () => {
          try {
            if (!await saveSettings(true)) return;
            const res = await fetch('/api/services/test-cd2', { method: 'POST' });
            const data = await res.json();
            showToast('CD2 连接测试: ' + data.message, data.connected ? 'success' : 'error');
          } catch(e) {
            showToast('测试异常: ' + e, 'error');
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


        const triggerCacheXchinaScreenshots = async () => {
          actionLoading.value = true;
          try {
            const res = await fetch('/api/xchina/cache-screenshots', { method: 'POST' });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '提交失败');
            showToast(data.message + ' (#' + data.job_id + ')', 'info');
            noteQueuedJob(data, 'cache_xchina_screenshots');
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
          if (newlyTerminal.some(job => job.job_type?.startsWith('xchina_') || job.job_type === 'cache_xchina_screenshots')) fetchXchinaHealth();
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
          if (currentTab.value === 'actors' && actorProfile.id && newlyTerminal.some(job => !job.job_type?.startsWith('xchina_'))) fetchActorProfile(actorProfile.page);
          if (currentTab.value === 'actors' && actorProfile.id && newlyTerminal.some(job =>
              job.job_type === 'xchina_profile' && Number(job.payload?.actor_id) === actorProfile.id)) {
            fetchActorExternal();
          }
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
        const jobTypeLabel = (type) => ({
          xchina_profile: 'xChina 外部资料刷新', xchina_scan_page: 'xChina 查漏分页',
          xchina_screenshot: 'xChina 截图自动缓存',
          refresh_all_actors: '艺人名录更新', sync_actor: '单艺人同步',
          sync_subscriptions: '关注作品同步', organize_video: '单片整理',
          reconcile_subscriptions: '订阅全量对账派发', reconcile_actor: '单艺人全量对账',
          archive_detected_collection: '多视频合集归档',
          resolve_collection_main_video: '人工确认主视频',
          resolve_collection_parts: '人工确认 CD1/CD2',
          refresh_source_resources: '重新读取源站磁链', push_source_resources: '多磁链分别转存',
          push_source_supplements: '补充源链独立转存', check_source_page: '复查旧源页', recheck_source_resources: '旧页面源链滚动复查',
          push_video: '批量转存影片',
          organize_all: '批量整理', mdc_fallback: 'MDC 失败兜底',
          emby_refresh: 'Emby 刷新', emby_sync: 'Emby 入库比对'
        })[type] || type;
        const jobDurationLabel = (seconds) => {
          if (!Number.isFinite(seconds)) return '';
          if (seconds < 60) return Math.floor(seconds) + ' 秒';
          const minutes = Math.floor(seconds / 60);
          if (minutes < 60) return minutes + ' 分 ' + Math.floor(seconds % 60) + ' 秒';
          return Math.floor(minutes / 60) + ' 小时 ' + (minutes % 60) + ' 分';
        };
        const jobStatusLabel = (status, job = null) => {
          if (status === 'loading') return '读取状态…';
          if (status === 'failed' && job?.result?.partial) return '部分完成 · 待重试';
          if (status === 'queued' && job?.available_at) return '等待 MDC 串行发布锁';
          return ({
            queued: '排队中', running: '处理中', success: '已完成', failed: '失败待核查'
          })[status] || status;
        };
        const jobResultLabel = (job) => {
          if (job?.result?.collection_archived) return '现有目录已归档为合集';
          if (job?.result?.review_required) return '检测到多个主视频，等待合集确认';
          if (!job?.result?.partial) return '';
          const pages = job.result.failed_page_count || 0;
          const details = job.result.failed_detail_count || 0;
          return `已导入部分作品 · 失败页面 ${pages} · 失败详情 ${details}`;
        };

        const logQuery = ref('');
        const logModuleFilter = ref('all');
        const logLevelFilter = ref('all');

        const filteredLogs = computed(() => {
          return logs.value.filter(log => {
            if (logLevelFilter.value !== 'all' && log.level !== logLevelFilter.value) {
              return false;
            }
            if (logModuleFilter.value !== 'all' && log.module !== logModuleFilter.value) {
              return false;
            }
            if (logQuery.value && logQuery.value.trim()) {
              const q = logQuery.value.toLowerCase().trim();
              const combined = (log.message + ' ' + log.module + ' ' + log.level).toLowerCase();
              if (!combined.includes(q)) return false;
            }
            return true;
          });
        });

        const formatLogMessage = (msg) => {
          if (!msg) return '';
          const escaped = msg
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
          return escaped.replace(/(\[[^\]]+\])|\b([a-zA-Z]{2,6}-[0-9]{2,5}|tx[0-9]{3,5})\b/gi, (match, p1, p2) => {
            if (p1) {
              return '<span class="apple-log-tag">' + p1 + '</span>';
            } else if (p2) {
              return '<span class="apple-log-code">' + p2 + '</span>';
            }
            return match;
          });
        };

        const copyAllLogs = () => {
          if (!logs.value.length) return;
          const textData = logs.value.map(l => '[' + l.created_at + '] [' + l.level + '] [' + l.module + '] ' + l.message).join('\n');
          copyText(textData);
          showToast('全部日志已复制到剪贴板', 'success');
        };

        let logRequestId = 0;
        let logAbortController = null;
        let logScope = null;
        let logPendingScope = null;
        let logCursor = 0;
        let logsLoaded = false;
        const fetchLogs = async ({ reset = false } = {}) => {
          const scope = includeLegacyLogs.value ? 'true' : 'false';
          if (logAbortController && logPendingScope === scope && !reset) return;
          const requestId = ++logRequestId;
          if (logAbortController) logAbortController.abort();
          const controller = new AbortController();
          logAbortController = controller;
          const full = reset || !logsLoaded || logScope !== scope;
          logPendingScope = scope;
          const params = new URLSearchParams({ limit: '300', include_legacy: scope });
          if (!full) params.set('after_id', String(logCursor));
          try {
            const res = await fetch('/api/logs?' + params, { signal: controller.signal });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            if (requestId !== logRequestId || scope !== (includeLegacyLogs.value ? 'true' : 'false')) return;
            if (!Array.isArray(data)) throw new Error('日志响应格式不正确');
            const firstHeader = res.headers?.get('X-Log-First-Id');
            const lastHeader = res.headers?.get('X-Log-Last-Id');
            const serverReset = res.headers?.get('X-Log-Reset') === 'true';
            const merged = new Map((full || serverReset ? [] : logs.value).map(log => [log.id, log]));
            data.forEach(log => merged.set(log.id, log));
            const firstId = firstHeader === null || firstHeader === undefined ? null : Number(firstHeader);
            const next = [...merged.values()].filter(log => firstId === null || (firstId > 0 && log.id >= firstId))
              .sort((a, b) => b.id - a.id).slice(0, 300);
            // Immutable log rows: an empty delta need not invalidate the DOM.
            if (next.length !== logs.value.length || next.some((row, index) => row !== logs.value[index])) logs.value = next;
            logScope = scope;
            logCursor = lastHeader === null || lastHeader === undefined
              ? Math.max(full ? 0 : logCursor, ...data.map(log => Number(log.id) || 0)) : Number(lastHeader);
            logsLoaded = true;
          } catch(e) {
            if (e.name !== 'AbortError' && requestId === logRequestId) console.error(e);
          } finally {
            if (requestId === logRequestId) logAbortController = null;
          }
        };

        const clearLogs = async () => {
          try {
            const res = await fetch('/api/logs', { method: 'DELETE' });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            ++logRequestId;
            if (logAbortController) logAbortController.abort();
            logAbortController = null;
            logCursor = 0;
            logsLoaded = false;
            logs.value = [];
            showToast('日志已清空', 'info');
          } catch(e) {
            showToast('清空异常: ' + e, 'error');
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

        const formatTime = (iso) => {
          if (!iso) return '';
          return iso.replace('T', ' ').slice(0, 16);
        };

        const formatWaitingSince = (iso) => {
          if (!iso) return '等待文件落盘';
          const submitted = new Date(iso);
          const elapsed = Date.now() - submitted.getTime();
          if (!Number.isFinite(elapsed) || elapsed < 0) return '等待文件落盘';
          const minutes = Math.max(1, Math.floor(elapsed / 60000));
          if (minutes < 60) return `已等待 ${minutes} 分钟`;
          const hours = Math.floor(minutes / 60);
          if (hours < 24) return `已等待 ${hours} 小时`;
          return `已等待 ${Math.floor(hours / 24)} 天`;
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
            if (!actorExternal.loading && !actorExternal.busy) fetchActorExternal(actorExternal.page);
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
            fetchXchinaHealth();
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
          || trackedJobs.value.some(job => !['success', 'failed'].includes(job.status))
          || externalProfileBusy.value || externalScanBusy.value;
        const pollActivity = async () => {
          if (pageDisposed || activityPending) return;
          clearTimeout(activityTimer);
          if (pageIsHidden()) return;
          activityPending = true;
          try {
            await Promise.all([fetchJobs(), fetchTrackedJobs(), fetchNotifications()]);
            if (!pageDisposed && !pageIsHidden() && currentTab.value === 'actors' && actorProfile.id && !actorExternal.loading
                && !actorExternal.busy && !actorReferenceEditor.saving
                && (externalProfileBusy.value || externalScanBusy.value)) await fetchActorExternal();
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
        onMounted(() => {
          pageMounted = true;
          applyTheme(theme.value);
          window.addEventListener('keydown', onScreenshotKeydown);
          fetchVersion();
          fetchStats();
          syncActorProfileUrl();
          loadTab(currentTab.value);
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
            if (actorExternalDialog.show) {
              if (!actorExternalDialogRef.value?.contains(e.target)) actorExternalDialogKeydown(e);
              return;
            }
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
          onBeforeUnmount(() => releaseActorDialog());
          onBeforeUnmount(() => {
            pageDisposed = true;
            closeActorIdentity(true);
            releaseActorIdentityDialog();
            clearPrimaryResourcePreview();
            supplementPublicationRequest++;
            supplementPublicationController?.abort();
            clearSupplementPublicationPlayer();
            closeNotifications(false);
            ++notificationRequest;
            notificationAbortController?.abort();
            document.removeEventListener('visibilitychange', onVisibilityChange);
            clearTimeout(activityTimer);
            clearTimeout(logPollTimer);
            clearTimeout(actorTimer); clearTimeout(videoTimer); clearTimeout(taskTimer);
            ++actorRequestId; ++videoRequestId; ++taskRequestId; ++logRequestId;
            actorAbortController?.abort(); videoAbortController?.abort(); taskAbortController?.abort(); logAbortController?.abort();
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
          notifications, notificationLevels, notificationLevelLabel,
          fetchNotifications, openNotifications, closeNotifications, notificationKeydown,
          filterNotifications, markNotificationsRead, deleteNotifications, openNotificationTarget,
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
          actorProfile,
          actorProfileStages,
          actorIdentity, actorIdentityDialogRef, actorIdentityAliases, actorIdentitySources, actorIdentitySourceCount,
          actorIdentitySourceUrl, actorIdentityMergeIds, actorIdentityReady, openActorIdentity, closeActorIdentity,
          readActorIdentity, resetActorIdentitySearch, searchActorIdentity, selectActorIdentityTarget,
          selectActorIdentityPrimary, previewActorIdentity, previewActorIdentityDetach, cancelActorIdentityPreview,
          confirmActorIdentity, actorIdentityKeydown,
          actorExternal, actorPortraitUrl, actorUsesExternalAvatar, externalScanLabel,
          actorBiography, actorBiographyText, actorBiographyLong, actorBiographyExpanded, toggleActorBiography,
          externalProfileBusy, externalScanBusy, fetchActorExternal, queueActorExternal,
          selectExternalAvatar, filterExternalWorks, reviewActorExternal,
          screenshotViewer, screenshotDialogRef, currentScreenshot, openScreenshotViewer, viewVideoScreenshots, closeScreenshotViewer, stepScreenshot,
          actorReferenceEditor,
          actorNameSearch, actorNameSearchSuggestions, resetActorNameSearch, useActorSearchName,
          searchActorReference, chooseActorSearchCandidate, actorSearchAvatarError,
          actorExternalDialog, actorExternalDialogRef, openActorExternalDialog, closeActorExternalDialog,
          actorExternalDialogKeydown, externalAvatarAvailable,
          getActorPortraitUrl, actorCoverUrl, actorImageError,
          saveActorReference,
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
          actorFilter,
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
          xchinaHealth, xchinaHealthError, fetchXchinaHealth, xchinaSourceLabel, xchinaSourceTime,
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
          currentWebhookMeta,
          selectWebhookType,
          mdcSuggestedWatchDir,
          mdcSuggestedKeyword,
          collectionFolderPreview,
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
          triggerCacheXchinaScreenshots,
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
          showToast
        };
      }
    });
    if (typeof window !== 'undefined' && window.CNMuseWorkbench) app.component('intake-workbench', window.CNMuseWorkbench);
    if (typeof window !== 'undefined' && window.CNMuseGroupReview) app.component('group-review', window.CNMuseGroupReview);
    console.log('MOUNTING APP...');
    app.mount('#app');
    console.log('MOUNT SUCCESSFUL!');
