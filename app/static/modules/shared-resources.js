/* Shared BTIH resource review & leftover staged candidates review dialog module. */
(function initCNMuseSharedResources(root) {
  'use strict';

  function createSharedResourcesModule(ctx) {
    const { reactive, computed } = Vue;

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
      .map(source => ({ ...source, scan_result: sharedResourceReview.source_reads[sharedSourceKey(source)] || null })));

    const applySharedScanEvidence = candidates => {
      const sourceReads = { ...sharedResourceReview.source_reads };
      const scannedPaths = new Map(Object.entries(sourceReads)
        .filter(([, result]) => Array.isArray(result.scanned_candidate_paths))
        .map(([key, result]) => {
          sourceReads[key] = { ...result, missing_count: 0 };
          return [key, new Set(result.scanned_candidate_paths)];
        }));
      const checked = candidates.map(item => {
        const key = sharedSourceKey({ code: item.source_code, resource_id: item.resource_id ?? 0 });
        if (!scannedPaths.has(key) || scannedPaths.get(key).has(item.candidate_path)) return item;
        sourceReads[key].missing_count++;
        return {
          ...item, eligible: false,
          blocked_reason: '本次暂存目录未读到该文件，这是历史记录，请重新核查来源'
        };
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
      ctx.activeActionMenu.value = null;
      try {
        const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
        const res = await fetch('/api/videos/' + encodeURIComponent(video.code) + '/collection-leftovers/refresh' + suffix, { method: 'POST' });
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
      } catch (e) {
        if (requestId !== leftoverRequest) return;
        closeLeftoverReview();
        ctx.showToast('读取剩余候选失败: ' + e.message, 'error');
      } finally {
        if (requestId === leftoverRequest || !leftoverReview.show) leftoverReview.loading = false;
      }
    };

    let sharedResourceRequest = 0;
    let sharedResourceFocus = null;
    const closeSharedResource = () => {
      if (sharedResourceReview.saving) return;
      if (sharedResourceReview.mode === 'group') ctx.bumpWorkbenchRevision();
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
      } else if (event.key === 'Tab') ctx.trapResourceDialogFocus(event);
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
      ctx.activeActionMenu.value = null;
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
      } catch (e) {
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
          + '/collection-leftovers/refresh' + suffix, { method: 'POST' });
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
          sharedResourceReview.source_reads = {
            ...sharedResourceReview.source_reads,
            [sourceKey]: {
              scanned_candidate_count: refreshData.scanned_candidate_count,
              scanned_candidate_paths: [...refreshData.scanned_candidate_paths],
              missing_count: 0,
              no_pending: refreshData.pending_count === 0
                || (Array.isArray(refreshData.candidates) && refreshData.candidates.length === 0)
            }
          };
        }
        sharedResourceReview.candidates = applySharedScanEvidence(data.candidates || []);
      } catch (e) {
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
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            source_code: selected[0].source_code, resource_id: selected[0].resource_id || 0,
            review_revision: selected[0].review_revision, candidate_ids: selected.map(item => item.id), action
          })
        });
        const data = await res.json();
        if (request !== sharedResourceRequest) return;
        if (!res.ok || data.success !== true || data.queued !== true
            || !Number.isSafeInteger(data.job_id) || data.job_id <= 0) {
          throw new Error(data.detail || data.message || '尚未确认排队结果，请重新读取审核记录后核查。');
        }
        ctx.noteQueuedJob(data, action === 'multipart' ? 'publish_assigned_collection_parts' : 'publish_assigned_collection_main',
          { source_code: selected[0].source_code, target_code: target, candidate_ids: selected.map(item => item.id) });
        ctx.bumpWorkbenchRevision();
        sharedResourceReview.saving = false;
        closeSharedResource();
        ctx.showToast(data.message || '已确认归属并进入发布队列', 'success');
      } catch (e) {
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
      if (!ids.length) return ctx.showToast('请先选择要分组的候选', 'warning');
      if (!target) return ctx.showToast('请输入目标番号后再保存分组', 'warning');
      leftoverReview.saving = true;
      try {
        const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
        const res = await fetch('/api/videos/' + encodeURIComponent(leftoverReview.code) + '/collection-leftovers/assign' + suffix, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ candidate_ids: ids, target_code: target })
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.detail || data.message || '分组保存失败');
        leftoverReview.candidates = leftoverReview.candidates.map(item => ids.includes(Number(item.id))
          ? {
            ...item, state: 'assigned_pending', assigned_code: target,
            note: '已保存分组，等待确认发布'
          } : item);
        ctx.showToast(data.message || '已保存分组，尚未移动文件', 'success');
      } catch (e) {
        ctx.showToast('保存共享资源分组失败: ' + e.message, 'error');
      } finally { leftoverReview.saving = false; }
    };

    const publishAssignedCollectionLeftovers = async (action = 'single') => {
      const ids = leftoverReview.selected_ids.map(Number).filter(Number.isSafeInteger);
      const target = String(leftoverReview.target_code || '').trim();
      if (!ids.length) return ctx.showToast('请先选择已分组的候选', 'warning');
      if (!target) return ctx.showToast('请输入目标番号后再排队发布', 'warning');
      if (action === 'single' && ids.length !== 1) return ctx.showToast('单片发布只能选择一个候选', 'warning');
      if (action === 'multipart' && ids.length < 2) return ctx.showToast('分集发布至少选择两个候选', 'warning');
      if (!window.confirm('确认将选中的候选发布到 [' + target + ']？\n不会重新提交磁链，会从现有暂存区移动已确认文件。')) return;
      leftoverReview.saving = true;
      try {
        const suffix = leftoverReview.resource_id ? '?resource_id=' + encodeURIComponent(leftoverReview.resource_id) : '';
        const res = await fetch('/api/videos/' + encodeURIComponent(leftoverReview.code) + '/collection-leftovers/publish-assigned' + suffix, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ candidate_ids: ids, target_code: target, action })
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.detail || data.message || '共享资源发布排队失败');
        ctx.noteQueuedJob(data, action === 'multipart' ? 'publish_assigned_collection_parts' : 'publish_assigned_collection_main', {
          source_code: leftoverReview.code, target_code: target, candidate_ids: ids
        });
        ctx.showToast(data.message || '已进入串行发布队列', 'success');
      } catch (e) {
        ctx.showToast('共享资源发布排队失败: ' + e.message, 'error');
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
        const current = ctx.videos.value.find(item => item.code === leftoverReview.code);
        if (current && !leftoverReview.resource_id) current.leftover_candidate_count = Math.max(0, Number(current.leftover_candidate_count || 0) - 1);
        ctx.showToast('已标记暂不处理，CD2 文件仍保留', 'info');
      } catch (e) {
        ctx.showToast('标记剩余候选失败: ' + e.message, 'error');
      } finally {
        leftoverReview.saving = false;
      }
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createSharedResourcesModule = createSharedResourcesModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
