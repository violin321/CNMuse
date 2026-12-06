/* Unified File Attribution Review component (Phase 2).
 *
 * Consumes GET /api/videos/{code}/attribution (read-only snapshot),
 * POST /attribution/refresh (explicit CD2 scan) and POST /attribution/apply
 * (delegated through existing revision/generation/publication guards).
 */
(function (root) {
  'use strict';

  const candidateKey = row => JSON.stringify([row?.source_code || '', Number(row?.resource_id || 0), Number(row?.id || 0)]);

  function suggestedIgnoreKeys(candidates) {
    return (Array.isArray(candidates) ? candidates : [])
      .filter(row => row && row.suggested_ignore)
      .map(candidateKey);
  }

  function buildGroupDecisions(candidates, choices) {
    return (Array.isArray(candidates) ? candidates : []).flatMap(row => {
      const targetCode = choices?.[candidateKey(row)];
      if (!targetCode) return [];
      const option = (row.target_options || []).find(opt => opt.code === targetCode && !opt.reason);
      return option ? [{
        source_code: row.source_code,
        resource_id: Number(row.resource_id || 0),
        candidate_id: Number(row.id),
        target_code: option.code,
        revision: option.revision,
      }] : [];
    });
  }

  function formatSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(0) + ' MB';
    return (n / 1024).toFixed(0) + ' KB';
  }

  function coverProxyUrl(url, size = 'card') {
    if (!url) return '';
    return '/api/image-proxy?url=' + encodeURIComponent(String(url)) + '&size=' + encodeURIComponent(size);
  }

  function parentDirLabel(path, name) {
    const p = String(path || '').trim();
    const n = String(name || '').trim();
    if (!p || p === n) return '';
    const idx = p.lastIndexOf('/');
    if (idx <= 0) return '';
    return p.slice(0, idx);
  }

  function shortBlockTag(reason) {
    const text = String(reason || '').trim();
    if (!text) return '';
    if (text.includes('Emby') || text.includes('入库')) return '已入库';
    if (text.includes('已分配') || text.includes('归属')) return '已分配';
    if (text.includes('冲突')) return '有冲突';
    if (text.includes('排队') || text.includes('处理中') || text.includes('发布')) return '处理中';
    if (text.includes('合集')) return '合集';
    return '不可选';
  }

  function sortCandidatesBySize(list) {
    if (!Array.isArray(list)) return [];
    return list
      .map((item, idx) => ({ item, idx, size: Number(item?.size || 0) }))
      .sort((a, b) => (b.size - a.size) || (a.idx - b.idx))
      .map(entry => entry.item);
  }

  function largestMainKey(list, keyFn) {
    if (!Array.isArray(list) || list.length < 2) return '';
    let best = null;
    let bestSize = 0;
    for (const item of list) {
      const sz = Number(item?.size || 0);
      if (sz > bestSize && !item?.suggested_ignore) {
        best = item;
        bestSize = sz;
      }
    }
    return best ? keyFn(best) : '';
  }

  function nextQueueCode(queue, currentCode) {
    if (!Array.isArray(queue) || queue.length < 2) return '';
    const idx = queue.indexOf(currentCode);
    if (idx < 0) return queue[0] === currentCode ? (queue[1] || '') : (queue[0] || '');
    if (idx + 1 < queue.length) return queue[idx + 1];
    if (idx - 1 >= 0) return queue[idx - 1];
    return '';
  }

  function activeTabs(workspace) {
    if (!workspace || !workspace.sections) return [];
    const s = workspace.sections;
    const tabs = [];
    if (s.collection_review?.active) {
      tabs.push({ id: 'collection_review', label: '多视频定稿', count: s.collection_review.candidates?.length || 0 });
    }
    if (s.shared_and_leftovers?.active) {
      tabs.push({ id: 'shared_and_leftovers', label: '共享与剩余候选', count: s.shared_and_leftovers.candidates?.length || 0 });
    }
    if (s.supplement?.active) {
      const supCount = (workspace.counts?.supplement_review || 0)
        + (workspace.counts?.supplement_publish || 0)
        + (workspace.counts?.publication_review || 0);
      tabs.push({ id: 'supplement', label: '补充资源与发布', count: supCount });
    }
    return tabs;
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      candidateKey,
      suggestedIgnoreKeys,
      buildGroupDecisions,
      formatSize,
      activeTabs,
      coverProxyUrl,
      sortCandidatesBySize,
      largestMainKey,
      nextQueueCode,
    };
  }
  if (!root.Vue) return;

  const { ref, reactive, computed, watch, onMounted, onBeforeUnmount } = root.Vue;

  root.CNMuseAttributionReview = {
    props: {
      show: Boolean,
      code: String,
      initialTab: { type: String, default: '' },
      initialMode: { type: String, default: '' },
      queue: { type: Array, default: () => [] },
      autoNext: { type: Boolean, default: true },
    },
    emits: ['close', 'mutated', 'fallback', 'notify', 'navigate', 'update:autoNext'],
    setup(props, { emit }) {
      const loading = ref(false);
      const refreshing = ref('');
      const saving = ref(false);
      const error = ref('');
      const notice = ref('');
      const workspace = ref(null);
      const activeTab = ref('');
      const previewUrl = ref('');
      const previewKey = ref('');
      const coverFailed = ref(false);
      const coverExpanded = ref(false);

      // 1. Collection review state
      const crRole = ref('main'); // 'main' | 'part' | 'collection'
      const crSelectedPaths = ref([]);

      // 2. Shared & leftover state
      const sharedMode = ref('current'); // 'current' | 'group' | 'ignore'
      const sharedSelectedKeys = ref([]);
      const groupChoices = reactive({});
      const groupResults = ref([]);
      let groupRequest = null;
      const ignoreSelectedKeys = ref([]);

      // 3. Supplement review & publish state
      const supDrafts = reactive({});
      const supPubKind = ref('append'); // 'append' | 'replace' | 'merge_parts'
      const supPubLayout = ref('single'); // 'single' | 'parts'
      const supPubSelected = ref([]);
      const supPubPlan = ref(null);
      const supPubConfirmed = ref(false);

      const endpoint = () => '/api/videos/' + encodeURIComponent(props.code || '') + '/attribution';
      const tabs = computed(() => activeTabs(workspace.value));
      const crSection = computed(() => workspace.value?.sections?.collection_review || null);
      const sharedSection = computed(() => workspace.value?.sections?.shared_and_leftovers || null);
      const supSection = computed(() => workspace.value?.sections?.supplement || null);
      const sortedCrCandidates = computed(() => sortCandidatesBySize(crSection.value?.candidates || []));
      const largestCrPath = computed(() => largestMainKey(sortedCrCandidates.value, c => c.path));
      const sortedSharedCandidates = computed(() => sortCandidatesBySize(sharedSection.value?.candidates || []));
      const largestSharedKey = computed(() => largestMainKey(sortedSharedCandidates.value, candidateKey));
      const relatedWorks = computed(() => Array.isArray(sharedSection.value?.related_works) ? sharedSection.value.related_works : []);
      const relatedWorkActor = code => (relatedWorks.value.find(w => w.code === code)?.actor_name || '');
      const coverSrc = computed(() => coverProxyUrl(workspace.value?.video?.cover_url, 'card'));
      const coverFullSrc = computed(() => coverProxyUrl(workspace.value?.video?.cover_url, 'original'));
      const lightboxUrl = ref('');
      const failedWorkCovers = reactive({});
      const markWorkCoverFailed = url => { if (url) failedWorkCovers[url] = true; };
      const queueList = computed(() => Array.isArray(props.queue) ? props.queue.filter(Boolean) : []);
      const queueIndex = computed(() => queueList.value.indexOf(props.code));
      const prevCode = computed(() => (queueIndex.value > 0 ? queueList.value[queueIndex.value - 1] : ''));
      const nextCode = computed(() => (queueIndex.value >= 0 && queueIndex.value + 1 < queueList.value.length ? queueList.value[queueIndex.value + 1] : ''));
      const afterCompleteNextCode = computed(() => nextQueueCode(queueList.value, props.code));

      const goCode = (targetCode, completedCode = '') => {
        if (!targetCode || saving.value) return;
        emit('navigate', { code: targetCode, completedCode });
      };

      const maybeAutoAdvance = () => {
        if (props.autoNext && afterCompleteNextCode.value) {
          emit('navigate', { code: afterCompleteNextCode.value, completedCode: props.code });
          return true;
        }
        return false;
      };

      const resetSelections = () => {
        previewUrl.value = '';
        previewKey.value = '';
        coverFailed.value = false;
        coverExpanded.value = false;
        lightboxUrl.value = '';
        crSelectedPaths.value = [];
        sharedSelectedKeys.value = [];
        ignoreSelectedKeys.value = [];
        groupResults.value = [];
        groupRequest = null;
        for (const k of Object.keys(groupChoices)) delete groupChoices[k];
        supPubPlan.value = null;
        supPubConfirmed.value = false;
        supPubSelected.value = [];
      };

      const hydrateSupDrafts = ws => {
        for (const k of Object.keys(supDrafts)) delete supDrafts[k];
        for (const m of ws?.sections?.supplement?.members || []) {
          supDrafts[m.id] = {
            role: m.unified_role || '',
            ignore_kind: m.decision === 'unrelated' ? 'unrelated' : 'duplicate',
            selected_paths: [...(m.selected_paths || [])],
            note: m.note || '',
          };
        }
      };

      const applyWorkspace = (ws, { preserveTab = false } = {}) => {
        workspace.value = ws;
        hydrateSupDrafts(ws);
        const available = activeTabs(ws);
        if (!preserveTab || !available.some(t => t.id === activeTab.value)) {
          if (props.initialTab && available.some(t => t.id === props.initialTab)) {
            activeTab.value = props.initialTab;
          } else if (ws?.default_section && available.some(t => t.id === ws.default_section)) {
            activeTab.value = ws.default_section;
          } else {
            activeTab.value = available[0]?.id || 'none';
          }
        }
        if (props.initialMode && ['current', 'group', 'ignore'].includes(props.initialMode) && !preserveTab) {
          sharedMode.value = props.initialMode;
        }
      };

      const load = async ({ preserveTab = false } = {}) => {
        if (!props.code) return;
        loading.value = true;
        error.value = '';
        notice.value = '';
        if (!preserveTab) resetSelections();
        try {
          const res = await fetch(endpoint(), { cache: 'no-store' });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '读取归属审核快照失败');
          applyWorkspace(data, { preserveTab });
        } catch (e) {
          error.value = e.message || '读取失败';
        } finally {
          loading.value = false;
        }
      };

      const refreshSource = async (sourceKind, extra = {}) => {
        if (saving.value || refreshing.value) return;
        refreshing.value = sourceKind + ':' + (extra.source_code || '') + ':' + (extra.resource_id || 0);
        error.value = '';
        notice.value = '';
        try {
          const res = await fetch(endpoint() + '/refresh', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ source_kind: sourceKind, ...extra }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '读取暂存文件失败');
          if (data.workspace) applyWorkspace(data.workspace, { preserveTab: true });
          notice.value = '已刷新暂存目录快照';
        } catch (e) {
          error.value = e.message || '读取暂存文件失败';
        } finally {
          refreshing.value = '';
        }
      };

      const togglePreview = (key, url) => {
        if (previewKey.value === key) {
          previewKey.value = '';
          previewUrl.value = '';
        } else {
          previewKey.value = key;
          previewUrl.value = url;
        }
      };

      // ---- 1. Collection review helpers ----
      const toggleCrPath = path => {
        if (crRole.value === 'main') {
          crSelectedPaths.value = crSelectedPaths.value[0] === path ? [] : [path];
          return;
        }
        const idx = crSelectedPaths.value.indexOf(path);
        if (idx >= 0) crSelectedPaths.value.splice(idx, 1);
        else crSelectedPaths.value.push(path);
      };
      const moveItem = (arr, index, delta) => {
        const next = index + delta;
        if (next < 0 || next >= arr.length) return;
        const [item] = arr.splice(index, 1);
        arr.splice(next, 0, item);
      };
      const crCanSubmit = computed(() => {
        if (saving.value || !crSection.value?.review_revision || crSection.value.needs_refresh) return false;
        if (crRole.value === 'collection') return true;
        if (crRole.value === 'main') return crSelectedPaths.value.length === 1;
        if (crRole.value === 'part') return crSelectedPaths.value.length >= 2;
        return false;
      });
      const submitCr = async () => {
        if (!crCanSubmit.value) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: 'collection_resolve',
              role: crRole.value,
              review_revision: crSection.value.review_revision,
              candidate_path: crRole.value === 'main' ? crSelectedPaths.value[0] : null,
              candidate_paths: crRole.value === 'part' ? [...crSelectedPaths.value] : [],
            }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '提交多视频审核失败');
          emit('notify', { message: data.message || '已进入串行发布队列', type: 'success' });
          emit('mutated', data);
          if (!maybeAutoAdvance()) emit('close');
        } catch (e) {
          error.value = e.message || '提交失败';
        } finally {
          saving.value = false;
        }
      };

      // ---- 2. Shared & leftover helpers ----
      const sharedSelectedRows = computed(() => {
        const byKey = new Map((sharedSection.value?.candidates || []).map(c => [candidateKey(c), c]));
        return sharedSelectedKeys.value.map(k => byKey.get(k)).filter(Boolean);
      });
      const toggleSharedCandidate = row => {
        const key = candidateKey(row);
        const idx = sharedSelectedKeys.value.indexOf(key);
        if (idx >= 0) {
          sharedSelectedKeys.value.splice(idx, 1);
          return;
        }
        // Only one physical source group per confirmation
        const existing = sharedSelectedRows.value[0];
        if (existing && (existing.source_code !== row.source_code || existing.resource_id !== row.resource_id)) {
          sharedSelectedKeys.value = [key];
        } else {
          sharedSelectedKeys.value.push(key);
        }
      };
      const sharedCanConfirm = computed(() => {
        if (saving.value || !sharedSelectedRows.value.length) return false;
        return sharedSelectedRows.value.every(r => r.eligible && r.review_revision);
      });
      const confirmShared = async () => {
        if (!sharedCanConfirm.value) return;
        const rows = sharedSelectedRows.value;
        const first = rows[0];
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: 'shared_confirm',
              role: rows.length > 1 ? 'part' : 'main',
              source_code: first.source_code,
              resource_id: first.resource_id,
              review_revision: first.review_revision,
              candidate_ids: rows.map(r => r.id),
            }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '确认归属失败');
          emit('notify', { message: data.message || '已排队发布', type: 'success' });
          emit('mutated', data);
          await load({ preserveTab: true });
          if (activeTabs(workspace.value).length === 0) maybeAutoAdvance();
        } catch (e) {
          error.value = e.message || '确认归属失败';
        } finally {
          saving.value = false;
        }
      };

      const pendingGroupDecisions = computed(() =>
        buildGroupDecisions(sharedSection.value?.candidates || [], groupChoices)
      );
      const saveGroupDecisions = async () => {
        if (saving.value || !pendingGroupDecisions.value.length) return;
        saving.value = true;
        error.value = '';
        const selectedJson = JSON.stringify(pendingGroupDecisions.value);
        if (!groupRequest || groupRequest.selected !== selectedJson) {
          const bytes = new Uint8Array(16);
          (root.crypto?.getRandomValues ? root.crypto.getRandomValues(bytes) : bytes.fill(1));
          groupRequest = {
            selected: selectedJson,
            id: Array.from(bytes, b => b.toString(16).padStart(2, '0')).join(''),
          };
        }
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: 'group_assign',
              request_id: groupRequest.id,
              decisions: pendingGroupDecisions.value,
            }),
          });
          const data = await res.json();
          if (!Array.isArray(data.results)) throw new Error(data.detail || '保存分组归属失败');
          groupResults.value = data.results;
          const okCount = data.results.filter(r => r.saved).length;
          if (okCount > 0) emit('mutated', data);
          notice.value = `已保存 ${okCount} 项归属，失败 ${data.results.length - okCount} 项`;
        } catch (e) {
          error.value = e.message || '保存分组归属失败';
        } finally {
          saving.value = false;
        }
      };

      const toggleIgnoreKey = row => {
        const key = candidateKey(row);
        const idx = ignoreSelectedKeys.value.indexOf(key);
        if (idx >= 0) ignoreSelectedKeys.value.splice(idx, 1);
        else ignoreSelectedKeys.value.push(key);
      };
      const selectSuggestedIgnores = () => {
        const keys = suggestedIgnoreKeys(sharedSection.value?.candidates || []);
        ignoreSelectedKeys.value = [...new Set([...ignoreSelectedKeys.value, ...keys])];
      };
      const confirmBatchIgnore = async () => {
        if (saving.value || !ignoreSelectedKeys.value.length) return;
        const byKey = new Map((sharedSection.value?.candidates || []).map(c => [candidateKey(c), c]));
        const items = ignoreSelectedKeys.value.map(k => byKey.get(k)).filter(Boolean).map(c => ({
          source_code: c.source_code,
          resource_id: c.resource_id,
          candidate_id: c.id,
        }));
        if (!items.length) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ operation: 'leftover_ignore', ignore_items: items }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '批量标记不要失败');
          emit('notify', { message: data.message || '已标记不要', type: 'success' });
          emit('mutated', data);
          ignoreSelectedKeys.value = [];
          await load({ preserveTab: true });
          if (activeTabs(workspace.value).length === 0) maybeAutoAdvance();
        } catch (e) {
          error.value = e.message || '批量标记不要失败';
        } finally {
          saving.value = false;
        }
      };

      // ---- 3. Supplement review & publish helpers ----
      const toggleSupPath = (memberId, path) => {
        const draft = supDrafts[memberId];
        if (!draft) return;
        const idx = draft.selected_paths.indexOf(path);
        if (idx >= 0) draft.selected_paths.splice(idx, 1);
        else draft.selected_paths.push(path);
      };
      const saveSupMember = async (member, finishBatch = false) => {
        const draft = supDrafts[member.id];
        if (saving.value || !draft?.role || !supSection.value?.revision) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: 'supplement_decide',
              member_id: member.id,
              role: draft.role,
              ignore_kind: draft.ignore_kind || 'duplicate',
              review_revision: supSection.value.revision,
              candidate_paths: draft.selected_paths,
              note: draft.note || '',
              finish_batch: finishBatch,
            }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '保存补充资源判断失败');
          emit('notify', { message: finishBatch ? '已保存判断并完成本批审核' : '已记录本条补充判断', type: 'success' });
          emit('mutated', data);
          await load({ preserveTab: true });
        } catch (e) {
          error.value = e.message || '保存失败';
        } finally {
          saving.value = false;
        }
      };
      const finishSupBatch = async () => {
        if (saving.value || !supSection.value?.revision) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ operation: 'supplement_finish', review_revision: supSection.value.revision }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '完成批次审核失败');
          emit('notify', { message: '已完成本批内容审核', type: 'success' });
          emit('mutated', data);
          await load({ preserveTab: true });
        } catch (e) {
          error.value = e.message || '操作失败';
        } finally {
          saving.value = false;
        }
      };

      const supPublishableCandidates = computed(() => {
        const out = [];
        for (const m of supSection.value?.members || []) {
          if (!['alternative', 'parts'].includes(m.decision)) continue;
          const allowed = new Set(m.selected_paths || []);
          for (const c of m.candidates || []) {
            if (!c.incorporated && (!allowed.size || allowed.has(c.path))) {
              out.push({ member_id: m.id, path: c.path, name: c.name, size: c.size, preview_url: c.preview_url });
            }
          }
        }
        return out;
      });
      const toggleSupPubCandidate = item => {
        const idx = supPubSelected.value.findIndex(x => x.member_id === item.member_id && x.path === item.path);
        if (idx >= 0) supPubSelected.value.splice(idx, 1);
        else supPubSelected.value.push({ member_id: item.member_id, path: item.path });
      };
      const isSupPubSelected = item => supPubSelected.value.some(x => x.member_id === item.member_id && x.path === item.path);
      const generateSupPlan = async () => {
        if (saving.value || !supSection.value?.batch?.id || !supPubSelected.value.length) return;
        saving.value = true;
        error.value = '';
        supPubConfirmed.value = false;
        try {
          const selected = [...supPubSelected.value];
          if (supPubKind.value === 'merge_parts') {
            for (const pf of supSection.value?.primary_files?.candidates || []) {
              if (pf.primary_id) selected.unshift({ primary_id: pf.primary_id });
            }
          }
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: 'supplement_publish_plan',
              batch_id: supSection.value.batch.id,
              review_revision: supSection.value.revision,
              kind: supPubKind.value,
              layout: supPubKind.value === 'merge_parts' ? 'parts' : supPubLayout.value,
              selected,
            }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '生成发布确认失败');
          supPubPlan.value = data.publication || data;
          notice.value = '已生成发布计划，请核对精确路径后勾选确认';
        } catch (e) {
          error.value = e.message || '生成发布确认失败';
        } finally {
          saving.value = false;
        }
      };
      const confirmSupPlan = async (plan, resume = false) => {
        if (saving.value || !plan?.id || !supPubConfirmed.value) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch(endpoint() + '/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              operation: resume ? 'supplement_publish_resume' : 'supplement_publish_confirm',
              publication_id: plan.id,
              review_revision: plan.revision,
              confirmed: true,
            }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '排队发布失败');
          emit('notify', { message: data.message || '补充发布已进入串行队列', type: 'success' });
          emit('mutated', data);
          supPubPlan.value = null;
          supPubConfirmed.value = false;
          await load({ preserveTab: true });
          if (activeTabs(workspace.value).length === 0) maybeAutoAdvance();
        } catch (e) {
          error.value = e.message || '排队发布失败';
        } finally {
          saving.value = false;
        }
      };

      const markDuplicateCovered = async (target) => {
        if (saving.value || !target?.code || !props.code) return;
        const msg = `确认将 ${props.code} 标记为重复条目（已由 ${target.code} 收录）？\n\n标记后将移出待办，后续定时同步不再自动推送；不会删除任何 CD2 网盘文件，随时可在「校正与维护」取消。`;
        if (typeof confirm === 'function' && !confirm(msg)) return;
        saving.value = true;
        error.value = '';
        try {
          const res = await fetch('/api/videos/' + encodeURIComponent(props.code) + '/mark-duplicate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ covered_by_code: target.code }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || '标记重复条目失败');
          emit('notify', { message: data.message || `已标记由 ${target.code} 收录`, type: 'success' });
          emit('mutated', data);
          if (!maybeAutoAdvance()) emit('close');
        } catch (e) {
          error.value = e.message || '标记重复条目失败';
        } finally {
          saving.value = false;
        }
      };

      const close = () => {
        if (saving.value) return;
        emit('close');
      };
      const onKeydown = e => {
        if (!props.show || e.key !== 'Escape' || saving.value) return;
        e.preventDefault();
        if (coverExpanded.value || lightboxUrl.value) {
          coverExpanded.value = false;
          lightboxUrl.value = '';
          return;
        }
        close();
      };

      watch(() => [props.show, props.code], ([open, code]) => {
        if (open && code) load({ preserveTab: false });
        else if (!open) resetSelections();
      }, { immediate: true });

      onMounted(() => typeof window !== 'undefined' && window.addEventListener('keydown', onKeydown));
      onBeforeUnmount(() => typeof window !== 'undefined' && window.removeEventListener('keydown', onKeydown));

      return {
        loading, refreshing, saving, error, notice, workspace, activeTab, tabs,
        crSection, sharedSection, supSection, sortedCrCandidates, largestCrPath, sortedSharedCandidates, largestSharedKey,
        relatedWorks, relatedWorkActor, coverSrc, coverFullSrc, coverFailed, coverExpanded, lightboxUrl, failedWorkCovers, markWorkCoverFailed, coverProxyUrl, parentDirLabel, shortBlockTag,
        queueList, queueIndex, prevCode, nextCode, goCode,
        previewUrl, previewKey, togglePreview,
        crRole, crSelectedPaths, toggleCrPath, moveItem, crCanSubmit, submitCr,
        sharedMode, sharedSelectedKeys, sharedSelectedRows, toggleSharedCandidate, sharedCanConfirm, confirmShared,
        groupChoices, groupResults, pendingGroupDecisions, saveGroupDecisions,
        ignoreSelectedKeys, toggleIgnoreKey, selectSuggestedIgnores, confirmBatchIgnore,
        supDrafts, toggleSupPath, saveSupMember, finishSupBatch,
        supPubKind, supPubLayout, supPubSelected, supPublishableCandidates, toggleSupPubCandidate, isSupPubSelected,
        supPubPlan, supPubConfirmed, generateSupPlan, confirmSupPlan, markDuplicateCovered,
        candidateKey, formatSize, load, refreshSource, close, emit,
      };
    },
    template: `
<div v-if="show" class="fixed inset-0 z-[108] bg-black/60 backdrop-blur-sm flex items-end sm:items-center justify-center sm:p-4" @click.self="close">
  <section id="attribution-review-dialog" class="apple-grouped-card attribution-dialog" role="dialog" aria-modal="true" aria-labelledby="attribution-dialog-title">
    <header class="attribution-header">
      <div class="attribution-header-main">
        <button v-if="coverSrc && !coverFailed" type="button" class="attribution-cover-btn" @click="coverExpanded = true" aria-label="放大查看影片封面" title="点击放大封面">
          <img :src="coverSrc" alt="" @error="coverFailed = true" loading="lazy">
        </button>
        <span v-else class="attribution-cover-placeholder" aria-hidden="true"><i class="ph ph-film-strip"></i></span>
        <div class="min-w-0">
          <div class="attribution-title-line">
            <h2 id="attribution-dialog-title">文件归属审核</h2>
            <span v-if="queueList.length > 1 && queueIndex >= 0" class="attribution-queue-pill">第 {{ queueIndex + 1 }} / {{ queueList.length }} 部</span>
            <span v-if="workspace?.video?.in_emby" class="attribution-badge">Emby 已收录</span>
          </div>
          <p v-if="workspace?.video" class="attribution-subtitle">
            <span class="font-mono text-apple-red">{{ workspace.video.code }}</span> · {{ workspace.video.title }}
          </p>
          <p v-if="workspace?.video && (workspace.video.actor_name || workspace.video.publish_time)" class="attribution-meta-line">
            <span v-if="workspace.video.actor_name">{{ workspace.video.actor_name }}</span>
            <span v-if="workspace.video.actor_name && workspace.video.publish_time"> · </span>
            <span v-if="workspace.video.publish_time">发布 {{ workspace.video.publish_time.slice(0, 10) }}</span>
          </p>
        </div>
      </div>
      <div class="attribution-header-actions">
        <template v-if="queueList.length > 1">
          <button type="button" class="cn-control intake-button intake-icon-button" :disabled="saving || !prevCode" aria-label="上一部待审核影片" title="上一部" @click="goCode(prevCode)"><i class="ph ph-caret-left" aria-hidden="true"></i></button>
          <button type="button" class="cn-control intake-button intake-icon-button" :disabled="saving || !nextCode" aria-label="下一部待审核影片" title="下一部" @click="goCode(nextCode)"><i class="ph ph-caret-right" aria-hidden="true"></i></button>
        </template>
        <button type="button" class="cn-control intake-button" :disabled="loading || saving" @click="load({ preserveTab: true })">刷新状态</button>
        <button type="button" class="cn-control intake-button intake-icon-button" :disabled="saving" aria-label="关闭文件归属审核" @click="close"><i class="ph ph-x" aria-hidden="true"></i></button>
      </div>
    </header>
    <div v-if="(coverExpanded && coverFullSrc) || lightboxUrl" class="attribution-cover-lightbox" role="dialog" aria-label="影片封面大图" @click="coverExpanded = false; lightboxUrl = ''">
      <img :src="lightboxUrl || coverFullSrc" alt="" @click.stop>
      <button type="button" class="cn-control intake-button attribution-cover-close" @click="coverExpanded = false; lightboxUrl = ''">关闭大图</button>
    </div>

    <nav v-if="tabs.length > 1" class="attribution-tabs" role="tablist" aria-label="归属审核分区">
      <button v-for="t in tabs" :key="t.id" type="button" role="tab" :aria-selected="activeTab === t.id"
        :class="['attribution-tab', { active: activeTab === t.id }]" @click="activeTab = t.id">
        <span>{{ t.label }}</span><b v-if="t.count">{{ t.count }}</b>
      </button>
    </nav>

    <div class="attribution-body">
      <p v-if="loading" class="attribution-status" role="status">正在读取归属审核快照…</p>
      <p v-if="error" class="attribution-alert" role="alert">{{ error }}</p>
      <p v-if="notice" class="attribution-notice" role="status">{{ notice }}</p>

      <!-- Section 1: Multi-video / multi-link initial review -->
      <section v-if="!loading && activeTab === 'collection_review' && crSection?.active" class="attribution-section">
        <div class="attribution-toolbar">
          <div class="attribution-role-pills" role="group" aria-label="选择处理方式">
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': crRole === 'main' }]" @click="crRole = 'main'; crSelectedPaths = crSelectedPaths.slice(0,1)">正片（单片）</button>
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': crRole === 'part' }]" @click="crRole = 'part'">分段（CD1, CD2…）</button>
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': crRole === 'collection' }]" @click="crRole = 'collection'">合集归档</button>
          </div>
          <button type="button" class="cn-control intake-button" :disabled="saving || !!refreshing" @click="refreshSource('collection_review')">
            {{ refreshing.startsWith('collection_review') ? '正在读取暂存…' : '重新读取暂存文件' }}
          </button>
        </div>
        <p v-for="(w, i) in crSection.warnings" :key="i" class="attribution-alert" role="status">{{ w }}</p>
        <div v-if="crRole !== 'collection'" class="attribution-file-list">
          <article v-for="c in sortedCrCandidates" :key="c.path" class="attribution-file-row" :class="{ 'attribution-file-largest': c.path === largestCrPath }">
            <label class="attribution-file-check">
              <input :type="crRole === 'main' ? 'radio' : 'checkbox'" name="cr-main"
                :checked="crSelectedPaths.includes(c.path)" @change="toggleCrPath(c.path)">
              <span class="min-w-0">
                <strong class="attribution-file-name">
                  <span>{{ c.name }}</span>
                  <span v-if="c.size" class="attribution-size-pill">{{ formatSize(c.size) }}</span>
                  <span v-if="c.path === largestCrPath" class="attribution-main-badge">最大文件</span>
                </strong>
                <small>{{ c.path }}<template v-if="c.source_label"> · {{ c.source_label }}</template></small>
                <small v-if="c.suggested_ignore" class="attribution-hint-warn">建议忽略：{{ c.suggested_reason }}</small>
              </span>
            </label>
            <button type="button" class="cn-control intake-button" @click="togglePreview('cr:' + c.path, c.preview_url)">
              {{ previewKey === 'cr:' + c.path ? '收起预览' : '预览' }}
            </button>
            <div v-if="previewKey === 'cr:' + c.path" class="attribution-preview">
              <video :src="previewUrl" controls playsinline preload="metadata"></video>
            </div>
          </article>
        </div>
        <div v-if="crRole === 'part' && crSelectedPaths.length > 1" class="attribution-order-box">
          <h4>分段顺序</h4>
          <div v-for="(p, idx) in crSelectedPaths" :key="p" class="attribution-order-row">
            <span class="font-mono text-xs">CD{{ idx + 1 }}</span>
            <span class="min-w-0 flex-1 truncate text-xs">{{ p }}</span>
            <button type="button" class="cn-control intake-button" :disabled="idx === 0" @click="moveItem(crSelectedPaths, idx, -1)">上移</button>
            <button type="button" class="cn-control intake-button" :disabled="idx === crSelectedPaths.length - 1" @click="moveItem(crSelectedPaths, idx, 1)">下移</button>
          </div>
        </div>
        <p v-if="crRole === 'collection'" class="attribution-muted">整包将归入合集目录，不作为普通单片自动刮削，不会重新提交磁链。</p>
        <div class="attribution-section-actions">
          <button type="button" class="cn-control intake-button intake-primary" :disabled="!crCanSubmit" @click="submitCr">
            {{ saving ? '提交中…' : crRole === 'collection' ? '确认合集归档' : crRole === 'part' ? '按 CD1–CD' + crSelectedPaths.length + ' 排队发布' : '确认正片并排队发布' }}
          </button>
        </div>
      </section>

      <!-- Section 2: Shared & leftover candidates -->
      <section v-if="!loading && activeTab === 'shared_and_leftovers' && sharedSection?.active" class="attribution-section">
        <p v-if="sharedSection.same_title_in_library?.length" class="attribution-alert" role="status">
          同名同磁链影片已入库：{{ sharedSection.same_title_in_library.join('、') }}，请先核对是否重复建档。
        </p>
        <section v-if="sharedSection.covered_by_candidates?.length && !workspace?.video?.in_emby && workspace?.video?.mdc_status !== 'duplicate_covered'" class="intake-duplicate-card" aria-label="同磁链已收录提示">
          <div class="intake-duplicate-head"><i class="ph ph-copy-simple" aria-hidden="true"></i><strong>同磁链作品已收录</strong></div>
          <p>若本片与下方已入库作品为同一部片（一片双号），可直接标记为重复条目，清掉待办且后续同步不再自动推送，不删网盘文件。</p>
          <div class="intake-duplicate-actions">
            <button v-for="c in sharedSection.covered_by_candidates" :key="c.code" type="button" class="cn-control intake-button" :disabled="saving" @click="markDuplicateCovered(c)">
              标记为重复（已由 {{ c.code }} 收录）<template v-if="c.title"> · {{ c.title }}</template>
            </button>
          </div>
        </section>
        <p v-if="sharedSection.warning" class="attribution-alert" role="status">{{ sharedSection.warning }}</p>

        <div class="attribution-toolbar">
          <div class="attribution-role-pills" role="group" aria-label="共享与剩余候选操作模式">
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': sharedMode === 'current' }]" @click="sharedMode = 'current'">正片 / 分段（给当前影片）</button>
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': sharedMode === 'group' }]" @click="sharedMode = 'group'">跨作品分配</button>
            <button type="button" :class="['cn-control intake-button', { 'intake-primary': sharedMode === 'ignore' }]" @click="sharedMode = 'ignore'">批量标记不要</button>
          </div>
          <div v-if="sharedMode === 'ignore' && sharedSection.suggested_ignore_count > 0">
            <button type="button" class="cn-control intake-button" :disabled="saving" @click="selectSuggestedIgnores">
              勾选疑似无关（{{ sharedSection.suggested_ignore_count }}）
            </button>
          </div>
        </div>

        <!-- Refresh sources bar -->
        <div v-if="sharedSection.refresh_sources?.length" class="attribution-refresh-bar">
          <div v-for="src in sharedSection.refresh_sources" :key="src.code + '-' + src.resource_id" class="attribution-refresh-item">
            <span class="text-xs">来源 <b class="font-mono">{{ src.code }}</b><template v-if="src.resource_id"> · 旧代保留资源</template><template v-if="src.in_emby"> · 已入库</template></span>
            <button type="button" class="cn-control intake-button" :disabled="saving || !!refreshing"
              @click="refreshSource('leftovers', { source_code: src.code, resource_id: src.resource_id })">
              {{ refreshing === 'leftovers:' + src.code + ':' + src.resource_id ? '读取中…' : '读取暂存文件' }}
            </button>
          </div>
        </div>

        <p v-if="!sharedSection.candidates?.length" class="attribution-muted">暂无已记录的候选文件，可先点击上方「读取暂存文件」。</p>

        <!-- Mode A: Confirm for current film -->
        <template v-if="sharedMode === 'current' && sortedSharedCandidates.length">
          <div class="attribution-file-list">
            <article v-for="row in sortedSharedCandidates" :key="candidateKey(row)" class="attribution-file-row" :class="{ 'attribution-file-largest': candidateKey(row) === largestSharedKey }">
              <label class="attribution-file-check">
                <input type="checkbox" :checked="sharedSelectedKeys.includes(candidateKey(row))"
                  :disabled="!row.eligible || saving" @change="toggleSharedCandidate(row)">
                <span class="min-w-0">
                  <strong class="attribution-file-name">
                    <span>{{ row.name }}</span>
                    <span v-if="row.size" class="attribution-size-pill">{{ formatSize(row.size) }}</span>
                    <span v-if="candidateKey(row) === largestSharedKey" class="attribution-main-badge">最大文件</span>
                  </strong>
                  <small>来源 {{ row.source_code }}<template v-if="row.retained"> · 旧代保留</template> · {{ row.candidate_path }}</small>
                  <small v-if="row.assigned_code">已保存归属：{{ row.assigned_code }}</small>
                  <small v-if="row.blocked_reason" class="attribution-hint-warn">{{ row.blocked_reason }}</small>
                  <small v-else-if="row.suggested_ignore" class="attribution-hint-warn">建议忽略：{{ row.suggested_reason }}</small>
                </span>
              </label>
              <button type="button" class="cn-control intake-button" @click="togglePreview(candidateKey(row), row.preview_url)">
                {{ previewKey === candidateKey(row) ? '收起预览' : '预览' }}
              </button>
              <div v-if="previewKey === candidateKey(row)" class="attribution-preview">
                <video :src="previewUrl" controls playsinline preload="metadata"></video>
              </div>
            </article>
          </div>
          <div v-if="sharedSelectedRows.length > 1" class="attribution-order-box">
            <h4>分段顺序（自动按分段发布）</h4>
            <div v-for="(item, idx) in sharedSelectedRows" :key="candidateKey(item)" class="attribution-order-row">
              <span class="font-mono text-xs">CD{{ idx + 1 }}</span>
              <span class="min-w-0 flex-1 truncate text-xs">{{ item.name }}</span>
              <button type="button" class="cn-control intake-button" :disabled="idx === 0" @click="moveItem(sharedSelectedKeys, idx, -1)">上移</button>
              <button type="button" class="cn-control intake-button" :disabled="idx === sharedSelectedRows.length - 1" @click="moveItem(sharedSelectedKeys, idx, 1)">下移</button>
            </div>
          </div>
          <div class="attribution-section-actions">
            <button type="button" class="cn-control intake-button intake-primary" :disabled="!sharedCanConfirm" @click="confirmShared">
              {{ saving ? '确认中…' : sharedSelectedRows.length > 1 ? '确认按 ' + sharedSelectedRows.length + ' 段发布' : '确认正片给当前影片并发布' }}
            </button>
          </div>
        </template>

        <!-- Mode B: Group assignment across related works -->
        <template v-if="sharedMode === 'group' && sortedSharedCandidates.length">
          <div v-if="relatedWorks.length" class="gr-works-block">
            <div class="gr-section-label"><span>同磁链关联作品</span><b>{{ relatedWorks.length }} 部</b></div>
            <div class="gr-works-grid">
              <div v-for="work in relatedWorks" :key="work.code" class="gr-work-card" :class="{ 'is-emby': work.in_emby }">
                <button v-if="work.cover_url && !failedWorkCovers[work.cover_url]" type="button" class="gr-work-cover" @click="lightboxUrl = coverProxyUrl(work.cover_url, 'original')" :aria-label="'放大查看 ' + work.code + ' 封面'" title="点击放大封面">
                  <img :src="coverProxyUrl(work.cover_url, 'avatar')" alt="" loading="lazy" @error="markWorkCoverFailed(work.cover_url)">
                </button>
                <span v-else class="gr-work-cover-empty" aria-hidden="true"><i class="ph ph-film-strip"></i></span>
                <div class="gr-work-info">
                  <div class="gr-work-top">
                    <b class="gr-work-code">{{ work.code }}</b>
                    <span v-if="work.in_emby" class="gr-work-tag emby">已入库</span>
                    <span v-else class="gr-work-tag pending">待分配</span>
                  </div>
                  <span v-if="work.actor_name" class="gr-work-actor">{{ work.actor_name }}</span>
                  <span class="gr-work-title" :title="work.title">{{ work.title }}</span>
                </div>
              </div>
            </div>
          </div>
          <div class="attribution-file-list">
            <article v-for="row in sortedSharedCandidates" :key="candidateKey(row)" class="gr-card" :class="{ 'is-assigned': !!groupChoices[candidateKey(row)], 'attribution-file-largest': candidateKey(row) === largestSharedKey }">
              <div class="gr-card-head">
                <div class="gr-card-title-wrap">
                  <strong class="gr-card-title">{{ row.name }}</strong>
                  <div class="gr-card-meta">
                    <span v-if="row.size" class="attribution-size-pill">{{ formatSize(row.size) }}</span>
                    <span v-if="candidateKey(row) === largestSharedKey" class="attribution-main-badge">最大文件</span>
                    <span class="gr-meta-text">来源 {{ row.source_code }}</span>
                    <span v-if="parentDirLabel(row.candidate_path, row.name)" class="gr-meta-path" :title="row.candidate_path">{{ parentDirLabel(row.candidate_path, row.name) }}</span>
                    <span v-if="row.assigned_code" class="gr-assigned-badge">当前归属 → {{ row.assigned_code }}</span>
                  </div>
                </div>
                <button type="button" class="cn-control intake-button gr-preview-btn" @click="togglePreview(candidateKey(row), row.preview_url)">
                  <i :class="previewKey === candidateKey(row) ? 'ph ph-eye-slash' : 'ph ph-play-circle'" aria-hidden="true"></i>
                  <span>{{ previewKey === candidateKey(row) ? '收起预览' : '预览' }}</span>
                </button>
              </div>
              <fieldset class="group-review-choice" :disabled="saving">
                <legend class="sr-only">{{ row.name }} 归属</legend>
                <label class="gr-chip" :class="{ 'is-selected': !groupChoices[candidateKey(row)] }">
                  <input type="radio" :name="'grp-' + candidateKey(row)" :checked="!groupChoices[candidateKey(row)]" @change="delete groupChoices[candidateKey(row)]">
                  <span>暂缓保留</span>
                </label>
                <label v-for="opt in row.target_options" :key="opt.code" class="gr-chip" :class="{ 'is-selected': groupChoices[candidateKey(row)] === opt.code, 'is-disabled': !!opt.reason }" :title="opt.reason || (opt.code + (relatedWorkActor(opt.code) ? ' · ' + relatedWorkActor(opt.code) : ''))">
                  <input type="radio" :name="'grp-' + candidateKey(row)" v-model="groupChoices[candidateKey(row)]" :value="opt.code" :disabled="!!opt.reason">
                  <span class="gr-chip-code">{{ opt.code }}</span>
                  <span v-if="relatedWorkActor(opt.code)" class="gr-chip-actor">{{ relatedWorkActor(opt.code) }}</span>
                  <span v-if="opt.reason" class="gr-chip-reason">{{ shortBlockTag(opt.reason) }}</span>
                </label>
              </fieldset>
              <div v-if="previewKey === candidateKey(row)" class="gr-video-wrap">
                <video :src="previewUrl" controls playsinline preload="metadata"></video>
              </div>
            </article>
          </div>
          <div class="attribution-section-actions">
            <span class="attribution-muted">已选 {{ pendingGroupDecisions.length }} 项（仅保存归属，不立刻移动文件）</span>
            <button type="button" class="cn-control intake-button intake-primary" :disabled="saving || !pendingGroupDecisions.length" @click="saveGroupDecisions">
              {{ saving ? '保存中…' : '确认保存归属' }}
            </button>
          </div>
        </template>

        <!-- Mode C: Batch ignore (explicit user confirmation, never deletes CD2 files) -->
        <template v-if="sharedMode === 'ignore' && sortedSharedCandidates.length">
          <p class="attribution-muted">勾选确认不要的候选文件。标记后不再出现在待办提醒里，<strong>不会删除 CD2 网盘原文件</strong>。</p>
          <div class="attribution-file-list">
            <article v-for="row in sortedSharedCandidates" :key="candidateKey(row)" class="attribution-file-row">
              <label class="attribution-file-check">
                <input type="checkbox" :checked="ignoreSelectedKeys.includes(candidateKey(row))" :disabled="saving" @change="toggleIgnoreKey(row)">
                <span class="min-w-0">
                  <strong class="attribution-file-name">
                    <span>{{ row.name }}</span>
                    <span v-if="row.size" class="attribution-size-pill">{{ formatSize(row.size) }}</span>
                  </strong>
                  <small>来源 {{ row.source_code }} · {{ row.candidate_path }}</small>
                  <small v-if="row.suggested_ignore" class="attribution-hint-warn">规则建议：{{ row.suggested_reason }}</small>
                </span>
              </label>
              <button type="button" class="cn-control intake-button" @click="togglePreview(candidateKey(row), row.preview_url)">
                {{ previewKey === candidateKey(row) ? '收起预览' : '预览' }}
              </button>
              <div v-if="previewKey === candidateKey(row)" class="attribution-preview">
                <video :src="previewUrl" controls playsinline preload="metadata"></video>
              </div>
            </article>
          </div>
          <div class="attribution-section-actions">
            <span class="attribution-muted">已勾选 {{ ignoreSelectedKeys.length }} 个文件</span>
            <button type="button" class="cn-control intake-button intake-primary" :disabled="saving || !ignoreSelectedKeys.length" @click="confirmBatchIgnore">
              {{ saving ? '处理中…' : '确认标记不要（不删网盘）' }}
            </button>
          </div>
        </template>
      </section>

      <!-- Section 3: Supplemental review & publication -->
      <section v-if="!loading && activeTab === 'supplement' && supSection?.active" class="attribution-section">
        <div class="attribution-toolbar">
          <span class="text-xs font-semibold">
            <template v-if="supSection.batch">补充批次 #{{ supSection.batch.id }} · {{ supSection.batch.state === 'reviewed' ? '已完成审核' : '待内容审核' }}</template>
            <template v-else>补充发布记录</template>
          </span>
          <button type="button" class="cn-control intake-button" :disabled="saving || !!refreshing"
            @click="refreshSource('supplement', { batch_id: supSection.batch?.id || null })">
            {{ refreshing.startsWith('supplement') ? '正在核查落盘与原片…' : '核查落盘与原片' }}
          </button>
        </div>

        <!-- Review members when batch is in review -->
        <template v-if="supSection.batch?.state === 'review'">
          <article v-for="m in supSection.members" :key="m.id" class="attribution-subcard">
            <div class="attribution-file-top">
              <strong>补充资源 #{{ m.id }} · {{ m.status }}</strong>
              <small>{{ m.landing_message }}</small>
            </div>
            <div v-if="supDrafts[m.id]" class="attribution-sup-form">
              <label class="text-xs">选择角色
                <select v-model="supDrafts[m.id].role" class="apple-field rounded-lg px-2 py-1.5 text-xs ml-2">
                  <option value="">请选择</option>
                  <option value="alternative">同作其他版本 / 花絮</option>
                  <option value="part">分段（CD1, CD2…）</option>
                  <option value="collection">合集归档</option>
                  <option value="ignore">不要（重复 / 无关）</option>
                  <option value="defer">暂缓，保留文件</option>
                </select>
              </label>
              <label v-if="supDrafts[m.id].role === 'ignore'" class="text-xs ml-2">原因
                <select v-model="supDrafts[m.id].ignore_kind" class="apple-field rounded-lg px-2 py-1.5 text-xs ml-1">
                  <option value="duplicate">与原片重复</option>
                  <option value="unrelated">其他作品 / 无关</option>
                </select>
              </label>
            </div>
            <div v-if="m.candidates?.length" class="attribution-file-list">
              <div v-for="c in m.candidates" :key="c.path" class="attribution-file-row">
                <label class="attribution-file-check">
                  <input type="checkbox" :checked="supDrafts[m.id]?.selected_paths?.includes(c.path)" @change="toggleSupPath(m.id, c.path)">
                  <span class="min-w-0"><strong>{{ c.name }}</strong><small>{{ c.path }}<template v-if="c.size"> · {{ formatSize(c.size) }}</template></small></span>
                </label>
                <button v-if="c.preview_url" type="button" class="cn-control intake-button" @click="togglePreview('sup:' + m.id + ':' + c.path, c.preview_url)">
                  {{ previewKey === 'sup:' + m.id + ':' + c.path ? '收起预览' : '预览' }}
                </button>
                <div v-if="previewKey === 'sup:' + m.id + ':' + c.path" class="attribution-preview">
                  <video :src="previewUrl" controls playsinline preload="metadata"></video>
                </div>
              </div>
            </div>
            <div class="attribution-section-actions">
              <button type="button" class="cn-control intake-button" :disabled="saving || !supDrafts[m.id]?.role" @click="saveSupMember(m, false)">仅保存判断</button>
              <button type="button" class="cn-control intake-button intake-primary" :disabled="saving || !supDrafts[m.id]?.role" @click="saveSupMember(m, true)">保存并完成本批审核</button>
            </div>
          </article>
          <div class="attribution-section-actions">
            <button type="button" class="cn-control intake-button" :disabled="saving" @click="finishSupBatch">完成本批内容审核</button>
          </div>
        </template>

        <!-- Inline formal publication step when batch is reviewed -->
        <template v-if="supSection.batch?.state === 'reviewed'">
          <div class="attribution-subcard">
            <h4>正式发布已审核补充文件</h4>
            <p v-if="!supPublishableCandidates.length" class="attribution-muted">请先点击上方「核查落盘与原片」读取可发布候选，或所有已审核文件均已整合。</p>
            <template v-else>
              <div class="attribution-role-pills">
                <button type="button" :class="['cn-control intake-button', { 'intake-primary': supPubKind === 'append' }]" @click="supPubKind = 'append'">保留原版追加</button>
                <button type="button" :class="['cn-control intake-button', { 'intake-primary': supPubKind === 'replace' }]" @click="supPubKind = 'replace'">替换原版（旧片归档保留）</button>
                <button type="button" :class="['cn-control intake-button', { 'intake-primary': supPubKind === 'merge_parts' }]" @click="supPubKind = 'merge_parts'; supPubLayout = 'parts'">与原片合并分段</button>
              </div>
              <div class="attribution-file-list">
                <label v-for="c in supPublishableCandidates" :key="c.member_id + ':' + c.path" class="attribution-file-check">
                  <input type="checkbox" :checked="isSupPubSelected(c)" @change="toggleSupPubCandidate(c)">
                  <span><strong>{{ c.name }}</strong><small>补充 #{{ c.member_id }} · {{ c.path }}<template v-if="c.size"> · {{ formatSize(c.size) }}</template></small></span>
                </label>
              </div>
              <div class="attribution-section-actions">
                <button type="button" class="cn-control intake-button intake-primary" :disabled="saving || !supPubSelected.length" @click="generateSupPlan">
                  {{ saving ? '正在核验并生成…' : '生成发布确认' }}
                </button>
              </div>
            </template>

            <div v-if="supPubPlan" class="attribution-confirm-box">
              <strong>发布计划 #{{ supPubPlan.id }}（{{ supPubPlan.state }}）</strong>
              <ul v-if="supPubPlan.actions?.length" class="attribution-plan-paths">
                <li v-for="(a, idx) in supPubPlan.actions" :key="idx" class="font-mono text-xs">{{ a.target_path || a.target || a.source_path }}</li>
              </ul>
              <label class="attribution-file-check">
                <input type="checkbox" v-model="supPubConfirmed">
                <span>我已核对作品归属、文件顺序与精确目标路径，确认排队发布。</span>
              </label>
              <button type="button" class="cn-control intake-button intake-primary" :disabled="saving || !supPubConfirmed" @click="confirmSupPlan(supPubPlan, supPubPlan.state === 'needs_review')">
                {{ saving ? '排队中…' : supPubPlan.state === 'needs_review' ? '已核查，按原计划继续' : '确认并排队发布' }}
              </button>
            </div>
          </div>
        </template>

        <!-- Existing publication records needing review -->
        <div v-for="p in supSection.publications || []" :key="p.id" class="attribution-subcard">
          <div class="attribution-file-top">
            <strong class="font-mono text-xs">{{ p.id }}</strong>
            <span class="attribution-badge">{{ p.state }}</span>
          </div>
          <p v-if="p.error_message" class="attribution-alert">{{ p.error_message }}</p>
          <button v-if="p.state === 'needs_review'" type="button" class="cn-control intake-button" @click="supPubPlan = p; supPubConfirmed = false">核查并按原计划继续</button>
        </div>
      </section>

      <p v-if="!loading && activeTab === 'none'" class="attribution-muted">当前影片没有待处理的归属审核事项。</p>
    </div>

    <footer class="attribution-footer">
      <div class="attribution-fallback-links">
        <span class="attribution-muted">需要高级选项？</span>
        <button v-if="crSection?.active" type="button" class="attribution-link-btn" @click="emit('fallback', 'review')">经典多视频窗口</button>
        <button v-if="sharedSection?.active" type="button" class="attribution-link-btn" @click="emit('fallback', 'shared')">经典共享/剩余窗口</button>
        <button v-if="supSection?.active" type="button" class="attribution-link-btn" @click="emit('fallback', 'publication')">经典补充发布窗口</button>
      </div>
      <div class="attribution-footer-right">
        <label v-if="queueList.length > 1" class="attribution-autonext">
          <input type="checkbox" :checked="autoNext" @change="emit('update:autoNext', $event.target.checked)">
          <span>审完自动切下一部</span>
        </label>
        <button type="button" class="cn-control intake-button" :disabled="saving" @click="close">关闭</button>
      </div>
    </footer>
  </section>
</div>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
