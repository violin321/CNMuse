/* CD2 offline download tasks module (filter, search, selection, batch release/delete, retry). */
(function initCNMuseTasks(root) {
  'use strict';

  function createTasksModule(ctx) {
    const { ref, reactive, computed } = Vue;
    const tasks = ref([]);
    const taskTotal = ref(0);
    const taskLoading = ref(false);
    const taskError = ref('');
    const taskActors = ref([]);
    const taskFilter = reactive({ q: '', status: 'all', actor: '', page: 1, limit: 50 });
    const selectedTaskIds = reactive(new Set());
    const taskActorMenuOpen = ref(false);
    const taskActorMenuRef = ref(null);
    const selectedTaskCount = computed(() => selectedTaskIds.size);
    const selectedTaskRows = computed(() => tasks.value.filter(task => selectedTaskIds.has(task.id)));
    const selectedProtectedTaskCount = computed(() => selectedTaskRows.value.filter(task =>
      ['pending', 'queued', 'running', 'success'].includes(task.status)
    ).length);
    const allVisibleTasksSelected = computed(() =>
      tasks.value.length > 0 && tasks.value.every(task => selectedTaskIds.has(task.id))
    );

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
      } catch (e) {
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
      } catch (e) {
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
        ctx.showToast(data.message || '已批量解除本地保护', 'success');
        await fetchTasks(taskFilter.page);
        await fetchTaskActors();
        ctx.fetchStats();
      } catch (e) {
        ctx.showToast('批量解除失败: ' + e.message, 'error');
      }
    };

    const batchDeleteTasks = async () => {
      if (taskLoading.value || taskError.value) return;
      const ids = [...selectedTaskIds];
      if (!ids.length) return;
      if (selectedProtectedTaskCount.value > 0) {
        ctx.showToast('所选任务含仍受保护的提交记录，请先解除本地保护', 'warning');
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
        ctx.showToast(data.message || '已批量删除本地任务记录', 'success');
        await fetchTasks(Math.min(taskFilter.page, Math.max(1, Math.ceil((taskTotal.value - ids.length) / taskFilter.limit))));
        await fetchTaskActors();
      } catch (e) {
        ctx.showToast('批量删除失败: ' + e.message, 'error');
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
        ctx.showToast(data.message || '已解除本地重复保护，可重新提交', 'success');
        fetchTasks();
        ctx.fetchStats();
        if (ctx.getCurrentTab() === 'videos') ctx.fetchVideos();
      } catch (e) {
        ctx.showToast('解除失败: ' + e.message, 'error');
      }
    };

    const retryTask = async (taskId) => {
      try {
        const res = await fetch('/api/tasks/' + taskId + '/retry', { method: 'POST' });
        const data = await res.json();
        const outcome = ctx.transferOutcome(data, data.success ? '已重新转存任务' : '重试失败');
        ctx.showToast(outcome.message, outcome.type);
        fetchTasks();
      } catch (e) {
        ctx.showToast('重试异常: ' + e, 'error');
      }
    };

    const disposeTasks = () => {
      clearTimeout(taskTimer);
      ++taskRequestId;
      taskAbortController?.abort();
    };

    return {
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
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createTasksModule = createTasksModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
