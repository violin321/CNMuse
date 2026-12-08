/* System settings, account credentials, network probe, service checks (CD2/MDC/Emby/MCP/Notify). */
(function initCNMuseSettings(root) {
  'use strict';

  function createSettingsModule(ctx) {
    const { ref, reactive, computed } = Vue;
    const {
      cd2AuthList,
      webhookChannelList,
      notificationEventGroups,
      normalizeNotificationChannels,
      serializeNotificationChannels,
    } = root.CNMuseModules.helpers;

    const settings = ref({});
    const settingsLoaded = ref(false);
    const settingsLoading = ref(false);
    const networkTest = reactive({ testing: false, result: null });
    const mcpInfo = ref(null);
    const mcpLoading = ref(false);
    const mcpClientTab = ref('codex');
    const showMcpDoc = ref(false);
    const mcpTestStatus = reactive({ testing: false, message: '', success: null });
    const accountInfo = ref({ username: '', credential_source: 'environment' });
    const accountForm = reactive({
      new_username: '',
      current_password: '',
      new_password: '',
      confirm_password: ''
    });
    const accountSaving = ref(false);
    const embyStatus = reactive({ testing: false, syncing: false });

    const cd2AuthMenuOpen = ref(false);
    const cd2AuthMenuRef = ref(null);
    const currentCd2AuthMeta = computed(() => {
      return cd2AuthList.find(a => a.value === (settings.value ? settings.value.cd2_auth_type : '')) || cd2AuthList[0];
    });
    const selectCd2AuthType = (val) => {
      if (settings.value) settings.value.cd2_auth_type = val;
      cd2AuthMenuOpen.value = false;
    };

    const webhookMenuOpen = ref(false);
    const webhookMenuRef = ref(null);
    const notificationChannels = reactive(normalizeNotificationChannels({}));
    const expandedNotificationChannels = reactive({ telegram: true });
    const testingNotificationChannel = ref('');

    const syncNotificationChannelsFromSettings = (data) => {
      const normalized = normalizeNotificationChannels(data || {});
      for (const ch of webhookChannelList) {
        notificationChannels[ch.value] = {
          enabled: !!normalized[ch.value]?.enabled,
          events: [...(normalized[ch.value]?.events || [])],
        };
        if (normalized[ch.value]?.enabled) {
          expandedNotificationChannels[ch.value] = true;
        }
      }
    };

    const toggleNotificationChannel = (channel, forceValue = null) => {
      if (!notificationChannels[channel]) return;
      const next = forceValue === null ? !notificationChannels[channel].enabled : Boolean(forceValue);
      notificationChannels[channel].enabled = next;
      if (next) expandedNotificationChannels[channel] = true;
    };

    const toggleChannelEventGroup = (channel, groupKey) => {
      const entry = notificationChannels[channel];
      if (!entry) return;
      const idx = entry.events.indexOf(groupKey);
      if (idx === -1) entry.events.push(groupKey);
      else entry.events.splice(idx, 1);
    };

    const toggleChannelExpand = (channel) => {
      expandedNotificationChannels[channel] = !expandedNotificationChannels[channel];
    };

    const enabledNotificationChannelsSummary = computed(() => {
      const active = webhookChannelList
        .filter((ch) => notificationChannels[ch.value]?.enabled)
        .map((ch) => ch.shortLabel || ch.label);
      if (!active.length) return '尚未启用外部推送（仅保留站内通知）';
      return `已启用 ${active.length} 个通道：${active.join('、')}`;
    });

    const currentWebhookMeta = computed(() => {
      return webhookChannelList.find(c => c.value === (settings.value ? settings.value.webhook_type : '')) || webhookChannelList[0];
    });
    const selectWebhookType = (val) => {
      if (settings.value) settings.value.webhook_type = val;
      webhookMenuOpen.value = false;
    };

    const webhookUrl = computed(() => {
      return (typeof window !== 'undefined' ? window.location.origin : '') + '/api/webhook/mdcng';
    });

    const mdcSuggestedWatchDir = computed(() => {
      const folder = (settings.value?.cd2_dest_folder || '').trim();
      if (!folder) return '/115open/媒体库';
      const braceIdx = folder.indexOf('{');
      let base = braceIdx !== -1 ? folder.substring(0, braceIdx) : folder;
      base = base.replace(/\/+$/, '');
      return base || '/115open/媒体库/madouni';
    });

    const mdcSuggestedKeyword = computed(() => {
      const dir = mdcSuggestedWatchDir.value;
      const parts = dir.split('/').filter(Boolean);
      return parts.length > 0 ? parts[parts.length - 1] : 'madouni';
    });

    const collectionFolderPreview = computed(() => {
      const template = (settings.value?.cd2_collection_folder || '').trim();
      if (!template) return '尚未设置合集归档目录';
      return template
        .replaceAll('{actor}', '示例艺人')
        .replaceAll('{code}', 'xb0000')
        .replaceAll('{title}', '示例合集');
    });

    const cd2DestFolderPreview = computed(() => {
      const template = (settings.value?.cd2_dest_folder || '').trim();
      if (!template) return '';
      return template
        .replaceAll('{actor}', '示例艺人')
        .replaceAll('{code}', 'MD-0001')
        .replaceAll('{title}', '示例作品');
    });

    const cd2StagingFolderPreview = computed(() => {
      const template = (settings.value?.cd2_staging_folder || '').trim();
      if (!template) return '';
      return template
        .replaceAll('{actor}', '示例艺人')
        .replaceAll('{code}', 'MD-0001')
        .replaceAll('{title}', '示例作品');
    });

    const normalizeTemplateRoot = (tpl) => {
      const raw = (tpl || '').trim().replace(/\\/g, '/');
      if (!raw) return '';
      const beforeVar = raw.split('{')[0].replace(/\/+$/, '');
      return beforeVar || '/';
    };

    const cd2StagingWarnings = computed(() => {
      const staging = (settings.value?.cd2_staging_folder || '').trim();
      if (!staging) return [];
      const warnings = [];
      if (!staging.includes('{code}')) {
        warnings.push('暂存路径模板须包含 {code}，否则多部作品容易混在同一目录下。');
      }
      const dest = (settings.value?.cd2_dest_folder || '').trim();
      if (dest) {
        const sRoot = normalizeTemplateRoot(staging).toLowerCase();
        const dRoot = normalizeTemplateRoot(dest).toLowerCase();
        if (sRoot && dRoot && (sRoot === dRoot || sRoot.startsWith(dRoot + '/') || dRoot.startsWith(sRoot + '/'))) {
          warnings.push('暂存路径与目标路径存在重叠或包含关系，可能导致 MDC-NG 提前刮削未完成的文件；请放到监控目录之外的同盘目录。');
        }
      }
      return warnings;
    });

    const isLoopbackUrl = (raw) => {
      const val = (raw || '').trim();
      if (!val) return false;
      try {
        const parsed = new URL(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(val) ? val : 'http://' + val);
        const host = (parsed.hostname || '').toLowerCase();
        return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]';
      } catch (_) {
        return /(^|\/\/)(localhost|127\.0\.0\.1|\[::1\])(?::|\/|$)/i.test(val);
      }
    };

    const partSuffixPreview = computed(() => {
      const template = (settings.value?.mdcng_part_suffix_template || '-cd{part}').trim();
      return template.replaceAll('{part}', '1').replaceAll('{part_letter}', 'A');
    });

    const fetchMcpInfo = async () => {
      if (mcpLoading.value) return;
      mcpLoading.value = true;
      try {
        const res = await fetch('/api/mcp/info');
        if (!res.ok) return;
        mcpInfo.value = await res.json();
      } catch (e) {
        console.error('读取 MCP 配置失败', e);
      } finally {
        mcpLoading.value = false;
      }
    };

    const fetchSettings = async () => {
      if (settingsLoading.value) return false;
      settingsLoading.value = true;
      try {
        const res = await fetch('/api/settings');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        settings.value = await res.json();
        syncNotificationChannelsFromSettings(settings.value);
        settingsLoaded.value = true;
        fetchMcpInfo();
        return true;
      } catch (e) {
        console.error(e);
        return false;
      } finally {
        settingsLoading.value = false;
      }
    };

    const fetchVersion = async () => {
      try {
        const res = await fetch('/api/version');
        if (!res.ok) return;
        Object.assign(ctx.versionInfo, await res.json());
      } catch (e) {
        console.error('读取版本信息失败', e);
      }
    };

    const fetchAccount = async () => {
      try {
        const res = await fetch('/api/account');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        accountInfo.value = data;
        accountForm.new_username = data.username || '';
        return true;
      } catch (e) {
        console.error(e);
        return false;
      }
    };

    const updateAccountCredentials = async () => {
      if (accountForm.new_password !== accountForm.confirm_password) {
        ctx.showToast('两次输入的新密码不一致', 'error');
        return;
      }
      if ((accountForm.new_password || '').length < 16) {
        ctx.showToast('新密码至少需要 16 个字符', 'error');
        return;
      }
      accountSaving.value = true;
      try {
        const res = await fetch('/api/account/credentials', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(accountForm)
        });
        const data = await res.json();
        if (!res.ok || !data.success) {
          ctx.showToast(data.detail || data.error || '登录信息更新失败', 'error');
          return;
        }
        accountForm.current_password = '';
        accountForm.new_password = '';
        accountForm.confirm_password = '';
        ctx.showToast(data.message || '登录信息已更新', 'success');
        setTimeout(() => window.location.replace('/login?changed=1'), 500);
      } catch (e) {
        ctx.showToast('登录信息更新失败: ' + e, 'error');
      } finally {
        accountSaving.value = false;
      }
    };

    const saveSettings = async (silent = false) => {
      if (!settingsLoaded.value || settingsLoading.value) return false;
      try {
        const payload = { ...settings.value };
        payload.notification_channels_json = serializeNotificationChannels(notificationChannels);
        delete payload.notification_channels;
        const res = await fetch('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ settings: payload })
        });
        const data = await res.json();
        if (data.success) {
          settings.value = data.settings;
          syncNotificationChannelsFromSettings(data.settings);
          if (!silent) ctx.showToast('系统配置已成功保存', 'success');
          ctx.fetchStats();
          return true;
        }
        ctx.showToast('保存失败: ' + (data.detail || data.error || '服务拒绝保存'), 'error');
      } catch (e) {
        ctx.showToast('保存失败: ' + e, 'error');
      }
      return false;
    };

    const testNetwork = async (direct = false) => {
      if (networkTest.testing || !settingsLoaded.value) return;
      networkTest.testing = true;
      networkTest.result = null;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 65000);
      try {
        const res = await fetch('/api/settings/test-network', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          signal: controller.signal,
          body: JSON.stringify({
            base_url: settings.value.base_url,
            proxy: settings.value.proxy,
            direct
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || '连接测试失败');
        networkTest.result = data;
      } catch (e) {
        networkTest.result = {
          success: false,
          error: e.name === 'AbortError'
            ? '测试超时；检查服务器出口或代理可达性后重试'
            : (e.message || '无法连接 CNMuse，请重试')
        };
      } finally {
        clearTimeout(timeout);
        networkTest.testing = false;
      }
    };

    const clearNetworkProxy = () => {
      settings.value.proxy = null;
      networkTest.result = null;
    };

    const normalizeSourceUrls = async () => {
      try {
        const res = await fetch('/api/source-urls/normalize', { method: 'POST' });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.detail || data.error || '规范化失败');
        ctx.showToast(data.message || '历史来源链接已规范化', 'success');
        ctx.refreshCatalog();
      } catch (e) {
        ctx.showToast('规范化失败: ' + e.message, 'error');
      }
    };

    const testMcp = async () => {
      mcpTestStatus.testing = true;
      mcpTestStatus.message = '';
      mcpTestStatus.success = null;
      try {
        const res = await fetch('/api/mcp/test', { method: 'POST' });
        const data = await res.json();
        mcpTestStatus.success = !!data.success;
        mcpTestStatus.message = data.message || (data.success ? '检测通过' : '检测未通过');
        ctx.showToast(mcpTestStatus.message, data.success ? 'success' : 'error');
        await fetchMcpInfo();
      } catch (e) {
        mcpTestStatus.success = false;
        mcpTestStatus.message = '测试异常: ' + e;
        ctx.showToast(mcpTestStatus.message, 'error');
      } finally {
        mcpTestStatus.testing = false;
      }
    };

    const testCD2 = async () => {
      try {
        if (!await saveSettings(true)) return;
        const res = await fetch('/api/services/test-cd2', { method: 'POST' });
        const data = await res.json();
        ctx.showToast('CD2 连接测试: ' + data.message, data.connected ? 'success' : 'error');
      } catch (e) {
        ctx.showToast('测试异常: ' + e, 'error');
      }
    };

    const testMDC = async () => {
      try {
        if (!await saveSettings(true)) return;
        ctx.showToast('正在测试与 MDC-NG 服务的连通性...', 'info');
        const res = await fetch('/api/mdcng/test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            server_url: settings.value?.mdcng_server_url,
            api_key: settings.value?.mdcng_api_key
          })
        });
        const data = await res.json();
        if (data.success && data.authenticated) {
          ctx.showToast(data.message || 'MDC-NG 网络可达，认证通过', data.usable ? 'success' : 'info');
        } else if (data.success && data.reachable) {
          ctx.showToast(data.message || 'MDC-NG 网络可达，但认证未通过', 'warning');
        } else {
          ctx.showToast(data.error || '无法连接 MDC-NG 服务', 'error');
        }
      } catch (e) {
        ctx.showToast('连接异常: ' + e, 'error');
      }
    };

    const testEmby = async () => {
      embyStatus.testing = true;
      try {
        if (!await saveSettings(true)) return;
        const resp = await fetch('/api/emby/test', { method: 'POST' });
        const data = await resp.json();
        if (data.success) {
          ctx.showToast(data.message || 'Emby 连接成功', 'success');
        } else {
          ctx.showToast('Emby 连接失败: ' + (data.error || '未知错误'), 'error');
        }
      } catch (e) {
        ctx.showToast('请求异常: ' + e, 'error');
      } finally {
        embyStatus.testing = false;
      }
    };

    const syncEmby = async () => {
      embyStatus.syncing = true;
      try {
        if (!await saveSettings(true)) return;
        ctx.showToast('正在提交 Emby 全量入库比对...', 'info');
        const resp = await fetch('/api/emby/sync', { method: 'POST' });
        const data = await resp.json();
        if (resp.ok && data.success) {
          const suffix = data.job_id ? ' (#' + data.job_id + ')' : '';
          ctx.showToast((data.message || '已进入任务队列') + suffix, 'info');
          ctx.noteQueuedJob(data, 'emby_sync');
        } else {
          ctx.showToast('同步失败: ' + (data.detail || data.error || '未知错误'), 'error');
        }
      } catch (e) {
        ctx.showToast('请求异常: ' + e, 'error');
      } finally {
        embyStatus.syncing = false;
      }
    };

    const testNotification = async (channel = null) => {
      const targetChannel = typeof channel === 'string' && channel.trim() ? channel.trim() : null;
      testingNotificationChannel.value = targetChannel || 'default';
      try {
        if (!await saveSettings(true)) return;
        const init = targetChannel
          ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ channel: targetChannel }) }
          : { method: 'POST' };
        const resp = await fetch('/api/settings/test-notification', init);
        const data = await resp.json();
        if (data.success) {
          ctx.showToast(data.message || '测试通知已发送', 'success');
        } else {
          ctx.showToast('通知发送失败: ' + (data.detail || data.error || '未知错误'), 'error');
        }
      } catch (e) {
        ctx.showToast('请求异常: ' + e, 'error');
      } finally {
        testingNotificationChannel.value = '';
      }
    };

    return {
      settings,
      settingsLoaded,
      settingsLoading,
      networkTest,
      mcpInfo,
      mcpLoading,
      mcpClientTab,
      showMcpDoc,
      mcpTestStatus,
      accountInfo,
      accountForm,
      accountSaving,
      embyStatus,
      cd2AuthMenuOpen,
      cd2AuthMenuRef,
      currentCd2AuthMeta,
      selectCd2AuthType,
      webhookMenuOpen,
      webhookMenuRef,
      notificationChannels,
      notificationEventGroups,
      expandedNotificationChannels,
      testingNotificationChannel,
      enabledNotificationChannelsSummary,
      toggleNotificationChannel,
      toggleChannelEventGroup,
      toggleChannelExpand,
      currentWebhookMeta,
      selectWebhookType,
      webhookUrl,
      mdcSuggestedWatchDir,
      mdcSuggestedKeyword,
      collectionFolderPreview,
      cd2DestFolderPreview,
      cd2StagingFolderPreview,
      cd2StagingWarnings,
      isLoopbackUrl,
      partSuffixPreview,
      fetchMcpInfo,
      fetchSettings,
      fetchVersion,
      fetchAccount,
      updateAccountCredentials,
      saveSettings,
      testNetwork,
      clearNetworkProxy,
      normalizeSourceUrls,
      testMcp,
      testCD2,
      testMDC,
      testEmby,
      syncEmby,
      testNotification,
    };
  }

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.createSettingsModule = createSettingsModule;
})(typeof globalThis !== 'undefined' ? globalThis : window);
