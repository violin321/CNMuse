/* Activity log console module (incremental cursor polling, filters, highlight, copy, clear). */
(function initCNMuseLogs(root) {
  'use strict';

  function createLogsModule(ctx) {
    const { ref, computed } = Vue;
    const logs = ref([]);
    const includeLegacyLogs = ref(false);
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
      ctx.copyText(textData);
      ctx.showToast('全部日志已复制到剪贴板', 'success');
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
      } catch (e) {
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
        ctx.showToast('日志已清空', 'info');
      } catch (e) {
        ctx.showToast('清空异常: ' + e, 'error');
      }
    };

    const disposeLogs = () => {
      ++logRequestId;
      logAbortController?.abort();
    };

    return {
      logs,
      includeLegacyLogs,
      logQuery,
      logModuleFilter,
      logLevelFilter,
      filteredLogs,
      formatLogMessage,
      copyAllLogs,
      fetchLogs,
      clearLogs,
      disposeLogs,
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createLogsModule = createLogsModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
