/* In-app notifications module (state, polling, filters, mark-read, delete, focus trap). */
(function initCNMuseNotifications(root) {
  'use strict';

  function createNotificationsModule(ctx) {
    const { reactive } = Vue;
    const { formatDeliveryBadge } = root.CNMuseModules.helpers;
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
      { value: 'all', label: '全部消息' }, { value: 'success', label: '成功' },
      { value: 'warning', label: '待处理' }, { value: 'error', label: '错误' }, { value: 'info', label: '其他' }
    ];
    const notificationLevelLabel = (level) => ({ success: '成功', warning: '待处理', error: '错误', info: '消息' })[level] || '消息';

    const fetchNotifications = async (force = false, afterMutation = false) => {
      if (ctx.isDisposed() || (notifications.saving && !afterMutation) || (!force && (notifications.loading || Date.now() - notificationLastFetch < 30000))) return;
      notificationAbortController?.abort();
      const request = ++notificationRequest;
      const controller = new AbortController();
      notificationAbortController = controller;
      notifications.loading = true;
      try {
        const params = new URLSearchParams({
          unread_only: String(notifications.unread_only), level: notifications.level,
          page: String(notifications.page), limit: String(notifications.limit)
        });
        const response = await fetch('/api/notifications?' + params, { signal: controller.signal });
        const data = await response.json();
        if (request !== notificationRequest || ctx.isDisposed()) return false;
        if (!response.ok || !data.success) throw new Error(data.detail || '通知读取失败');
        const lastPage = Math.max(1, Math.ceil((data.total || 0) / notifications.limit));
        if (notifications.page > lastPage) {
          notifications.page = lastPage;
          return await fetchNotifications(true, afterMutation);
        }
        if (notificationSeenId !== null && data.latest_id > notificationSeenId && data.unread_count > 0 && !document.hidden) {
          ctx.showToast('收到新消息，可在顶部通知中查看', 'info');
        }
        notificationSeenId = Math.max(notificationSeenId || 0, data.latest_id || 0);
        Object.assign(notifications, {
          items: data.items || [], total: data.total || 0,
          total_count: data.total_count || 0, read_count: data.read_count || 0,
          unread_count: data.unread_count || 0, latest_id: data.latest_id || 0, has_more: !!data.has_more,
          loaded: true, error: ''
        });
        notificationLastFetch = Date.now();
        return true;
      } catch (error) {
        if (request === notificationRequest && !ctx.isDisposed() && error.name !== 'AbortError') notifications.error = '暂时无法读取通知，请重试';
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
      ctx.themeMenuOpen.value = false;
      ctx.versionMenuOpen.value = false;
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
        const response = await fetch('/api/notifications/read', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(item ? { ids: [item.id] } : { through_id: notifications.latest_id })
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.detail || '已读状态保存失败');
        if (ctx.isDisposed()) return;
        if (!item || (notifications.unread_only && notifications.items.length === 1)) notifications.page = 1;
        await fetchNotifications(true, true);
      } catch (error) {
        if (!ctx.isDisposed()) notifications.error = '已读状态保存失败，请重试';
        return;
      } finally { notifications.saving = false; }
    };

    const deleteNotifications = async (scope, item = null) => {
      if (ctx.isDisposed() || notifications.saving || !notifications.loaded) return;
      if (!['single', 'read', 'all'].includes(scope)) return;
      if (scope === 'single' && !Number.isSafeInteger(item?.id)) return;
      if (scope === 'read' && !notifications.read_count) return;
      if (scope === 'all' && !notifications.total_count) return;
      const payload = scope === 'single' ? { scope, id: item.id } : { scope, through_id: notifications.latest_id };
      if (scope === 'all' && !window.confirm('确定清空截至本次刷新时已存在的全部通知吗？\n覆盖所有类型及全部分页，包括未读通知。\n之后新到达的通知会保留；影片、任务和日志不会受影响。')) return;
      notificationAbortController?.abort();
      ++notificationRequest;
      notifications.loading = false;
      notifications.saving = true;
      notifications.error = '';
      notifications.notice = '';
      try {
        const response = await fetch('/api/notifications/delete', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.detail || '通知删除失败');
        const deletedCount = Math.max(0, Number(data.deleted_count) || 0);
        if (ctx.isDisposed()) return;
        const refreshed = await fetchNotifications(true, true);
        if (ctx.isDisposed()) return;
        notifications.notice = deletedCount ? '已删除 ' + deletedCount + ' 条通知' : '没有需要删除的通知';
        if (refreshed === false) notifications.error = '删除已完成，但暂时无法刷新通知，请重试';
      } catch (error) {
        if (!ctx.isDisposed()) notifications.error = '暂时无法确认删除结果，列表暂时保留；请刷新核对后重试';
        return;
      } finally { notifications.saving = false; }
    };

    const openNotificationTarget = (item) => {
      closeNotifications(false);
      if (item.video_code) {
        ctx.openWorkbench({ code: item.video_code });
      } else if (item.job_id) {
        ctx.setTab('logs');
        ctx.fetchJobs();
        ctx.fetchLogs();
      } else {
        ctx.setTab('logs');
        ctx.fetchLogs();
      }
    };

    const retryNotificationDelivery = async (delivery) => {
      if (ctx.isDisposed() || notifications.saving || !Number.isSafeInteger(delivery?.id)) return false;
      notifications.saving = true;
      notifications.error = '';
      notifications.notice = '';
      try {
        const response = await fetch(`/api/notifications/deliveries/${delivery.id}/retry`, {
          method: 'POST',
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.detail || data.error || '重发失败');
        if (ctx.isDisposed()) return false;
        await fetchNotifications(true, true);
        notifications.notice = '已加入重发队列，正在重新投递';
        return true;
      } catch (error) {
        if (!ctx.isDisposed()) notifications.error = error.message || '通知重发失败，请稍后重试';
        return false;
      } finally {
        notifications.saving = false;
      }
    };

    const disposeNotifications = () => {
      closeNotifications(false);
      ++notificationRequest;
      notificationAbortController?.abort();
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createNotificationsModule = createNotificationsModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
