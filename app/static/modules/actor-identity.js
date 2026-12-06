/* Actor identity merge/detach review dialog module. */
(function initCNMuseActorIdentity(root) {
  'use strict';

  function createActorIdentityModule(ctx) {
    const { ref, reactive, computed, watch } = Vue;
    const actorIdentity = reactive({
      show: false, loading: false, saving: false, searching: false,
      actor: null, query: '', candidates: [], searched: false, target: null, primary: 'current',
      preview: null, detachSource: null, error: ''
    });
    const actorIdentityDialogRef = ref(null);
    let actorIdentityRequest = 0;
    let actorIdentitySearchRequest = 0;
    let actorIdentitySearchController = null;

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
      Object.assign(actorIdentity, {
        searching: false, searched: false, candidates: [], target: null,
        preview: null, detachSource: null, error: ''
      });
    };

    const closeActorIdentity = (force = false) => {
      if (force !== true && actorIdentity.saving) return;
      ++actorIdentityRequest;
      resetActorIdentitySearch();
      Object.assign(actorIdentity, { show: false, loading: false, saving: false, actor: null });
    };

    const readActorIdentity = async () => {
      const id = ctx.actorProfile.id;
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
        if (request !== actorIdentityRequest || !actorIdentity.show || id !== ctx.actorProfile.id) return;
        actorIdentity.actor = data.actor;
      } catch (error) {
        if (request === actorIdentityRequest && actorIdentity.show) actorIdentity.error = error.message || '无法读取演员身份';
      } finally {
        if (request === actorIdentityRequest) actorIdentity.loading = false;
      }
    };

    const openActorIdentity = async () => {
      if (!ctx.actorProfile.data?.actor || actorIdentity.saving) return;
      closeActorIdentity(true);
      Object.assign(actorIdentity, { show: true, actor: ctx.actorProfile.data.actor, query: '', primary: 'current' });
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
          if (!grouped.has(id)) grouped.set(id, {
            ...candidate, id, canonical_actor_id: id,
            matched_name: candidate.name, name: candidate.canonical_name || candidate.name
          });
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
        const res = await fetch('/api/actors/' + ids.source + '/identity/preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target_actor_id: ids.target })
        });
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
      const profileId = ctx.actorProfile.id;
      const detached = actorIdentity.detachSource;
      const ids = actorIdentityMergeIds.value;
      const id = detached ? Number(detached.id) : ids.source;
      const payload = detached ? { review_revision: actorIdentity.actor.identity_revision }
        : { target_actor_id: ids.target, review_revision: actorIdentity.preview.review_revision };
      actorIdentity.saving = true;
      actorIdentity.error = '';
      try {
        const res = await fetch('/api/actors/' + id + '/identity/' + (detached ? 'detach' : 'merge'), {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok || !data.success || !data.actor) {
          if (res.status === 409 && request === actorIdentityRequest) {
            actorIdentity.preview = null;
            actorIdentity.detachSource = null;
            actorIdentity.actor = null;
          }
          throw new Error(res.status === 409 ? '演员资料或订阅已变化，请重新读取身份并预览后确认' : data.detail || '保存演员身份失败');
        }
        ctx.bumpWorkbenchRevision();
        await ctx.refreshAfterIdentityChange();
        if (request !== actorIdentityRequest || !actorIdentity.show || profileId !== ctx.actorProfile.id) return;
        const actor = data.actor;
        closeActorIdentity(true);
        ctx.openActorProfile(actor);
        ctx.showToast(detached ? '已解除关联；来源、订阅和作品进度已保留' : '已设为同一演员；已保留各来源与同步进度', 'success');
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
      const appRoot = document.getElementById('app');
      const wasInert = appRoot?.inert;
      const overflow = document.body.style.overflow;
      document.body.style.overflow = 'hidden';
      if (appRoot) appRoot.inert = true;
      actorIdentityDialogRef.value?.focus({ preventScroll: true });
      releaseActorIdentityDialog = () => {
        document.body.style.overflow = overflow;
        if (appRoot) appRoot.inert = wasInert;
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

    const disposeActorIdentity = () => {
      closeActorIdentity(true);
      releaseActorIdentityDialog();
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createActorIdentityModule = createActorIdentityModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
