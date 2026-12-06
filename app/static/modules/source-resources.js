/* Source resources, primary resource preview, resource replacement, magnet editor, and supplemental review dialogs. */
(function initCNMuseSourceResources(root) {
  'use strict';

  function createSourceResourcesModule(ctx) {
    const { reactive, computed } = Vue;
    const { formatTime, isSupportedResourceLink } = root.CNMuseModules.helpers;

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

    const resourceReplacement = reactive({
      show: false, loading: false, saving: false,
      video: null, context: null, magnet: '', confirmed: false, error: ''
    });
    const workbenchPreview = reactive({ show: false, video: null });

    const sourceResources = reactive({
      show: false, loading: false, saving: false, video: null, resources: [], batch: null, check: null,
      source_review: null, confirm_source_change: false, supplements: null, supplementForms: {}, error: '',
      notice: '', publication_retry_batch: 0, publication_member: 0,
      preview_member: 0, preview_path: '', preview_name: '', preview_error: ''
    });

    const primaryResourcePreview = reactive({
      owner: '', code: '', loading: false, loaded: false,
      revision: '', candidates: [], warnings: [], message: '', error: '',
      candidate_id: '', preview_name: '', preview_error: ''
    });
    let primaryPreviewRequest = 0;
    let primaryPreviewController = null;

    const primaryPreviewVideo = (owner) => {
      const supplementPublication = ctx.getSupplementPublication();
      const collectionReview = ctx.collectionReview;
      return owner === 'workbench' && workbenchPreview.show ? workbenchPreview.video
        : owner === 'source' && sourceResources.show ? sourceResources.video
        : owner === 'replacement' && resourceReplacement.show ? resourceReplacement.video
        : owner === 'publication' && supplementPublication.show ? supplementPublication.video
        : owner === 'review' && collectionReview.show && collectionReview.review_scope === 'supplement'
          ? { code: collectionReview.code } : null;
    };

    const clearPrimaryResourcePlayer = () => {
      const player = document.getElementById('primary-resource-preview-' + primaryResourcePreview.owner);
      if (player) { player.pause?.(); player.removeAttribute?.('src'); player.load?.(); }
      Object.assign(primaryResourcePreview, { candidate_id: '', preview_name: '', preview_error: '' });
    };

    const clearPrimaryResourcePreview = () => {
      primaryPreviewRequest++;
      primaryPreviewController?.abort();
      primaryPreviewController = null;
      clearPrimaryResourcePlayer();
      Object.assign(primaryResourcePreview, {
        owner: '', code: '', loading: false, loaded: false,
        revision: '', candidates: [], warnings: [], message: '', error: ''
      });
    };

    const loadPrimaryResourcePreview = async (owner) => {
      const video = primaryPreviewVideo(owner);
      if (!video?.code || (primaryResourcePreview.owner === owner && primaryResourcePreview.loading)) return;
      clearPrimaryResourcePreview();
      const request = primaryPreviewRequest, code = video.code;
      const controller = new AbortController();
      primaryPreviewController = controller;
      Object.assign(primaryResourcePreview, { owner, code, loading: true });
      try {
        const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/primary-resource', { signal: controller.signal });
        const data = await res.json();
        if (request !== primaryPreviewRequest || primaryPreviewVideo(owner)?.code !== code) return;
        if (!res.ok || !data.success) throw new Error(data.detail || '原主资源读取失败');
        Object.assign(primaryResourcePreview, {
          loaded: true, revision: data.revision || '',
          candidates: data.candidates || [], warnings: data.warnings || [], message: data.message || ''
        });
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
      if (!same) Object.assign(state, { candidate_id: candidate.id, preview_name: candidate.name || candidate.path });
    };

    const handlePrimaryResourcePreviewError = (owner, event) => {
      const state = primaryResourcePreview, data = event?.currentTarget?.dataset;
      if (!primaryResourcePreviewUrl(owner) || (data && (data.previewOwner !== owner || data.previewCandidate !== state.candidate_id))) return;
      state.preview_error = '浏览器暂时无法播放，可单独打开播放或在 CD2 核查原主资源。';
    };

    const openWorkbenchPreview = async video => {
      clearPrimaryResourcePreview();
      Object.assign(workbenchPreview, { show: true, video });
      await Vue.nextTick();
      document.getElementById('workbench-resource-preview-dialog')?.focus();
    };
    const closeWorkbenchPreview = () => {
      clearPrimaryResourcePreview();
      workbenchPreview.show = false;
    };
    const workbenchPreviewKey = event => {
      if (event.key === 'Escape') { event.stopPropagation(); closeWorkbenchPreview(); }
      if (event.key === 'Tab') trapResourceDialogFocus(event);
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
      Object.assign(resourceReplacement, {
        show: true, loading: true, saving: false,
        video, context: null, magnet: '', confirmed: false, error: ''
      });
      ctx.activeActionMenu.value = null;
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
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ magnet, revision: form.context.revision, confirmed: form.confirmed })
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.detail || '更换失败');
        ctx.noteQueuedJob(data, 'push_video', { code: form.video.code });
        ctx.bumpWorkbenchRevision();
        ctx.showToast('已更换并排队转存；旧文件保留，使用新暂存目录', 'success');
        form.saving = false; closeResourceReplacement();
        ctx.refreshAfterReplacement();
      } catch (error) {
        form.error = error.message || '更换失败，请核查后重试';
      } finally { form.saving = false; }
    };

    const videoMagnetEditor = reactive({ show: false, saving: false, video: null, magnet: '', error: '' });
    const openVideoMagnetEditor = (video) => {
      videoMagnetEditor.video = video;
      videoMagnetEditor.magnet = video.magnet || '';
      videoMagnetEditor.error = '';
      videoMagnetEditor.show = true;
      ctx.activeActionMenu.value = null;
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
          ctx.noteQueuedJob(data, 'push_video', { code: video.code });
          video.download_status = 'pending';
        }
        videoMagnetEditor.show = false;
        ctx.bumpWorkbenchRevision();
        ctx.showToast(!autoTransfer ? '合集资源链接已保存，请点击“归档合集”继续' : data.duplicate ? '资源链接已保存，转存任务已在队列中' : '资源链接已保存并排队转存，CD2 接受结果待核查', 'success');
        ctx.fetchVideos();
      } catch (error) {
        videoMagnetEditor.error = error.message || '保存资源链接失败，请稍后重试';
      } finally {
        videoMagnetEditor.saving = false;
      }
    };

    let sourceResourceRequest = 0;
    let sourceResourceFocus = null;
    const bumpSourceResourceRequest = () => { sourceResourceRequest++; };

    const sourceResourceStatus = (status) => ({
      unsubmitted: '未提交', pending: '提交中', queued: '排队中', running: '提交中',
      success: 'CD2 已接受', rejected: 'CD2 拒绝', uncertain: '结果待核查', failed: '提交失败',
      shared: '其他影片已提交', invalid: '磁链无效', released: '已解除保护', superseded: '旧资源'
    })[status] || status;

    const sourceResourceCheckFailed = computed(() => Number(sourceResources.check?.failures) > 0
      || ['network_error', 'invalid_page'].includes(sourceResources.check?.state));

    const sourceFreshness = computed(() => {
      const freshness = sourceResources.source_review?.source_freshness;
      if (['fresh', 'expired', 'missing', 'invalid_time'].includes(freshness?.status)) return freshness;
      const lastChecked = sourceResources.check?.last_checked_at || null;
      const checked = lastChecked ? Date.parse(lastChecked) : NaN;
      const age = Date.now() - checked;
      return {
        status: !lastChecked ? 'missing' : !Number.isFinite(checked) || age < -300000 ? 'invalid_time'
          : age > 86400000 ? 'expired' : 'unverified', last_checked_at: lastChecked,
        expires_at: Number.isFinite(checked) ? new Date(checked + 86400000).toISOString() : null, ttl_hours: 24
      };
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
        return { status: review.primary_presence, message: review.primary_presence_message };
      }
      return { status: 'unknown', message: '当前源页与原主链接的关系尚未核验，原入库版本保留。' };
    });

    const sourceSupplementDecisionLabel = decision => ({
      pending: '待审核', alternative: '同作版本 / 花絮', parts: '连续分段',
      collection: '合集', duplicate: '与原片重复', unrelated: '其他作品', deferred: '暂缓确认'
    })[decision] || '待审核';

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
      return {
        label: available ? (rejected ? '仅新增转存与重试受限' : '仅新增转存受限') : '仅补充重试受限',
        reason: review?.blocked_reason || (confirmation ? '请核对并确认当前新链接后再提交。' : '请先重新读取源站，核对当前链接后再提交。'),
        recheck: !confirmation
      };
    });

    const sourceSupplementWorkflow = computed(() => {
      const video = sourceResources.video;
      if (Number(video?.publication_review_count) > 0) return { kind: 'publication_review', message: '已有补充发布结果待核查，请查看发布记录。' };
      if (Number(video?.publication_pending_count) > 0 || Number(video?.publication_awaiting_emby_count) > 0)
        return { kind: 'publication_progress', message: '已有补充发布正在处理或等待入库核验，可查看发布进度。' };
      const supplements = sourceResources.supplements;
      if (!supplements?.batch) return null;
      if (supplements.batch.state === 'review' && sourceSupplementPendingCount.value)
        return { kind: 'review', message: '已有补充资源可继续核查与审核；源页有效期仅影响新的转存提交。' };
      if (supplements.batch.state === 'reviewed') {
        const eligible = supplements.resources?.some(item => ['success', 'uncertain'].includes(item.status)
          && ['alternative', 'parts'].includes(item.decision) && item.selected_paths?.length);
        return {
          kind: 'reviewed', message: eligible ? '已有补充资源已审核，可继续确认发布文件。'
            : '本批内容已审核，文件继续保留；可查看历史批次与发布记录。'
        };
      }
      return { kind: 'decided', message: '本批判断已齐，可继续确认审核与发布文件。' };
    });

    const keepSourcePrimary = async () => {
      const review = sourceResources.source_review;
      if (!sourceResources.show || sourceResources.loading || sourceResources.saving || !review?.can_keep_primary || !review.source_revision) return;
      const request = ++sourceResourceRequest;
      const code = sourceResources.video.code;
      sourceResources.saving = true; sourceResources.error = ''; sourceResources.notice = '';
      try {
        const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/source-decision', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ source_revision: review.source_revision, decision: 'keep_primary' })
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
        ctx.bumpWorkbenchRevision();
        ctx.fetchStats(); ctx.fetchVideos();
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
      Object.assign(sourceResources, { preview_member: 0, preview_path: '', preview_name: '', preview_error: '' });
    };

    const sourceSupplementCandidate = (memberId, path) => {
      const member = sourceResources.supplements?.resources?.find(item => String(item.id) === String(memberId));
      return member?.candidates?.find(candidate => candidate.path === path);
    };

    const sourceSupplementPreviewUrl = (memberId = sourceResources.preview_member, path = sourceResources.preview_path) => {
      const collectionReview = ctx.collectionReview;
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
      if (!same) Object.assign(sourceResources, {
        preview_member: member.id, preview_path: candidate.path,
        preview_name: candidate.name || candidate.path
      });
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

    const sourceResourceKey = (event) => {
      if (event.key === 'Escape') { event.stopPropagation(); closeSourceResources(); return; }
      if (event.key === 'Tab') trapResourceDialogFocus(event);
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
          sourceResources.supplementForms[item.id] = {
            decision: item.decision || 'pending', note: item.note || '',
            selected_paths: item.selected_paths?.length ? [...item.selected_paths] : (item.candidates?.length === 1 ? [item.candidates[0].path] : [])
          };
        }
      } catch (error) {
        if (request === sourceResourceRequest) sourceResources.error = error.message;
      } finally {
        if (request === sourceResourceRequest) sourceResources.loading = false;
      }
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
      const supplementPublication = ctx.getSupplementPublication();
      const collectionReview = ctx.collectionReview;
      if (supplementPublication.show && !supplementPublication.saving) ctx.closeSupplementPublication(false);
      clearPrimaryResourcePreview();
      if (collectionReview.show && collectionReview.review_scope === 'supplement') {
        ctx.bumpCollectionReviewRequest();
        ctx.clearCollectionPreview();
        collectionReview.show = false;
        collectionReview.saving = false;
      }
      clearSourceSupplementPreview();
      sourceResourceFocus = document.activeElement;
      sourceResourceRequest++;
      Object.assign(sourceResources, {
        show: true, loading: false, saving: false, video, resources: [], batch: null, check: null,
        source_review: null, confirm_source_change: false, supplements: null, supplementForms: {},
        error: '', notice: '', publication_retry_batch: 0, publication_member: 0
      });
      ctx.activeActionMenu.value = null;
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
      const supplementPayload = action === 'retry_supplements' ? { retry_rejected: true } : {};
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
          method: action === 'include' ? 'PATCH' : 'POST', headers: { 'Content-Type': 'application/json' },
          ...(action === 'include' ? { body: JSON.stringify({ included: !resource.included }) } : supplementAction && Object.keys(supplementPayload).length ? { body: JSON.stringify(supplementPayload) } : {})
        });
        const data = await res.json();
        if (request !== sourceResourceRequest) return;
        if (!res.ok || !data.success) throw new Error(data.detail || '操作失败');
        if (action === 'include') { sourceResources.resources = data.resources || []; sourceResources.batch = data.batch; }
        else {
          ctx.noteQueuedJob(data, action === 'refresh' ? 'refresh_source_resources' : (['supplements', 'retry_supplements'].includes(action) ? 'push_source_supplements' : 'push_source_resources'), { code });
          ctx.showToast(data.message, 'success');
        }
      } catch (error) {
        if (request === sourceResourceRequest) sourceResources.error = error.message;
      } finally {
        if (request === sourceResourceRequest) sourceResources.saving = false;
      }
    };

    const reviewSourceResources = () => {
      const video = { ...sourceResources.video, mdc_status: 'collection_review' };
      closeSourceResources();
      ctx.openCollectionReview(video);
    };

    const reviewSourceSupplement = async (item) => {
      const collectionReview = ctx.collectionReview;
      if (!sourceResources.show || sourceResources.loading || sourceResources.saving) return;
      const member = sourceResources.supplements?.resources?.find(candidate => candidate.id === item?.id);
      if (!member?.candidates?.length) { sourceResources.error = '尚未确认视频落盘，请先核查候选'; return; }
      const form = sourceResources.supplementForms[member.id] || member;
      clearPrimaryResourcePreview();
      clearSourceSupplementPreview();
      sourceResourceRequest++;
      ctx.bumpCollectionReviewRequest();
      const paths = new Set(member.candidates.map(candidate => candidate.path));
      const selected = (form.selected_paths || []).filter(path => paths.has(path));
      Object.assign(collectionReview, {
        show: true, loading: false, saving: false, review_scope: 'supplement',
        supplement_member_id: member.id, supplement_revision: sourceResources.supplements.revision,
        supplement_readonly: sourceResources.supplements.batch?.state !== 'review', supplement_note: form.note || '', error: '',
        code: sourceResources.video.code, title: sourceResources.video.title,
        source_folder: member.staging_folder || '', target_folder: '', collection_folder: '',
        candidates: member.candidates.map(candidate => ({ ...candidate })), candidate_count: member.candidates.length,
        duplicate_candidates: 0, resources: [], resources_ready: true, resource_warnings: [],
        selected_path: selected.length === 1 ? selected[0] : (member.candidates.length === 1 ? member.candidates[0].path : ''),
        selected_paths: selected.length ? selected : member.candidates.map(candidate => candidate.path),
        mode: form.decision === 'parts' ? 'multipart' : form.decision === 'collection' ? 'collection' : 'single',
        mode_touched: form.decision !== 'pending', preview_path: '', preview_name: '', preview_error: ''
      });
      sourceResources.show = false;
      await Vue.nextTick();
      document.getElementById('collection-review-dialog')?.focus();
    };

    const applySupplementSnapshot = (data, preserveCandidates = true) => {
      const previous = new Map((sourceResources.supplements?.resources || []).map(item => [item.id, item.candidates || []]));
      sourceResources.supplements = {
        ...data, resources: (data.resources || []).map(item => ({
          ...item,
          candidates: preserveCandidates ? previous.get(item.id) || item.candidates || [] : item.candidates || []
        }))
      };
      applySourceReview(data);
      if (data.source_check) sourceResources.check = data.source_check;
      for (const item of sourceResources.supplements.resources) {
        sourceResources.supplementForms[item.id] = {
          decision: item.decision || 'pending', note: item.note || '',
          selected_paths: [...(item.selected_paths || [])]
        };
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
          item.selected_paths.map(path => ({ member_id: item.id, path }))) : preferred ? [{ member_id: preferred.id, path: preferred.selected_paths[0] }] : [];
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
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision: snapshot.revision })
          });
          const data = await res.json();
          if (!current()) return;
          if (!res.ok || !data.success || data.batch?.id !== batchId || data.batch.state !== 'reviewed') throw new Error(data.detail || '尚未确认本批审核完成');
          applySupplementSnapshot(data);
          sourceResources.publication_retry_batch = 0;
          ctx.bumpWorkbenchRevision(); ctx.fetchNotifications(true); ctx.fetchVideos();
        }
        if (!selected.length) {
          sourceResources.notice = '本批内容审核已完成。重复、合集、其他作品和暂缓内容不进入补充发布，文件继续保留。';
          return;
        }
        if (sourceResources.supplements.batch.state !== 'reviewed') throw new Error('当前批次尚未完成审核，请刷新后核查');
        sourceResources.notice = '';
        sourceResources.saving = false;
        await ctx.openSupplementPublication(sourceResources.video, {
          batch_id: batchId, selected, layout,
          ...(layout === 'parts' ? { kind: 'merge_parts' } : {})
        });
      } catch (error) {
        if (current()) sourceResources.error = '内容判断已保存，尚未进入发布：' + (error.message || '请重试') + '。可点击“继续发布已审核文件”重试。';
      } finally {
        if (request === sourceResourceRequest) sourceResources.saving = false;
      }
    };

    const resolveSourceSupplementReview = async (action, continueToPublication = false) => {
      const collectionReview = ctx.collectionReview;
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
      const request = ctx.bumpCollectionReviewRequest();
      collectionReview.saving = true; collectionReview.error = '';
      try {
        const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/source-resources/supplements/' + encodeURIComponent(memberId), {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
            revision,
            decision: action === 'single' ? 'alternative' : action === 'multipart' ? 'parts' : 'collection',
            selected_paths: paths, note: collectionReview.supplement_note
          })
        });
        const data = await res.json();
        if (request !== ctx.getCollectionReviewRequest() || sourceRequest !== sourceResourceRequest || sourceResources.video?.code !== code) return;
        if (!res.ok || !data.success) throw new Error(data.detail || '补充内容判断保存失败');
        applySupplementSnapshot(data);
        sourceResources.notice = '';
        collectionReview.saving = false;
        ctx.closeCollectionReview();
        if (continueToPublication) {
          sourceResources.notice = '内容判断已保存。';
          await continueSourceSupplementPublication(memberId);
          return;
        }
        await inspectSourceSupplements();
        if (sourceResources.video?.code === code) ctx.showToast('已保存补充内容判断，文件保留在暂存区，原入库版本保留', 'success');
      } catch (error) {
        if (request === ctx.getCollectionReviewRequest() && sourceRequest === sourceResourceRequest) collectionReview.error = error.message;
      } finally {
        if (request === ctx.getCollectionReviewRequest()) collectionReview.saving = false;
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
          method: member ? 'PATCH' : 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(member ? { ...form, revision } : { revision })
        });
        const data = await res.json();
        if (request !== sourceResourceRequest) return;
        if (!res.ok || !data.success) throw new Error(data.detail || '补充资源确认失败');
        const candidates = new Map((sourceResources.supplements.resources || []).map(item => [item.id, item.candidates || []]));
        sourceResources.supplements = { ...data, resources: (data.resources || []).map(item => ({ ...item, candidates: candidates.get(item.id) || [] })) };
        applySourceReview(data);
        ctx.showToast(member ? '已记录内容判断，原影片保留' : '本批内容已确认，补充文件保留', 'success');
        ctx.bumpWorkbenchRevision();
        if (!member) {
          sourceResources.saving = false;
          closeSourceResources();
        }
        ctx.fetchNotifications(true);
        ctx.fetchVideos();
      } catch (error) {
        if (request === sourceResourceRequest) sourceResources.error = error.message;
      } finally {
        if (request === sourceResourceRequest) sourceResources.saving = false;
      }
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createSourceResourcesModule = createSourceResourcesModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
