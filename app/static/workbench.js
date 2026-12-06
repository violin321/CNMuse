/* Film-first workbench. Existing mutation handlers/queue keep their protections. */
(function (root) {
  'use strict';
  const eligible = (item, action) => !item.active_job && item.media_type !== 'collection'
    && (action === 'submit'
      ? item.has_magnet && item.resource_count < 2 && ['awaiting_transfer', 'transfer_failed'].includes(item.stage)
      : action === 'inspect' && item.stage === 'awaiting_file');
  const canSelect = item => eligible(item, 'submit') || eligible(item, 'inspect');
  const resolvePrimaryAction = (v, jobs = []) => {
    if (!v) return '';
    const hasActiveJob = (jobs || []).some(j => j && ['queued', 'running'].includes(j.status));
    const hasAttribution = v.stage === 'review'
      || Number(v.shared_review_pending_count || 0) > 0
      || Number(v.leftover_candidate_count || 0) > 0
      || v.supplement_pending_count>0
      || Number(v.supplement_publishable_count || 0) > 0
      || Number(v.publication_review_count || 0) > 0;
    if (hasAttribution) return 'attribution';
    if (eligible(v, 'submit') && !hasActiveJob) return 'submit';
    if (eligible(v, 'inspect') && !hasActiveJob) return 'inspect';
    if (!v.has_magnet) return 'magnet';
    if (Number(v.unconfirmed_transfer_count || 0) > 0 && !Number(v.active_transfer_job_count || 0)) return 'history';
    if (Number(v.source_change_pending_count || 0) > 0 || Number(v.source_review_pending_count || 0) > 0) return 'resources';
    if (v.recommended_action && ['resources', 'archive', 'attribution', 'jobs', 'status', 'preview'].includes(v.recommended_action)) {
      return v.recommended_action;
    }
    if (v.media_type === 'collection' && v.mdc_status !== 'collection_archived' && v.has_magnet && !v.active_job) return 'archive';
    return '';
  };
  const rowQuickAction = item => {
    if (!item || item.group_review_available) return null;
    const action = resolvePrimaryAction(item, item.active_job ? [item.active_job] : []);
    if (!action) return null;
    if (action === 'attribution') return { action: 'attribution', kind: 'act', label: '审核归属' };
    if (action === 'submit') return { action: 'submit', kind: 'queue', label: item.stage === 'transfer_failed' ? '重新转存' : '排队转存' };
    if (action === 'inspect') return { action: 'inspect', kind: 'queue', label: '核查落盘' };
    if (action === 'magnet') return { action: 'magnet', kind: 'act', label: '补链接' };
    if (action === 'history') return { action: 'history', kind: 'history', label: '转存记录' };
    if (action === 'resources') return { action: 'resources', kind: 'act', label: item.source_change_pending_count > 0 ? '核对来源' : '资源与补充' };
    if (action === 'archive') return { action: 'archive', kind: 'act', label: '归档合集' };
    if (action === 'jobs') return { action: 'jobs', kind: 'act', label: '查看任务' };
    if (action === 'status') return { action: 'status', kind: 'act', label: '校正状态' };
    return null;
  };
  const coverUrl = (url, size = 'avatar') => url ? '/api/image-proxy?url=' + encodeURIComponent(String(url)) + '&size=' + size : '';
  const queryKey = f => JSON.stringify([f.scope, f.stage, f.q.trim(), f.actor, f.page, f.sort_by || 'priority', f.reminder || '']);
  // Clamp the popover to the visual viewport, including the mobile keyboard.
  const filterMenuPlacement = (anchor, viewport) => {
    const width = Math.max(0, Math.min(320, viewport.width - 24));
    const upper = (viewport.top || 0) + 12, lower = (viewport.top || 0) + viewport.height - 12;
    const below = lower - anchor.bottom - 8, above = anchor.top - upper - 8;
    const placeBelow = below >= Math.min(260, viewport.height / 2) || below >= above;
    let height = Math.min(360, Math.max(0, viewport.height - 24), Math.max(0, placeBelow ? below : above));
    let top = placeBelow ? anchor.bottom + 8 : anchor.top - 8 - height;
    if (height < 120) { height = Math.max(0, viewport.height - 24); top = upper; }
    return { width: width + 'px', maxHeight: height + 'px', top: Math.max(upper, top) + 'px',
      left: Math.max(12, Math.min(anchor.left, viewport.width - width - 12)) + 'px' };
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = { eligible, queryKey, filterMenuPlacement, resolvePrimaryAction, rowQuickAction };
  if (!root.Vue) return;
  const { ref, reactive, computed, watch, onMounted, onBeforeUnmount, nextTick } = root.Vue;
  root.CNMuseWorkbench = {
    props: { active: Boolean, request: Object, revision: Number, overlayOpen: Boolean, action: Function, notify: Function, trackJob: Function },
    emits: ['history'],
    setup(props, { emit }) {
      const filter = reactive({ scope: 'subscription', stage: 'pending', q: '', actor: '', page: 1, sort_by: 'priority', reminder: '' });
      const data = reactive({ items: [], total: 0, page: 1, limit: 20, counts: {}, summary: {}, stages: [], actors: [], reminders: [], snapshot_at: '' });
      const groups = [
        { id: 'pending', label: '全部未完成', icon: 'ph-stack' },
        { id: 'attention', label: '需要处理', icon: 'ph-warning-circle' },
        { id: 'waiting', label: '等待资源 / 提交', icon: 'ph-hourglass' },
        { id: 'processing', label: '流程进行中', icon: 'ph-arrows-clockwise' },
        { id: 'done', label: '已完成', icon: 'ph-check-circle' },
        { id: 'all', label: '全部影片', icon: 'ph-film-strip' }
      ];
      const sortOptions = [
        { value: 'priority', label: '卡点优先', hint: '先按处理环节，再按发布日期从新到旧' },
        { value: 'publish_time_desc', label: '发布日期：新到旧', hint: '按发布日期从新到旧，未知日期排最后' },
        { value: 'publish_time_asc', label: '发布日期：旧到新', hint: '按发布日期从旧到新，未知日期排最后' },
        { value: 'created_at_desc', label: '最近添加', hint: '按加入片库的时间从新到旧' },
        { value: 'code_asc', label: '番号：A → Z', hint: '按番号字母顺序排列' }
      ];
      const activeSort = computed(() => sortOptions.find(option => option.value === filter.sort_by) || sortOptions[0]);
      const loading = ref(false), error = ref(''), busy = ref(false), outcome = ref(null);
      const selected = ref([]), detail = ref(null), selectedCode = ref(''), detailLoading = ref(false), detailError = ref('');
      const panel = ref(null), mobile = ref(false);
      let requestId = 0, controller, detailId = 0, detailController, debounce, timer, disposed = false, lastFocus;
      const filterMenu = ref(''), filterMenuQuery = ref(''), filterMenuPanel = ref(null), filterMenuStyle = ref({});
      let filterMenuAnchor;
      const filterMenuTitle = computed(() => ({scope:'统计范围', actor:'筛选艺人', stage:'处理环节', sort_by:'排序方式'})[filterMenu.value] || '筛选');
      const hasFilters = computed(() => filter.scope !== 'subscription' || filter.stage !== 'pending' || filter.sort_by !== 'priority' || !!filter.actor || !!filter.q || !!filter.reminder);
      const activeReminder = computed(() => data.reminders.find(item => item.id === filter.reminder));
      const visibleReminders = computed(() => data.reminders.filter(item => item.count > 0 || item.id === filter.reminder));
      const filterOptions = computed(() => {
        if (filterMenu.value === 'scope') return [{value:'subscription',label:'订阅范围'}, {value:'all',label:'全片库（含合集）'}];
        if (filterMenu.value === 'sort_by') return sortOptions;
        if (filterMenu.value === 'stage') return [
          ...groups.map(g => ({value:g.id,label:g.label,count:data.summary[g.id] || 0,group:'概览'})),
          ...data.stages.map(g => ({value:g.id,label:g.label,count:data.counts[g.id] || 0,group:'细分环节'}))
        ];
        const query = filterMenuQuery.value.trim().toLocaleLowerCase();
        const names = [...new Set([...data.actors.map(a => a.name), filter.actor].filter(Boolean))];
        return [{value:'',label:'全部艺人'}, ...names.filter(name => !query || name.toLocaleLowerCase().includes(query)).map(name => ({value:name,label:name}))];
      });
      const closeFilterMenu = (restoreFocus = true) => {
        if (!filterMenu.value) return;
        filterMenu.value = ''; filterMenuQuery.value = '';
        if (restoreFocus && filterMenuAnchor?.isConnected) filterMenuAnchor.focus();
      };
      const positionFilterMenu = () => {
        if (!filterMenu.value || !filterMenuAnchor?.isConnected) return;
        const viewport = window.visualViewport;
        filterMenuStyle.value = filterMenuPlacement(filterMenuAnchor.getBoundingClientRect(), {
          width: document.documentElement.clientWidth, height: viewport?.height || window.innerHeight, top: viewport?.offsetTop || 0
        });
      };
      const toggleFilterMenu = async (kind, event) => {
        if (filterMenu.value === kind) { closeFilterMenu(); return; }
        filterMenuAnchor = event.currentTarget; filterMenuQuery.value = ''; filterMenu.value = kind;
        positionFilterMenu(); await nextTick(); filterMenuPanel.value?.focus();
      };
      const pickFilter = value => {
        const kind = filterMenu.value;
        if (!['scope','actor','stage','sort_by'].includes(kind)) return;
        if (kind === 'stage') choose(value); else filter[kind] = value;
        closeFilterMenu();
      };
      const resetFilters = () => {
        closeFilterMenu(false); filter.q = ''; filter.actor = ''; filter.scope = 'subscription'; filter.stage = 'pending'; filter.sort_by = 'priority'; filter.reminder = '';
      };
      const outsideFilterMenu = event => {
        if (filterMenu.value && !filterMenuPanel.value?.contains(event.target) && !filterMenuAnchor?.contains(event.target)) closeFilterMenu(false);
      };

      const activeGroup = computed(() => data.stages.find(s => s.id === filter.stage)?.group || filter.stage);
      const subnavOpen = ref(false);
      const isConcreteStage = computed(() => data.stages.some(s => s.id === filter.stage));
      const visibleSubStages = computed(() => data.stages.filter(s => data.counts[s.id] && (['all', 'pending'].includes(activeGroup.value) || activeGroup.value === s.group)));
      const showSubStages = computed(() => isConcreteStage.value || !['all', 'pending'].includes(activeGroup.value) || subnavOpen.value);
      const activeLabel = computed(() => activeReminder.value?.label || data.stages.find(s => s.id === filter.stage)?.label || groups.find(g => g.id === filter.stage)?.label || (filter.stage==='expanded' ? '未完成与已折叠候选' : '影片'));
      const selectedItems = computed(() => data.items.filter(v => selected.value.includes(v.code)));
      const submitCount = computed(() => selectedItems.value.filter(v => eligible(v, 'submit')).length);
      const inspectCount = computed(() => selectedItems.value.filter(v => eligible(v, 'inspect')).length);
      const selectableCodes = computed(() => data.items.filter(canSelect).map(item => item.code));
      const allSelected = computed(() => selectableCodes.value.length > 0 && selectableCodes.value.every(code => selected.value.includes(code)));
      const pages = computed(() => Math.max(1, Math.ceil(data.total / data.limit)));
      const v = computed(() => detail.value?.video);
      const sourceCount = computed(() => Number(v.value?.source_resource_count || v.value?.resource_count || 0));
      const hasSupplementPublication = computed(() => Number(v.value?.supplement_publishable_count || 0)
        + Number(v.value?.publication_review_count || 0) + Number(v.value?.publication_pending_count || 0)
        + Number(v.value?.publication_awaiting_emby_count || 0) > 0);
      const hasAttributionWork = computed(() => !!v.value && (
        v.value.stage === 'review'
        || Number(v.value.shared_review_pending_count || 0) > 0
        || Number(v.value.leftover_candidate_count || 0) > 0
        || Number(v.value.supplement_pending_count || 0) > 0
        || Number(v.value.supplement_publishable_count || 0) > 0
        || Number(v.value.publication_review_count || 0) > 0
      ));
      const hasActiveJob = computed(() => (detail.value?.jobs || []).some(j => j && ['queued', 'running'].includes(j.status)));
      const primaryAction = computed(() => resolvePrimaryAction(v.value, detail.value?.jobs || []));
      const hasLegacyAttributionEntries = computed(() => !!v.value && (
        v.value.stage === 'review'
        || Number(v.value.shared_review_pending_count || 0) > 0
        || (Number(v.value.leftover_candidate_count || 0) > 0 && v.value.stage !== 'review')
        || (hasSupplementPublication.value && hasAttributionWork.value)
      ));
      const attributionQueueCodes = computed(() =>
        data.items.filter(item => resolvePrimaryAction(item, item.active_job ? [item.active_job] : []) === 'attribution').map(item => item.code)
      );
      const failedCovers = reactive({});
      const markCoverFailed = url => { if (url) failedCovers[url] = true; };
      const shortCodeReviewable = computed(() => v.value && !v.value.in_emby && v.value.media_type !== 'collection'
        && (['failed','metadata_conflict'].includes(v.value.mdc_status) || v.value.mdc_parser_code)
        && (!/^[a-z]{2,12}-?\d{2,8}(?:-\d{1,3})?$/i.test(v.value.code || '') || v.value.mdc_parser_code));
      const jobLabels = { queued: '已排队', running: '执行中', success: '已完成', failed: '失败待核查', cancelled: '已取消', pending: '等待中', skipped: '已跳过', released: '已解除保护' };
      const mdcLabels = { none: '尚未开始', pending: '等待文件落盘', ready_for_mdc: '等待刮削结果', verification_pending: '等待身份核验', metadata_conflict: '身份冲突', collection_review: '多视频待确认', success: '已完成记录', fallback_cleaned: '已清理，刮削未确认', failed: '失败', collection_archived: '合集归档记录', duplicate_covered: '重复条目（已收录）' };
      const moment = value => value ? String(value).replace('T', ' ').slice(0, 16) : '尚无记录';
      const stateLabel = state => jobLabels[state] || state || '未知';
      const count = id => data.summary[id] || 0;
      const invalidate = () => { ++requestId; controller?.abort(); clearTimeout(debounce); };
      const load = async ({ quiet = false } = {}) => {
        if (!props.active || disposed) return;
        invalidate();
        const id = requestId, key = queryKey(filter);
        controller = new AbortController();
        if (!quiet) loading.value = true;
        error.value = '';
        const params = new URLSearchParams({ ...filter, q: filter.q.trim(), limit: '20' });
        try {
          const res = await fetch('/api/workbench?' + params, { signal: controller.signal });
          const body = await res.json();
          if (!res.ok) throw new Error(body.detail || '工作台读取失败');
          if (disposed || id !== requestId || key !== queryKey(filter)) return;
          Object.assign(data, body);
          // Keep the current-page selection through polling; never retain hidden selections.
          selected.value = selected.value.filter(code => selectableCodes.value.includes(code));
          if (body.page !== filter.page) filter.page = body.page;
        } catch (e) { if (e.name !== 'AbortError' && id === requestId) error.value = e.message; }
        finally { if (id === requestId) loading.value = false; }
      };
      const fetchDetail = async (code, quiet = false) => {
        const id = ++detailId;
        detailController?.abort(); detailController = new AbortController();
        if (!quiet) detailLoading.value = true;
        detailError.value = '';
        try {
          const res = await fetch('/api/workbench/' + encodeURIComponent(code), { signal: detailController.signal });
          const body = await res.json();
          if (!res.ok) throw new Error(body.detail || '详情读取失败');
          if (disposed || id !== detailId || selectedCode.value !== code) return;
          detail.value = body;
        } catch (e) { if (e.name !== 'AbortError' && id === detailId) detailError.value = e.message; }
        finally { if (id === detailId) detailLoading.value = false; }
      };
      const openDetail = async (item) => {
        closeFilterMenu(false);
        lastFocus = document.activeElement;
        selectedCode.value = item.code; detail.value = null;
        fetchDetail(item.code);
        await nextTick(); panel.value?.focus();
      };
      const closeDetail = () => {
        ++detailId; detailController?.abort(); selectedCode.value = ''; detail.value = null;
        detailLoading.value = false; detailError.value = '';
        if (lastFocus?.isConnected) lastFocus.focus();
      };
      const panelKey = e => {
        if (e.key === 'Escape') { e.stopPropagation(); closeDetail(); }
        if (e.key !== 'Tab' || !mobile.value) return;
        const nodes = [...panel.value.querySelectorAll('button:not(:disabled),a[href],input,select,[tabindex="0"]')].filter(el => el.getClientRects().length);
        const first = nodes[0], last = nodes[nodes.length - 1];
        if (!nodes.length) { e.preventDefault(); return; }
        if (e.shiftKey && (document.activeElement === first || document.activeElement === panel.value)) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && (document.activeElement === last || document.activeElement === panel.value)) { e.preventDefault(); first.focus(); }
      };
      const choose = stage => { filter.reminder = ''; filter.stage = stage; };
      const chooseReminder = id => { filter.stage = 'all'; filter.reminder = id; closeFilterMenu(false); };
      const showAllReminders = () => { filter.q = ''; filter.actor = ''; filter.scope = 'all'; choose('pending'); };
      const toggle = code => { selected.value = selected.value.includes(code) ? selected.value.filter(c => c !== code) : [...selected.value, code]; };
      const toggleAll = () => { selected.value = allSelected.value ? [] : [...selectableCodes.value]; };
      const refresh = () => { load({ quiet: !!data.items.length }); if (selectedCode.value) fetchDetail(selectedCode.value, true); };
      watch(() => [filter.scope, filter.stage, filter.q, filter.actor, filter.sort_by, filter.reminder], () => {
        invalidate(); filter.page = 1; selected.value = []; loading.value = true;
        debounce = setTimeout(() => load(), 250);
      }, { flush: 'sync' });
      // Pagination is explicit so changing a search cannot trigger an early stale fetch.
      const goPage = page => { filter.page = page; selected.value = []; load(); };
      const applyRequest = r => {
        if (!r) return;
        filter.actor = r.actor || ''; filter.scope = r.scope || (r.code ? 'all' : 'subscription');
        filter.reminder = r.reminder || ''; filter.stage = r.stage || (r.code || r.reminder ? 'all' : 'pending'); filter.q = r.code || ''; filter.page = 1;
        if (r.code) openDetail({ code: r.code }); else closeDetail();
        load();
      };
      watch(() => props.request, applyRequest);
      watch(() => props.active, active => {
        if (active) refresh(); else { closeFilterMenu(false); invalidate(); detailController?.abort(); clearTimeout(debounce); }
      }, { immediate: true });
      watch(() => props.revision, () => { if (props.active) refresh(); });
      const act = async (action, item = v.value) => {
        if (!item || busy.value) return;
        closeFilterMenu(false);
        // Shared review dialogs temporarily own focus. Keep the film and filters
        // so closing a dialog resumes the same work instead of losing context.
        if (['library','settings','jobs'].includes(action)) closeDetail();
        busy.value = true;
        try {
          const meta = action === 'attribution' ? { queueCodes: attributionQueueCodes.value } : undefined;
          await props.action?.(action, item, meta);
        }
        finally { busy.value = false; }
        if (!props.overlayOpen && props.active && selectedCode.value) refresh();
      };
      const runRowAction = async (item) => {
        const quick = rowQuickAction(item);
        if (!quick || busy.value) return;
        if (quick.kind === 'queue') return queue(quick.action, [item]);
        if (quick.kind === 'history') { emit('history', item.code); return; }
        return act(quick.action, item);
      };
      watch(() => props.overlayOpen, async (open, previous) => {
        if (!open && previous && props.active && selectedCode.value) {
          refresh(); await nextTick(); panel.value?.focus();
        }
      });
      const queue = async (action, items = selectedItems.value) => {
        if (busy.value) return;
        const targets = items.filter(item => eligible(item, action));
        if (!targets.length) return;
        const skipped = items.length - targets.length;
        if (!confirm(`${action === 'submit' ? '排队转存' : '排队核查落盘'} ${targets.length} 部影片？${skipped ? `\n另有 ${skipped} 部状态不适用，不会处理。` : ''}\n保留串行发布、重复保护和共享资源审核；不会强制重推。`)) return;
        busy.value = true; outcome.value = null;
        try {
          const res = await fetch('/api/workbench/queue', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, codes: targets.map(v => v.code) })
          });
          const body = await res.json();
          if (!res.ok || !body.success) throw new Error(body.detail || body.message || '排队失败');
          outcome.value = body;
          for (const item of body.queued || []) props.trackJob?.({ job_id: item.job_id, duplicate: item.duplicate }, action === 'submit' ? 'push_video' : 'organize_video', { code: item.code });
          props.notify?.(body.message, body.queued_count ? 'info' : 'warning');
          selected.value = [];
          refresh();
        } catch (e) { props.notify?.(e.message, 'error'); outcome.value = { error: e.message }; }
        finally { busy.value = false; }
      };
      let previousOverflow;
      watch(() => mobile.value && !!selectedCode.value && props.active && !props.overlayOpen, locked => {
        if (locked && previousOverflow === undefined) { previousOverflow = document.body.style.overflow; document.body.style.overflow = 'hidden'; }
        else if (!locked && previousOverflow !== undefined) { document.body.style.overflow = previousOverflow; previousOverflow = undefined; }
      });
      let mediaQuery;
      const updateMobile = () => { mobile.value = mediaQuery.matches; };
      onMounted(() => {
        mediaQuery = matchMedia('(max-width: 1100px)'); updateMobile(); mediaQuery.addEventListener('change', updateMobile);
        document.addEventListener('pointerdown', outsideFilterMenu);
        document.addEventListener('focusin', outsideFilterMenu);
        window.addEventListener('resize', positionFilterMenu);
        window.addEventListener('scroll', positionFilterMenu, true);
        window.visualViewport?.addEventListener('resize', positionFilterMenu);
        if (props.request) applyRequest(props.request);
        timer = setInterval(() => { if (props.active && !document.hidden && !loading.value && !busy.value && !error.value) refresh(); }, 15000);
      });
      onBeforeUnmount(() => {
        closeFilterMenu(false);
        document.removeEventListener('pointerdown', outsideFilterMenu);
        document.removeEventListener('focusin', outsideFilterMenu);
        window.removeEventListener?.('resize', positionFilterMenu);
        window.removeEventListener?.('scroll', positionFilterMenu, true);
        window.visualViewport?.removeEventListener('resize', positionFilterMenu);
        disposed = true; if (previousOverflow !== undefined) document.body.style.overflow = previousOverflow; invalidate(); ++detailId; detailController?.abort(); clearInterval(timer); mediaQuery?.removeEventListener('change', updateMobile); });
      return { filter, data, groups, activeGroup, subnavOpen, isConcreteStage, visibleSubStages, showSubStages, activeLabel, selected, selectedItems, submitCount, inspectCount, canSelect, selectableCodes, allSelected, pages,
        loading, error, busy, outcome, detail, selectedCode, detailLoading, detailError, v, sourceCount, hasSupplementPublication, hasAttributionWork, hasActiveJob, primaryAction, hasLegacyAttributionEntries, attributionQueueCodes, failedCovers, markCoverFailed, coverUrl, rowQuickAction, runRowAction, shortCodeReviewable, panel, mobile,
        filterMenu, filterMenuQuery, filterMenuPanel, filterMenuStyle, filterMenuTitle, filterOptions, hasFilters, activeSort, activeReminder, visibleReminders,
        toggleFilterMenu, closeFilterMenu, pickFilter, resetFilters,
        moment, stateLabel, mdcLabels, count, eligible, choose, chooseReminder, showAllReminders, toggle, toggleAll, goPage, refresh, openDetail, closeDetail, panelKey, act, queue, emit };
    },
    template: `
<section class="intake" aria-label="入库工作台">
  <section class="apple-grouped-card cn-panel intake-overview" aria-label="入库概况">
  <header class="intake-heading">
    <div><h2>入库概况</h2><p>集中处理转存、资源审核、正式发布与入库异常。</p></div>
    <div class="intake-heading-actions"><button type="button" class="cn-control intake-button" @click="action?.('help', { topic: 'quickstart' })"><i class="ph ph-book-open-text" aria-hidden="true"></i> 使用指南</button><button class="cn-control intake-button" @click="emit('history')"><i class="ph ph-clock-counter-clockwise" aria-hidden="true"></i> 转存记录</button><button class="cn-control intake-button intake-icon-button" @click="refresh" :disabled="loading" aria-label="刷新工作台"><i class="ph ph-arrow-clockwise" :class="{'animate-spin':loading}" aria-hidden="true"></i></button></div>
  </header>
  <details class="intake-maintenance"><summary>维护操作<i class="ph ph-caret-down" aria-hidden="true"></i></summary><div><button class="cn-control intake-button" @click="action?.('organize-all',{})">全量核查落盘与整理</button><button v-if="filter.actor" class="cn-control intake-button" @click="action?.('clean-actor',{actor:filter.actor})">清理此艺人未转存记录</button></div><p>操作前会再次确认；清理仅作用于本地记录，已有转存保护仍生效。</p></details>
  <div class="intake-summary" aria-label="当前搜索范围统计">
    <button @click="choose('pending')" :class="{active:!filter.reminder && filter.stage==='pending'}" :aria-pressed="!filter.reminder && filter.stage==='pending'"><span>未完成</span><strong>{{ count('pending') }}</strong></button>
    <button @click="choose('attention')" :class="{active:!filter.reminder && filter.stage==='attention'}" :aria-pressed="!filter.reminder && filter.stage==='attention'"><span><b class="intake-dot attention"></b>需要处理</span><strong>{{ count('attention') }}</strong></button>
    <button @click="choose('processing')" :class="{active:!filter.reminder && filter.stage==='processing'}" :aria-pressed="!filter.reminder && filter.stage==='processing'"><span><b class="intake-dot processing"></b>流程进行中</span><strong>{{ count('processing') }}</strong></button>
    <button @click="choose('done')" :class="{active:!filter.reminder && filter.stage==='done'}" :aria-pressed="!filter.reminder && filter.stage==='done'"><span><b class="intake-dot done"></b>已完成</span><strong>{{ count('done') }}</strong></button>
  </div>
  </section>
  <section v-if="data.snapshot_at" class="apple-grouped-card cn-panel intake-reminders" aria-label="待办提醒" :aria-busy="loading">
    <header>
      <h3><i class="ph ph-bell-ringing" aria-hidden="true"></i>待办提醒</h3>
      <div class="intake-reminders-meta">
        <span>{{filter.scope==='subscription' ? '订阅范围' : '全片库'}}<template v-if="filter.actor || filter.q"> · 已筛选</template></span>
        <button v-if="filter.scope!=='all' || filter.q || filter.actor" type="button" class="intake-reminder-all" @click="showAllReminders">查看全片库待办<i class="ph ph-arrow-up-right" aria-hidden="true"></i></button>
      </div>
    </header>
    <div v-if="visibleReminders.length" class="intake-reminder-items">
      <button v-for="item in visibleReminders" :key="item.id" type="button" class="intake-reminder" :class="{active:filter.reminder===item.id,issue:item.id==='issues'}" :aria-pressed="filter.reminder===item.id" :aria-label="item.label+'，'+item.count+'部，查看影片'" :title="item.hint" @click="chooseReminder(item.id)">
        <i :class="'ph '+item.icon" aria-hidden="true"></i><strong>{{item.label}}</strong><b>{{item.count}} 部</b>
      </button>
    </div>
    <p v-else class="intake-reminder-empty">当前范围没有审核、发布或异常待办。</p>
  </section>
  <div class="apple-grouped-card cn-panel intake-filters">
    <div class="intake-toolbar">
      <div class="video-library-search intake-search">
        <i class="video-library-search-icon" :class="loading ? 'ph ph-circle-notch animate-spin' : 'ph ph-magnifying-glass'" aria-hidden="true"></i>
        <input class="apple-field mobile-text-input" v-model="filter.q" type="search" placeholder="搜索片名、番号或艺人..." aria-label="搜索工作台" :aria-busy="loading" autocomplete="off">
        <button type="button" v-if="filter.q" @click="filter.q=''" aria-label="清除工作台搜索" class="video-library-search-clear"><svg class="cnmuse-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="9"></circle><path d="m9 9 6 6m0-6-6 6"></path></svg></button>
      </div>
      <div class="intake-filter-actions" aria-label="工作台筛选条件">
        <button type="button" class="apple-interactive-btn intake-filter-pill" :class="{'apple-theme-selected':filter.scope!=='subscription'}" @click="toggleFilterMenu('scope',$event)" aria-label="工作台统计范围" aria-haspopup="dialog" :aria-expanded="filterMenu==='scope'" :aria-controls="filterMenu==='scope' ? 'intake-filter-popover' : null"><i class="ph ph-bell-ringing" aria-hidden="true"></i><span>{{filter.scope==='subscription' ? '订阅范围' : '全片库'}}</span><i class="ph ph-caret-down" aria-hidden="true"></i></button>
        <button type="button" class="apple-interactive-btn intake-filter-pill" :class="{'apple-theme-selected':!!filter.actor}" @click="toggleFilterMenu('actor',$event)" aria-label="工作台艺人筛选" aria-haspopup="dialog" :aria-expanded="filterMenu==='actor'" :aria-controls="filterMenu==='actor' ? 'intake-filter-popover' : null"><i class="ph ph-user" aria-hidden="true"></i><span>{{filter.actor || '全部艺人'}}</span><i class="ph ph-caret-down" aria-hidden="true"></i></button>
        <button type="button" class="apple-interactive-btn intake-filter-pill intake-stage-filter" :class="{'apple-theme-selected':filter.stage!=='pending'}" @click="toggleFilterMenu('stage',$event)" aria-label="工作台处理环节" aria-haspopup="dialog" :aria-expanded="filterMenu==='stage'" :aria-controls="filterMenu==='stage' ? 'intake-filter-popover' : null"><i class="ph ph-funnel" aria-hidden="true"></i><span>{{activeLabel}}</span><i class="ph ph-caret-down" aria-hidden="true"></i></button>
        <button type="button" class="apple-interactive-btn intake-filter-pill" :class="{'apple-theme-selected':filter.sort_by!=='priority'}" @click="toggleFilterMenu('sort_by',$event)" aria-label="工作台排序方式" aria-haspopup="dialog" :aria-expanded="filterMenu==='sort_by'" :aria-controls="filterMenu==='sort_by' ? 'intake-filter-popover' : null"><i class="ph ph-sort-ascending" aria-hidden="true"></i><span>{{activeSort.label}}</span><i class="ph ph-caret-down" aria-hidden="true"></i></button>
        <button type="button" v-if="hasFilters" class="intake-filter-pill intake-filter-reset" @click="resetFilters" aria-label="重置工作台筛选"><i class="ph ph-arrow-counter-clockwise" aria-hidden="true"></i><span>重置</span></button>
      </div>
    </div>
    <details class="intake-scope-note"><summary><i class="ph ph-info" aria-hidden="true"></i>统计范围说明<i class="ph ph-caret-down" aria-hidden="true"></i></summary><p>{{ filter.scope === 'subscription' ? '按当前关注艺人的订阅起始日期统计；未知发布日期不隐藏，合集单列在全片库。' : '全片库视图包含未关注艺人及合集，不代表订阅范围。' }} 源站尚未发现的作品不计入。</p></details>
  </div>
  <teleport to="body">
    <section v-if="filterMenu && active" id="intake-filter-popover" ref="filterMenuPanel" class="apple-popover intake-filter-popover" :style="filterMenuStyle" role="dialog" :aria-label="filterMenuTitle" tabindex="-1" @keydown.esc.stop.prevent="closeFilterMenu()">
      <header><h3>{{filterMenuTitle}}</h3><button type="button" @click="closeFilterMenu()" aria-label="关闭工作台筛选"><i class="ph ph-x" aria-hidden="true"></i></button></header>
      <div v-if="filterMenu==='actor'" class="intake-filter-search"><input class="apple-field" v-model="filterMenuQuery" type="search" aria-label="搜索工作台筛选艺人" placeholder="快速搜艺人..." autocomplete="off"></div>
      <div class="intake-filter-options">
        <template v-for="(option,index) in filterOptions" :key="option.value">
          <h4 v-if="option.group && option.group!==filterOptions[index-1]?.group">{{option.group}}</h4>
          <button type="button" :class="{'apple-theme-selected':filter[filterMenu]===option.value}" :aria-pressed="filter[filterMenu]===option.value" @click="pickFilter(option.value)"><span>{{option.label}}</span><small v-if="option.count!==undefined">{{option.count}}</small><i v-if="filter[filterMenu]===option.value" class="ph-bold ph-check" aria-hidden="true"></i></button>
        </template>
        <p v-if="filterMenu==='actor' && filterMenuQuery.trim() && filterOptions.length===1" class="intake-filter-empty" role="status">没有匹配的艺人</p>
      </div>
    </section>
  </teleport>
  <div class="intake-layout" :class="{'has-detail':selectedCode}">
    <aside class="intake-nav" aria-label="工作台分类">
      <button v-for="g in groups" :key="g.id" @click="choose(g.id)" :class="{active:!filter.reminder && filter.stage===g.id}" :aria-pressed="!filter.reminder && filter.stage===g.id"><i :class="'ph '+g.icon" aria-hidden="true"></i><span>{{g.label}}</span><b>{{count(g.id)}}</b></button>
      <template v-if="visibleSubStages.length">
        <div class="intake-nav-divider"></div>
        <button v-if="['all','pending'].includes(activeGroup) && !isConcreteStage" type="button" class="intake-subnav-toggle" @click="subnavOpen = !subnavOpen" :aria-expanded="showSubStages"><span>细分环节</span><b>{{visibleSubStages.length}} 项</b><i class="ph ph-caret-down" :class="{open: showSubStages}" aria-hidden="true"></i></button>
        <template v-if="showSubStages">
          <button v-for="s in visibleSubStages" :key="s.id" class="intake-subnav" @click="choose(s.id)" :class="{active:filter.stage===s.id}" :aria-pressed="filter.stage===s.id"><span>{{s.label}}</span><b>{{data.counts[s.id]}}</b></button>
        </template>
      </template>
      <p>只读状态快照<br>不逐条请求远端服务</p>
    </aside>
    <section class="apple-grouped-card cn-panel intake-list" :aria-busy="loading" aria-label="工作台影片列表">
      <div class="intake-list-heading"><div><h3>{{activeLabel}}</h3><span>{{data.total}} 部作品</span></div><small v-if="data.snapshot_at">读取于 {{moment(data.snapshot_at).slice(11)}} <span v-if="loading">· 更新中</span></small></div>
      <button v-if="(data.counts.folded || filter.stage==='expanded') && ['pending','expanded'].includes(filter.stage)" class="intake-button cn-control intake-fold" :aria-expanded="filter.stage==='expanded'" @click="choose(filter.stage==='expanded'?'pending':'expanded')">{{filter.stage==='expanded'?'收起':'展开'}}已收录的剩余候选 · {{data.counts.folded}} 部</button>
      <div v-if="selectableCodes.length" class="intake-selection">
        <label><input type="checkbox" :checked="allSelected" :indeterminate="selected.length>0 && !allSelected" @change="toggleAll" :disabled="loading || !!error" aria-label="全选本页可批量处理的影片"><span>{{selected.length ? '已选 '+selected.length+' 部' : '选择可批量处理的 '+selectableCodes.length+' 部'}}</span></label>
        <div v-if="selected.length"><button @click="queue('submit')" :disabled="busy || loading || !!error || !submitCount">排队转存 {{submitCount || ''}}</button><button @click="queue('inspect')" :disabled="busy || loading || !!error || !inspectCount">核查落盘 {{inspectCount || ''}}</button><button @click="selected=[]" aria-label="取消工作台选择">取消</button></div>
        <span v-else class="intake-muted">{{activeSort.hint}}</span>
      </div>
      <div v-if="outcome" class="intake-feedback" role="status"><button @click="outcome=null" aria-label="关闭排队结果">×</button><p>{{outcome.error || outcome.message}}</p><span v-for="j in outcome.queued" :key="j.job_id">{{j.code}} · #{{j.job_id}} {{j.duplicate ? '已在队列' : '已排队'}}　</span><p v-for="s in outcome.skipped" :key="s.code">{{s.code}}：{{s.reason}}</p></div>
      <div v-if="error" class="intake-empty" role="alert"><i class="ph ph-warning-circle"></i><p>{{error}}</p><button class="cn-control intake-button" @click="refresh">重新读取</button></div>
      <div v-else-if="loading && !data.items.length" class="intake-empty" role="status"><i class="ph ph-spinner animate-spin"></i><p>正在汇总本地入库状态…</p></div>
      <div v-else-if="!data.items.length" class="intake-empty"><i class="ph ph-check-circle"></i><h3>此范围没有作品</h3><p>可以切换分类、订阅范围或清除搜索。</p><button class="cn-control intake-button" @click="resetFilters">重置筛选</button></div>
      <div v-else class="intake-rows">
        <article v-for="item in data.items" :key="item.code" class="intake-row" :class="{selected:selectedCode===item.code, stale:loading}">
          <input v-if="canSelect(item)" type="checkbox" :checked="selected.includes(item.code)" @change="toggle(item.code)" :disabled="loading" :aria-label="'选择 '+item.code">
          <button class="intake-row-main" @click="openDetail(item)" :aria-label="'查看 '+item.code+' 入库详情'" :aria-pressed="selectedCode===item.code">
            <span class="intake-film-mark"><img v-if="item.cover_url && !failedCovers[item.cover_url]" :src="coverUrl(item.cover_url, 'avatar')" alt="" loading="lazy" @error="markCoverFailed(item.cover_url)"><i v-else class="ph ph-film-strip" aria-hidden="true"></i></span>
            <span class="intake-film"><span class="intake-film-line"><b>{{item.code}}</b><span>{{item.actor_name || '未关联艺人'}}</span></span><strong>{{item.title}}</strong><span class="intake-film-meta">发布 {{item.publish_time ? item.publish_time.slice(0,10) : '日期未知'}} <span v-if="item.attempt_count">· {{item.attempt_count}} 次提交记录</span></span></span>
            <span class="intake-row-state"><span class="intake-status" :class="item.group"><b></b>{{item.label}}</span><small v-if="item.active_job">#{{item.active_job.id}} {{stateLabel(item.active_job.status)}}</small><small v-else-if="item.supplement_pending_count">{{item.supplement_pending_count}} 条补充资源待审核</small><small v-else-if="item.supplement_publishable_count">{{item.supplement_publishable_count}} 个文件待发布</small><small v-else-if="item.shared_review_pending_count>0">共享资源待确认</small><small v-else-if="item.leftover_candidate_count">{{item.leftover_candidate_count}} 个候选待确认</small><small v-else-if="item.stage==='awaiting_file'">下载进度未核验</small><small v-else-if="item.in_emby && item.group==='attention'">Emby 已有 · 仍需处理</small></span>
            <i class="ph ph-caret-right intake-row-arrow" aria-hidden="true"></i>
          </button>
          <button v-if="item.group_review_available" type="button" class="intake-button cn-control intake-group-entry" @click="act('group-review', item)">集中审核归属</button>
          <button v-else-if="rowQuickAction(item)" type="button" class="intake-button cn-control intake-row-cta" :disabled="busy" @click.stop="runRowAction(item)">{{rowQuickAction(item).label}}</button>
        </article>
      </div>
      <footer class="intake-pagination"><span>第 {{data.page}} / {{pages}} 页 · 每页 {{data.limit}} 部</span><div><button class="cn-control intake-button" :disabled="loading || data.page<=1" @click="goPage(data.page-1)" aria-label="工作台上一页"><i class="ph ph-caret-left"></i></button><button class="cn-control intake-button" :disabled="loading || data.page>=pages" @click="goPage(data.page+1)" aria-label="工作台下一页"><i class="ph ph-caret-right"></i></button></div></footer>
    </section>
    <div v-if="selectedCode && mobile && !overlayOpen" class="intake-backdrop" @click="closeDetail"></div>
    <aside v-if="selectedCode && !overlayOpen" ref="panel" class="apple-grouped-card cn-panel intake-detail" tabindex="-1" :role="mobile ? 'dialog' : 'region'" :aria-modal="mobile || undefined" aria-label="影片入库详情" @keydown="panelKey">
      <header><div><h3>{{selectedCode}}</h3></div><button class="cn-control intake-button intake-icon-button" @click="closeDetail" aria-label="关闭入库详情"><i class="ph ph-x"></i></button></header>
      <div v-if="detailLoading" class="intake-empty" role="status">正在读取详情…</div>
      <div v-else-if="detailError" class="intake-empty" role="alert"><p>{{detailError}}</p><button class="cn-control intake-button" @click="refresh">重试</button></div>
      <template v-else-if="v">
        <div v-if="v.cover_url && !failedCovers[v.cover_url]" class="intake-detail-cover">
          <img :src="coverUrl(v.cover_url, 'card')" alt="" loading="lazy" @error="markCoverFailed(v.cover_url)">
        </div>
        <h4 class="intake-detail-title">{{v.title}}</h4>
        <div class="intake-diagnosis" :class="v.group">
          <div class="intake-diagnosis-head">
            <span class="intake-status" :class="v.group">{{v.label}}</span>
            <button v-if="['metadata_conflict','ngi_uncertain','transfer_uncertain','mdc_failed','manual_review'].includes(v.stage)" type="button" class="intake-help-inline" @click="action?.('help', { topic: 'conflicts' })"><i class="ph ph-question" aria-hidden="true"></i>如何处理？</button>
          </div>
          <p>{{v.reason}}</p><strong>下一步</strong><p>{{v.next_step}}</p>
        </div>
        <issue-inspector :video="v" :ngi-publication="detail.ngi_publication" :staging-probe="detail.staging_probe" :jobs="detail.jobs" :suppress-action="Boolean(primaryAction)" @action="act"></issue-inspector>
        <section v-if="detail.covered_by_candidates?.length && !v.in_emby && v.mdc_status!=='duplicate_covered'" class="intake-duplicate-card" aria-label="同磁链已收录提示">
          <div class="intake-duplicate-head"><i class="ph ph-copy-simple" aria-hidden="true"></i><strong>同磁链作品已收录</strong></div>
          <p>若本片与下方已入库作品为同一部片（一片双号），可直接标记为重复条目，清掉待办且后续同步不再重复推送，不删网盘文件。</p>
          <div class="intake-duplicate-actions">
            <button v-for="c in detail.covered_by_candidates" :key="c.code" type="button" class="cn-control intake-button" :disabled="busy" @click="act('mark-duplicate', { ...v, covered_by_code: c.code, covered_by_title: c.title })">
              标记为重复（已由 {{c.code}} 收录）
            </button>
          </div>
        </section>
        <div class="intake-detail-actions">
          <div class="intake-detail-primary">
            <button v-if="hasAttributionWork || primaryAction==='attribution'" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='attribution'}" @click="act('attribution')">统一审核文件归属</button>
            <button v-if="eligible(v,'submit') && !hasActiveJob" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='submit'}" :disabled="busy" @click="queue('submit',[v])">{{v.stage==='transfer_failed' ? '确认后重新排队' : '排队转存'}}</button>
            <button v-if="eligible(v,'inspect') && !hasActiveJob" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='inspect'}" :disabled="busy" @click="queue('inspect',[v])">核查已落盘文件</button>
            <button v-if="!v.has_magnet" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='magnet'}" @click="act('magnet')">补充资源链接</button>
            <button v-if="v.unconfirmed_transfer_count>0 && !v.active_transfer_job_count" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='history'}" @click="emit('history')">查看转存记录</button>
            <button v-if="(v.media_type==='collection' && v.mdc_status!=='collection_archived' && v.has_magnet && !v.active_job) || primaryAction==='archive'" class="cn-control intake-button" :class="{'intake-primary': primaryAction==='archive'}" @click="act('archive')">归档合集</button>
            <button v-if="hasSupplementPublication && !hasAttributionWork" class="cn-control intake-button" @click="act('publication')">{{v.publication_review_count ? '核查补充发布记录' : v.publication_pending_count || v.publication_awaiting_emby_count ? '查看补充发布进度' : '正式发布已审核内容'}}</button>
            <button v-if="primaryAction==='jobs'" class="cn-control intake-button intake-primary" @click="act('jobs')">查看后台任务与日志</button>
            <button v-if="primaryAction==='status'" class="cn-control intake-button intake-primary" @click="act('status')">核对后人工校正状态</button>
          </div>
          <div class="intake-detail-secondary">
            <button class="cn-control intake-button" :class="{'intake-primary': primaryAction==='resources'}" @click="act('resources')">{{v.source_change_pending_count>0 ? '核对来源变化' : v.source_review_pending_count>0 ? '核对多链接来源' : '资源与补充'}}<span v-if="sourceCount>1">（{{sourceCount}} 条）</span></button>
            <button class="cn-control intake-button" :class="{'intake-primary': primaryAction==='preview'}" @click="act('preview')">原资源信息与预览</button>
            <button v-if="['awaiting_emby','awaiting_supplement_emby'].includes(v.stage)" class="cn-control intake-button" @click="act('settings')">媒体库对账设置</button>
            <button class="cn-control intake-button" @click="act('library')">在片库浏览</button>
          </div>
        </div>
        <details v-if="hasLegacyAttributionEntries" class="intake-maintenance intake-legacy-entries"><summary>旧版分项审核入口（兜底）<i class="ph ph-caret-down" aria-hidden="true"></i></summary><div>
          <button v-if="v.stage==='review'" class="cn-control intake-button" @click="act('review')">预览并审核候选</button>
          <button v-if="v.shared_review_pending_count>0 || (v.leftover_candidate_count>0 && v.stage!=='review')" class="cn-control intake-button" @click="act('shared')">{{v.shared_review_pending_count>0 ? '审核共享资源' : '审核剩余候选（'+v.leftover_candidate_count+'）'}}</button>
          <button v-if="hasSupplementPublication && hasAttributionWork" class="cn-control intake-button" @click="act('publication')">{{v.publication_review_count ? '核查补充发布记录' : v.publication_pending_count || v.publication_awaiting_emby_count ? '查看补充发布进度' : '正式发布已审核内容'}}</button>
        </div><p>日常推荐直接使用上方「统一审核文件归属」；如遇特殊情况可由此打开旧版独立弹窗。</p></details>
        <p v-if="v.in_emby && v.group!=='done'" class="intake-muted intake-membership">Emby 已有本片；上方待办仍需继续处理。</p>
        <details class="intake-maintenance intake-film-maintenance"><summary>校正与维护<i class="ph ph-caret-down" aria-hidden="true"></i></summary><div>
          <button v-if="v.mdc_status==='duplicate_covered'" class="cn-control intake-button" @click="act('unmark-duplicate')">取消重复标记</button>
          <button v-if="v.stage==='review' && !v.in_emby" class="cn-control intake-button" @click="act('replace-resource')">更换资源</button>
          <button v-if="v.download_status!=='success' && v.has_magnet" class="cn-control intake-button" @click="act('magnet')">编辑资源链接</button>
          <button v-if="shortCodeReviewable" class="cn-control intake-button" @click="act('short-code')">{{v.mdc_parser_code ? '修改详情页映射' : '短番号按详情页处理'}}</button>
          <button v-if="v.download_status==='success' && v.media_type!=='collection' && v.mdc_status!=='collection_review'" class="cn-control intake-button" @click="act('organize')">核查落盘并整理</button>
          <button class="cn-control intake-button" @click="act('status')">人工校正状态</button>
          <button v-if="v.cover_url" class="cn-control intake-button" @click="act('refresh-cover')">重新获取封面</button>
          <button class="cn-control intake-button" @click="act('delete')">移除本地影片记录</button>
        </div><p>人工校正只修改状态记录；真实文件与入库结果仍需核验。移除记录前会再次确认。</p></details>
        <section class="intake-evidence"><h4>流程证据 <span>本地已记录状态</span></h4><dl>
          <div><dt>订阅范围</dt><dd>{{v.subscription_expected ? '在当前订阅范围内' : '不在当前订阅范围'}}</dd></div>
          <div><dt>CD2 接受</dt><dd>{{v.download_status==='success' ? '已接受 · 不等于下载完成' : stateLabel(v.download_status)}}</dd></div>
          <div><dt>下载进度</dt><dd>未核验，不推算百分比</dd></div>
          <div><dt>MDC-NG</dt><dd>{{mdcLabels[v.mdc_status] || v.mdc_status || '尚无记录'}}</dd></div>
          <div><dt>Emby</dt><dd>{{v.in_emby ? '已收录' : '尚未确认入库'}}<small v-if="v.emby_synced_at">{{moment(v.emby_synced_at)}}</small></dd></div>
        </dl></section>
        <section class="intake-evidence"><h4>关联艺人</h4><div v-for="a in detail.actors" :key="a.id" class="intake-actor-scope"><b>{{a.name}}</b><span>{{!a.is_subscribed ? '未关注' : (!a.subscription_start_date || a.subscription_start_date==='all' ? '订阅全历史' : '订阅自 '+a.subscription_start_date)}}</span></div><p v-if="!detail.actors.length" class="intake-muted">没有关联艺人</p></section>
        <section class="intake-evidence"><h4>后台任务 <span>最近 {{detail.jobs.length}} 条</span></h4><p v-if="!detail.jobs.length" class="intake-muted">暂无关联任务记录</p><article v-for="j in detail.jobs" :key="j.id" class="intake-history-item"><div><b>#{{j.id}} {{stateLabel(j.status)}}</b><small>{{moment(j.started_at || j.created_at)}}</small></div><code>{{j.job_type}}</code><p v-if="j.status==='queued' && j.available_at">最早执行 {{moment(j.available_at)}}</p><p v-if="j.error_message" class="intake-error-text">{{j.error_message}}</p></article></section>
        <section class="intake-evidence"><h4>转存提交记录 <span>{{v.attempt_count}} 次 · 展示最近 {{detail.attempts.length}} 条</span></h4><p v-if="!detail.attempts.length" class="intake-muted">尚未提交过；不是遗漏的转存日志。</p><article v-for="t in detail.attempts" :key="t.id" class="intake-history-item"><div><b>#{{t.id}} {{t.status==='success' ? 'CD2 已接受' : stateLabel(t.status)}}</b><small>{{moment(t.created_at)}}</small></div><p v-if="t.error_message" class="intake-error-text">{{t.error_message}}</p><details v-if="t.dest_folder || t.staging_folder"><summary>查看目录</summary><p>目标：{{t.dest_folder || '未记录'}}</p><p>暂存：{{t.staging_folder || '未记录'}}</p></details></article><button v-if="detail.attempts.length" class="cn-control intake-button" @click="emit('history',v.code)">管理转存记录与保护</button></section>
        <section v-if="detail.candidates.length" class="intake-evidence"><h4>候选文件记录</h4><p v-for="(c,index) in detail.candidates" :key="index">{{c.name}} · {{c.state}} <span v-if="c.assigned_code">→ {{c.assigned_code}}</span></p></section>
      </template>
    </aside>
  </div>
</section>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
