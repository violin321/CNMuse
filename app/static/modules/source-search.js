/* Live Madouqu source search (actors & videos) and one-click import/subscribe module. */
(function initCNMuseSourceSearch(root) {
  'use strict';

  function createSourceSearchModule(ctx) {
    const { reactive } = Vue;

    const sourceActorSearch = reactive({
      show: false,
      loading: false,
      query: '',
      items: [],
      error: '',
      busyKey: '',
    });

    const sourceVideoSearch = reactive({
      show: false,
      loading: false,
      query: '',
      items: [],
      error: '',
      busyKey: '',
    });

    let actorReqId = 0;
    let actorController = null;
    let videoReqId = 0;
    let videoController = null;

    const makeAbortController = () => (typeof AbortController === 'function' ? new AbortController() : null);

    const searchSourceActors = async (rawQuery = null) => {
      const query = String(rawQuery === null || rawQuery === undefined ? (ctx.actorFilter?.q || '') : rawQuery).trim();
      if (!query) {
        ctx.showToast?.('请先输入艺人名再搜索原站', 'warning');
        return;
      }
      if (actorController) actorController.abort();
      actorController = makeAbortController();
      const reqId = ++actorReqId;
      sourceActorSearch.show = true;
      sourceActorSearch.loading = true;
      sourceActorSearch.query = query;
      sourceActorSearch.error = '';
      try {
        const res = await fetch(
          '/api/search/actors?q=' + encodeURIComponent(query) + '&limit=20',
          actorController ? { signal: actorController.signal } : undefined
        );
        if (reqId !== actorReqId) return;
        const data = await res.json();
        if (reqId !== actorReqId) return;
        if (!res.ok || data.success === false) {
          sourceActorSearch.items = [];
          sourceActorSearch.error = data.detail || data.error || ('原站查询失败 (HTTP ' + res.status + ')');
          return;
        }
        sourceActorSearch.items = Array.isArray(data.items) ? data.items : [];
      } catch (e) {
        if (reqId !== actorReqId || e?.name === 'AbortError') return;
        sourceActorSearch.items = [];
        sourceActorSearch.error = '原站查询异常: ' + (e?.message || e);
      } finally {
        if (reqId === actorReqId) sourceActorSearch.loading = false;
      }
    };

    const closeSourceActorSearch = () => {
      ++actorReqId;
      if (actorController) {
        actorController.abort();
        actorController = null;
      }
      sourceActorSearch.show = false;
      sourceActorSearch.loading = false;
      sourceActorSearch.error = '';
    };

    const importSourceActor = async (item, options = {}) => {
      if (!item || !item.tag_url || sourceActorSearch.busyKey) return;
      const subscribe = options.subscribe !== undefined ? Boolean(options.subscribe) : true;
      const startDate = options.start_date || 'today';
      const backfillHistory = Boolean(options.backfill_history);
      sourceActorSearch.busyKey = item.tag_url;
      try {
        const res = await fetch('/api/search/actors/import-subscribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            name: item.name || '',
            tag_url: item.tag_url,
            wordpress_tag_id: item.wordpress_tag_id ?? null,
            tag_slug: item.tag_slug || '',
            video_count: Number(item.video_count || 0),
            subscribe,
            start_date: startDate,
            backfill_history: backfillHistory,
          }),
        });
        const data = await res.json();
        if (!res.ok || data.success === false) {
          ctx.showToast?.(data.detail || data.error || '导入艺人失败', 'error');
          return;
        }
        item.exists_locally = true;
        item.is_subscribed = Boolean(data.is_subscribed);
        if (data.actor && data.actor.id) item.actor_id = data.actor.id;
        const displayName = data.name || item.name || '该艺人';
        if (subscribe) {
          const rangeHint = data.subscription_start_date ? '（起止 ' + data.subscription_start_date + '）' : '';
          ctx.showToast?.('已收录并关注 ' + displayName + rangeHint, 'success');
        } else {
          ctx.showToast?.('已收录艺人 ' + displayName, 'success');
        }
        ctx.onActorsMutated?.();
      } catch (e) {
        ctx.showToast?.('导入艺人异常: ' + (e?.message || e), 'error');
      } finally {
        sourceActorSearch.busyKey = '';
      }
    };

    const searchSourceVideos = async (rawQuery = null) => {
      const query = String(rawQuery === null || rawQuery === undefined ? (ctx.videoFilter?.q || '') : rawQuery).trim();
      if (!query) {
        ctx.showToast?.('请先输入番号或片名再搜索原站', 'warning');
        return;
      }
      if (videoController) videoController.abort();
      videoController = makeAbortController();
      const reqId = ++videoReqId;
      sourceVideoSearch.show = true;
      sourceVideoSearch.loading = true;
      sourceVideoSearch.query = query;
      sourceVideoSearch.error = '';
      try {
        const res = await fetch(
          '/api/search/videos?q=' + encodeURIComponent(query) + '&limit=20',
          videoController ? { signal: videoController.signal } : undefined
        );
        if (reqId !== videoReqId) return;
        const data = await res.json();
        if (reqId !== videoReqId) return;
        if (!res.ok || data.success === false) {
          sourceVideoSearch.items = [];
          sourceVideoSearch.error = data.detail || data.error || ('原站查询失败 (HTTP ' + res.status + ')');
          return;
        }
        sourceVideoSearch.items = Array.isArray(data.items) ? data.items : [];
      } catch (e) {
        if (reqId !== videoReqId || e?.name === 'AbortError') return;
        sourceVideoSearch.items = [];
        sourceVideoSearch.error = '原站查询异常: ' + (e?.message || e);
      } finally {
        if (reqId === videoReqId) sourceVideoSearch.loading = false;
      }
    };

    const closeSourceVideoSearch = () => {
      ++videoReqId;
      if (videoController) {
        videoController.abort();
        videoController = null;
      }
      sourceVideoSearch.show = false;
      sourceVideoSearch.loading = false;
      sourceVideoSearch.error = '';
    };

    const importSourceVideo = async (item, autoPush = false) => {
      if (!item || !item.detail_url || sourceVideoSearch.busyKey) return;
      sourceVideoSearch.busyKey = item.detail_url;
      try {
        const res = await fetch('/api/search/videos/import', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            detail_url: item.detail_url,
            auto_push: Boolean(autoPush),
          }),
        });
        const data = await res.json();
        if (!res.ok || data.success === false) {
          ctx.showToast?.(data.detail || data.error || '采集影片失败', 'error');
          return;
        }
        const v = data.video || {};
        item.in_local = true;
        if (v.code) item.code = v.code;
        item.in_emby = Boolean(v.in_emby);
        item.download_status = v.download_status || (data.pushed ? 'success' : (item.download_status || 'pending'));
        item.mdc_status = v.mdc_status || item.mdc_status || 'none';
        const label = v.code || item.code || item.title || '影片';
        if (autoPush && data.pushed) {
          ctx.showToast?.('已采集并推送 CD2 转存：' + label, 'success');
        } else if (autoPush && data.push_skipped_reason) {
          ctx.showToast?.('已采集入库（未推送：' + data.push_skipped_reason + '）', 'warning');
        } else {
          ctx.showToast?.('已采集入库：' + label, 'success');
        }
        ctx.onVideosMutated?.();
      } catch (e) {
        ctx.showToast?.('采集影片异常: ' + (e?.message || e), 'error');
      } finally {
        sourceVideoSearch.busyKey = '';
      }
    };

    const locateSourceVideoInLibrary = (item) => {
      if (!item || !item.code) return;
      closeSourceVideoSearch();
      ctx.locateVideoCode?.(item.code);
    };

    const disposeSourceSearch = () => {
      ++actorReqId;
      ++videoReqId;
      if (actorController) actorController.abort();
      if (videoController) videoController.abort();
      actorController = null;
      videoController = null;
    };

    return {
      sourceActorSearch,
      sourceVideoSearch,
      searchSourceActors,
      closeSourceActorSearch,
      importSourceActor,
      searchSourceVideos,
      closeSourceVideoSearch,
      importSourceVideo,
      locateSourceVideoInLibrary,
      disposeSourceSearch,
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createSourceSearchModule = createSourceSearchModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
