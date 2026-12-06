/* Supplement formal publication plan, file selection, ordering, preview, and confirmation module. */
(function initCNMuseSupplementPublication(root) {
  'use strict';

  function createSupplementPublicationModule(ctx) {
    const { reactive, computed } = Vue;

    const supplementPublication = reactive({
      show: false, loading: false, saving: false, video: null,
      batches: [], batch_id: 0, supplements: null, publications: [], selected: [], kind: 'supplement',
      primary_files: { candidates: [], error: '' }, incorporated_files: [],
      layout: 'single', plan: null, confirmed: false, error: '', review_seed: null, notice: '',
      preview_member: 0, preview_path: '', preview_name: '', preview_error: ''
    });
    let supplementPublicationRequest = 0;
    let supplementPublicationController = null;
    let supplementPublicationFocus = null;

    const supplementPublicationStateLabel = state => ({
      draft: '待确认发布', queued: '发布排队中',
      publishing: '正在发布文件', files_published: '文件已发布，等待 Emby 核验',
      library_confirmed: 'Emby 已确认入库', needs_review: '结果待核查'
    })[state] || state;

    const supplementPublicationKind = publication => publication?.manifest?.operation === 'merge_parts' || publication?.operation === 'merge_parts'
      ? 'merge_parts' : typeof publication === 'string' ? publication : publication?.kind;

    const supplementPublicationKindLabel = publication => ({
      supplement: '另存补充版本', replace: '替换原版',
      merge_parts: '原片与补充合并分段'
    })[supplementPublicationKind(publication)] || '补充发布';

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
      }).map(candidate => ({ ...candidate, primary_id: candidate.id, key: supplementPublicationFileKey({ primary_id: candidate.id }) }));
    });

    const supplementPublicationCandidate = ref => ref?.primary_id
      ? (ref.member_id === undefined && ref.path === undefined
        ? supplementPublicationPrimaryCandidates.value.find(candidate => candidate.primary_id === ref.primary_id) : null)
      : supplementPublicationCandidates.value.find(candidate => candidate.member_id === ref?.member_id && candidate.path === ref?.path);

    const supplementPublicationRef = candidate => candidate.primary_id ? { primary_id: candidate.primary_id }
      : { member_id: candidate.member_id, path: candidate.path };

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

    const supplementPublicationCanConfirm = plan => (plan?.state === 'draft' && supplementPublicationPlanCurrent(plan))
      || plan?.state === 'needs_review' || (plan?.state === 'queued' && !plan.job_id);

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
      Object.assign(supplementPublication, { preview_member: 0, preview_path: '', preview_name: '', preview_error: '' });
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
      if (!same) Object.assign(supplementPublication, {
        preview_member: actual.member_id,
        preview_path: actual.path, preview_name: actual.name || actual.path
      });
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
      ctx.clearPrimaryResourcePreview(); clearSupplementPublicationPlayer();
      supplementPublication.show = false;
      if (returnToSource && ctx.sourceResources.video?.code === supplementPublication.video?.code) {
        ctx.sourceResources.show = true;
        Vue.nextTick().then(() => document.getElementById('source-resources-dialog')?.focus());
      } else supplementPublicationFocus?.focus();
    };

    const supplementPublicationDialogKey = event => {
      if (event.key === 'Escape') { event.stopPropagation(); closeSupplementPublication(); return; }
      if (event.key === 'Tab') ctx.trapResourceDialogFocus(event);
    };

    const loadSupplementPublications = async (batchId = supplementPublication.batch_id) => {
      const form = supplementPublication;
      if (!form.show || !form.video?.code || form.saving) return;
      supplementPublicationController?.abort();
      const controller = new AbortController(); supplementPublicationController = controller;
      const request = ++supplementPublicationRequest, code = form.video.code;
      ctx.clearPrimaryResourcePreview(); clearSupplementPublicationPlayer(); invalidateSupplementPublicationPlan();
      form.loading = true; form.selected = []; form.notice = ''; form.batch_id = Number(batchId) || 0;
      form.primary_files = { candidates: [], error: '' }; form.incorporated_files = [];
      if (form.review_seed && form.review_seed.batch_id !== form.batch_id) form.review_seed = null;
      try {
        const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications'
          + (batchId ? '?batch_id=' + encodeURIComponent(batchId) : ''), { signal: controller.signal });
        const data = await res.json();
        if (request !== supplementPublicationRequest || !form.show || form.video?.code !== code) return;
        if (!res.ok || !data.success) throw new Error(data.detail || '补充发布记录读取失败');
        if (batchId && data.supplements?.batch?.id !== Number(batchId)) throw new Error('发布批次已变化，请重新核查');
        form.batches = data.batches || []; form.supplements = data.supplements || null;
        form.primary_files = data.primary_files || { candidates: [], error: '' };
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

    const openSupplementPublication = async (video = ctx.sourceResources.video, reviewSeed = null, requestedBatchId = 0) => {
      if (!video?.code || supplementPublication.saving || ctx.sourceResources.loading || ctx.sourceResources.saving) return;
      supplementPublicationFocus = document.activeElement;
      supplementPublicationController?.abort(); supplementPublicationRequest++;
      ctx.bumpSourceResourceRequest(); ctx.clearSourceSupplementPreview(); ctx.clearPrimaryResourcePreview();
      ctx.sourceResources.show = false;
      Object.assign(supplementPublication, {
        show: true, loading: false, saving: false, video: { ...video },
        batches: [], batch_id: requestedBatchId || reviewSeed?.batch_id || 0, supplements: null, publications: [], selected: [], kind: 'supplement',
        primary_files: { candidates: [], error: '' }, incorporated_files: [],
        layout: 'single', plan: null, confirmed: false, error: '', review_seed: reviewSeed, notice: ''
      });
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
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            batch_id: form.supplements.batch.id, revision: form.supplements.revision,
            selected: form.selected.map(supplementPublicationRef), kind: form.kind, layout: form.layout
          })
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
      ctx.clearPrimaryResourcePreview(); clearSupplementPublicationPlayer();
      if (publication.batch_id !== form.batch_id) await loadSupplementPublications(publication.batch_id);
      if (!form.show || form.video?.code !== code || publication.batch_id !== form.batch_id || form.error) return;
      form.kind = supplementPublicationKind(publication); form.layout = publication.layout;
      form.selected = (publication.manifest?.selection || []).map(supplementPublicationRef);
      form.plan = publication; form.confirmed = false; form.error = '';
    };

    const startNewSupplementPublicationPlan = async () => {
      const form = supplementPublication;
      if (!supplementPublicationCanStartNewPlan.value || !form.show || !form.video?.code) return;
      form.review_seed = {
        batch_id: form.batch_id, selected: form.selected.map(supplementPublicationRef),
        kind: form.kind, layout: form.layout, new_plan: true
      };
      await loadSupplementPublications(form.batch_id);
    };

    const confirmSupplementPublication = async () => {
      const form = supplementPublication, plan = form.plan;
      if (form.loading || form.saving || !form.confirmed || !supplementPublicationCanConfirm(plan)) return;
      const request = ++supplementPublicationRequest, code = form.video.code;
      form.saving = true; form.error = '';
      try {
        const res = await fetch('/api/videos/' + encodeURIComponent(code) + '/supplement-publications/' + encodeURIComponent(plan.id) + (plan.state === 'needs_review' ? '/resume' : '/confirm'), {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision: plan.revision, confirmed: true })
        });
        const data = await res.json();
        if (request !== supplementPublicationRequest || !form.show || form.video?.code !== code) return;
        if (!res.ok || !data.success || data.queued !== true || !Number.isInteger(data.job_id) || data.job_id <= 0) throw new Error(data.detail || '未取得发布队列回执，请刷新记录后核查');
        ctx.noteQueuedJob(data, 'publish_supplement', { code });
        ctx.showToast('已排队正式发布；文件发布与 Emby 入库将分别核验', 'success');
        form.saving = false; closeSupplementPublication(false);
        ctx.refreshAfterPublicationConfirm();
      } catch (error) {
        if (request === supplementPublicationRequest) form.error = error.message || '发布未排队，请核查后重试';
      } finally { if (request === supplementPublicationRequest) form.saving = false; }
    };

    const disposeSupplementPublication = () => {
      supplementPublicationRequest++;
      supplementPublicationController?.abort();
      clearSupplementPublicationPlayer();
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createSupplementPublicationModule = createSupplementPublicationModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
