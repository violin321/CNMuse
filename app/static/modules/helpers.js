/* Pure frontend constants, formatters, validators, and label mappers.
 * Loaded before app.js via window/globalThis.CNMuseModules.helpers.
 */
(function initCNMuseHelpers(root) {
  'use strict';

  const themeList = [
    {
      id: 'dark',
      name: '暗夜极夜',
      desc: 'OLED 纯黑极致沉浸',
      icon: 'ph-fill ph-moon',
      outlineIcon: 'ph ph-moon',
      iconColor: '#818cf8',
      previewBg: '#000000',
      previewBorder: 'rgba(255,255,255,0.15)',
      colors: ['#000000', '#141416', '#ff2d55'],
      badge: 'OLED',
      badgeBg: 'rgba(255,45,85,0.15)',
      badgeColor: '#ff2d55'
    },
    {
      id: 'light',
      name: '日光晨曦',
      desc: '明亮纯净通透视野',
      icon: 'ph-fill ph-sun',
      outlineIcon: 'ph ph-sun',
      iconColor: '#f59e0b',
      previewBg: '#f4f5f8',
      previewBorder: 'rgba(0,0,0,0.1)',
      colors: ['#f4f5f8', '#ffffff', '#e11d48'],
      badge: 'Light',
      badgeBg: 'rgba(245,158,11,0.15)',
      badgeColor: '#d97706'
    },
    {
      id: 'midnight',
      name: '午夜流光',
      desc: '深邃靛蓝科技冷调',
      icon: 'ph-fill ph-sparkle',
      outlineIcon: 'ph ph-sparkle',
      iconColor: '#818cf8',
      previewBg: '#080c14',
      previewBorder: 'rgba(99,102,241,0.25)',
      colors: ['#080c14', '#101626', '#6366f1'],
      badge: 'Slate',
      badgeBg: 'rgba(99,102,241,0.15)',
      badgeColor: '#818cf8'
    },
    {
      id: 'cinema',
      name: '胶片影院',
      desc: '温暖胶片复古琥珀',
      icon: 'ph-fill ph-film-strip',
      outlineIcon: 'ph ph-film-strip',
      iconColor: '#f59e0b',
      previewBg: '#100e0c',
      previewBorder: 'rgba(245,158,11,0.25)',
      colors: ['#100e0c', '#1a1613', '#f59e0b'],
      badge: 'Cinema',
      badgeBg: 'rgba(245,158,11,0.15)',
      badgeColor: '#f59e0b'
    },
    {
      id: 'cyberpunk',
      name: '极光魅影',
      desc: '赛博霓虹电光紫粉',
      icon: 'ph-fill ph-lightning',
      outlineIcon: 'ph ph-lightning',
      iconColor: '#ec4899',
      previewBg: '#090611',
      previewBorder: 'rgba(236,72,153,0.3)',
      colors: ['#090611', '#130d22', '#ec4899'],
      badge: 'Neon',
      badgeBg: 'rgba(236,72,153,0.15)',
      badgeColor: '#ec4899'
    },
    {
      id: 'auto',
      name: '跟随系统',
      desc: '智能同步设备外观',
      icon: 'ph-fill ph-desktop',
      outlineIcon: 'ph ph-desktop',
      iconColor: '#38bdf8',
      previewBg: '#1e293b',
      previewBorder: 'rgba(56,189,248,0.25)',
      colors: ['#0f172a', '#334155', '#38bdf8'],
      badge: 'Auto',
      badgeBg: 'rgba(56,189,248,0.15)',
      badgeColor: '#38bdf8'
    }
  ];

  const subDateOptions = [
    { value: 'today', label: '从今日起（推荐）', desc: '按发布日期从关注当天起；同日早些时候发布的作品也包含', badge: '防爆仓' },
    { value: '30_days', label: '近 30 天作品', desc: '从关注时确定的 30 天前起，不是每天滚动的时间窗口', badge: '近1月' },
    { value: '90_days', label: '近 90 天作品', desc: '从关注时确定的 90 天前起，不是每天滚动的时间窗口', badge: '近1季' },
    { value: 'all', label: '不限发布日期', desc: '勾选补录后，扫描全历史并逐部排队转存；可能产生大量任务', badge: '谨慎' },
    { value: 'custom', label: '自定义起始日期', desc: '从指定的具体日期开始转存', badge: '指定' }
  ];

  const cd2AuthList = [
    { value: 'token', label: 'Bearer Token (推荐)', icon: 'ph-bold ph-key', desc: '在 CD2 设置中获取永久 Token，免密码更安全' },
    { value: 'user_pass', label: '账号密码登录', icon: 'ph-bold ph-user-circle', desc: '使用 CloudDrive2 账号与密码认证登录' }
  ];

  const webhookChannelList = [
    { value: 'telegram', label: 'Telegram Bot', shortLabel: 'Telegram', icon: 'ph-bold ph-paper-plane-tilt', desc: '图文卡片、防社死遮罩与工作台深链直达' },
    { value: 'bark', label: 'Bark (iOS 强提醒)', shortLabel: 'Bark', icon: 'ph-bold ph-bell-simple', desc: '即时推送至 iPhone / iPad 锁屏与角标' },
    { value: 'wecom', label: '企业微信群机器人', shortLabel: '企业微信', icon: 'ph-bold ph-chat-circle-dots', desc: '企业微信群机器人 Markdown 卡片消息' },
    { value: 'feishu', label: '飞书群机器人', shortLabel: '飞书', icon: 'ph-bold ph-airplane', desc: '飞书群自定义 Bot 富文本交互卡片' },
    { value: 'dingtalk', label: '钉钉群机器人', shortLabel: '钉钉', icon: 'ph-bold ph-lightning', desc: '钉钉群自定义机器人即时消息' },
    { value: 'serverchan', label: 'Server酱 (微信)', shortLabel: 'Server酱', icon: 'ph-bold ph-wechat-logo', desc: '微信服务号推送通道' },
    { value: 'generic', label: '通用 Webhook (JSON)', shortLabel: 'Webhook', icon: 'ph-bold ph-brackets-curly', desc: '标准 JSON 结构化数据包 HTTP POST 推送' }
  ];

  const notificationEventGroups = [
    { value: 'review_alerts', label: '需人工处理与异常', desc: '合集确认、元数据冲突、源链变更、任务失败' },
    { value: 'emby_ready', label: 'Emby 真实入库终态', desc: 'Emby 完整对账确认入库（≥5 部自动汇总防刷屏）' },
    { value: 'sync_digest', label: '订阅与轮次汇总', desc: '关注变更、艺人定时同步与补录单条摘要卡' },
    { value: 'transfer_process', label: '单部转存与过程', desc: '手动单部转存、洗版完成、MDC-NG 回调' }
  ];

  const DEFAULT_NEW_CHANNEL_EVENTS = ['review_alerts', 'emby_ready', 'sync_digest'];
  const ALLOWED_EVENT_GROUP_SET = new Set(notificationEventGroups.map((g) => g.value));
  const CHANNEL_LABEL_MAP = Object.fromEntries(webhookChannelList.map((ch) => [ch.value, ch.shortLabel || ch.label]));

  const normalizeNotificationChannels = (settingsObj = {}) => {
    let raw = settingsObj && typeof settingsObj.notification_channels === 'object' && settingsObj.notification_channels
      ? settingsObj.notification_channels
      : null;
    if (!raw && settingsObj && typeof settingsObj.notification_channels_json === 'string' && settingsObj.notification_channels_json.trim()) {
      try {
        const parsed = JSON.parse(settingsObj.notification_channels_json);
        if (parsed && typeof parsed === 'object') raw = parsed;
      } catch (_) {}
    }
    const legacyEnabled = String(settingsObj?.webhook_enabled || 'false').toLowerCase() === 'true';
    const legacyType = String(settingsObj?.webhook_type || 'bark').toLowerCase();
    const out = {};
    for (const ch of webhookChannelList) {
      const entry = raw && raw[ch.value];
      if (entry && typeof entry === 'object') {
        const events = Array.isArray(entry.events)
          ? [...new Set(entry.events.filter((e) => ALLOWED_EVENT_GROUP_SET.has(e)))]
          : [...DEFAULT_NEW_CHANNEL_EVENTS];
        out[ch.value] = { enabled: Boolean(entry.enabled), events };
      } else {
        const isLegacyActive = !raw && legacyEnabled && ch.value === legacyType;
        out[ch.value] = {
          enabled: isLegacyActive,
          events: isLegacyActive ? notificationEventGroups.map((g) => g.value) : [...DEFAULT_NEW_CHANNEL_EVENTS],
        };
      }
    }
    return out;
  };

  const serializeNotificationChannels = (channelsMap = {}) => {
    const out = {};
    for (const ch of webhookChannelList) {
      const entry = channelsMap[ch.value] || {};
      const events = Array.isArray(entry.events)
        ? [...new Set(entry.events.filter((e) => ALLOWED_EVENT_GROUP_SET.has(e)))]
        : [...DEFAULT_NEW_CHANNEL_EVENTS];
      out[ch.value] = { enabled: Boolean(entry.enabled), events };
    }
    return JSON.stringify(out);
  };

  const ALLOWED_DEEP_LINK_TABS = new Set(['workbench', 'library', 'actors', 'settings', 'logs']);
  const parseDeepLinkQuery = (search) => {
    if (!search || typeof search !== 'string') return null;
    const params = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
    const tab = (params.get('tab') || '').trim().toLowerCase();
    if (!tab || !ALLOWED_DEEP_LINK_TABS.has(tab)) return null;
    const q = (params.get('q') || '').trim().slice(0, 120);
    return { tab, q };
  };

  const formatDeliveryBadge = (delivery = {}) => {
    const chLabel = CHANNEL_LABEL_MAP[delivery.channel] || delivery.channel || '未知渠道';
    const status = String(delivery.status || 'pending').toLowerCase();
    const attempt = Number(delivery.attempt || 0);
    const maxAttempts = Math.max(1, Number(delivery.max_attempts || 3));
    if (status === 'sent') {
      return { tone: 'success', label: `${chLabel} 已送达`, canRetry: false, title: delivery.sent_at || '' };
    }
    if (status === 'failed') {
      return {
        tone: 'error',
        label: `${chLabel} 发送失败`,
        canRetry: true,
        title: delivery.last_error || '发送失败，可点击重发',
      };
    }
    const suffix = attempt > 0 ? `重试中 (${attempt}/${maxAttempts})` : '待发送';
    return {
      tone: 'warning',
      label: `${chLabel} ${suffix}`,
      canRetry: false,
      title: delivery.last_error || '等待投递器自动发送',
    };
  };

  const taskStatusOptions = [
    { value: 'all', label: '全部' },
    { value: 'success', label: '已接受' },
    { value: 'active', label: '排队中' },
    { value: 'failed', label: '失败' },
    { value: 'released', label: '已解除保护' },
    { value: 'superseded', label: '已更换资源' }
  ];

  const taskStatusLabel = (status) => ({
    success: '已接受', pending: '排队中', queued: '排队中', running: '处理中',
    superseded: '已更换资源（旧文件保留）', failed: '失败', released: '已解除保护', skipped: '已跳过', dry_run: '历史模拟'
  })[status] || status;

  const formatSubDateRange = (dateVal) => {
    if (!dateVal) return '全部';
    if (dateVal === 'all') return '不限日期（补录可转存全历史）';
    return dateVal + ' 起';
  };

  const formatFileSize = (bytes) => {
    const size = Number(bytes || 0);
    if (size >= 1024 ** 3) return (size / 1024 ** 3).toFixed(2) + ' GiB';
    if (size >= 1024 ** 2) return (size / 1024 ** 2).toFixed(1) + ' MiB';
    return size + ' B';
  };

  const formatTime = (iso) => {
    if (!iso) return '';
    return iso.replace('T', ' ').slice(0, 16);
  };

  const formatWaitingSince = (iso) => {
    if (!iso) return '等待文件落盘';
    const submitted = new Date(iso);
    const elapsed = Date.now() - submitted.getTime();
    if (!Number.isFinite(elapsed) || elapsed < 0) return '等待文件落盘';
    const minutes = Math.max(1, Math.floor(elapsed / 60000));
    if (minutes < 60) return `已等待 ${minutes} 分钟`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `已等待 ${hours} 小时`;
    return `已等待 ${Math.floor(hours / 24)} 天`;
  };

  const isSupportedResourceLink = (value) => {
    const raw = String(value || '');
    if (/[\u0000-\u001f\u007f-\u009f]/.test(raw)) return false;
    const link = raw.trim();
    if (!link || link.length > 4096) return false;
    const decodeEscapes = text => new URLSearchParams('link=' + text.replace(/&/g, '%26').replace(/\+/g, '%2B')).get('link');
    const decoded = decodeEscapes(link);
    if (/[\u0000-\u001f\u007f-\u009f]/.test(decoded)
      || (decoded.match(/(?:magnet:|ed2k:\/\/)/gi) || []).length !== 1) return false;
    if (/^ed2k:\/\/\|file\|/i.test(link)) {
      const fields = link.split('|');
      if (fields.length < 6 || !decodeEscapes(fields[2]).trim() || !/^\d+$/.test(fields[3])
        || !/[1-9]/.test(fields[3]) || !/^[a-f0-9]{32}$/i.test(fields[4])) return false;
      const tail = fields.slice(5), ending = tail.indexOf('/');
      if (ending < 0 || !tail.slice(0, ending).every(field => /^[a-z][a-z0-9_-]*=.+$/i.test(field))) return false;
      const sources = tail.slice(ending + 1);
      return !sources.length || (sources.length === 2 && sources[1] === '/'
        && /^sources(?:@[0-9]{8})?,[^|]+$/i.test(sources[0]));
    }
    if (!/^magnet:\?/i.test(link) || /\s/.test(link)) return false;
    const params = new URLSearchParams(link.slice(link.indexOf('?') + 1));
    return [...params].some(([key, val]) => key.toLowerCase() === 'xt'
      && /^urn:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})$/i.test(val));
  };

  const transferOutcome = (data, fallback = '转存结果待核验') => {
    const outcome = data?.transfer_outcome;
    if (outcome === 'shared_resource_review' || data?.shared_resource) {
      return { message: data.message || data.error || '遇到相同磁链，请核对已有暂存候选；未重复转存', type: 'warning' };
    }
    if (outcome === 'submitted') {
      return { message: data.message || '新任务已提交至 CD2，文件落盘待核验', type: 'success' };
    }
    if (outcome === 'remote_existing_final' || data?.already_present) {
      return { message: data.message || 'CD2 任务已存在，已检测到媒体库文件，无需重复转存', type: 'info' };
    }
    if (outcome === 'remote_existing_staging' || data?.staging_present) {
      return { message: data.message || 'CD2 任务已存在，已检测到暂存视频，等待整理发布', type: 'warning' };
    }
    if (outcome === 'remote_existing_conflict') {
      return { message: data.error || 'CD2 任务已存在，暂存区和媒体库均有视频，请人工确认', type: 'error' };
    }
    if (outcome === 'remote_existing_missing') {
      return { message: data.error || 'CD2 任务已存在，但未检测到实际视频，未标记为已转存', type: 'error' };
    }
    if (outcome === 'local_protected') {
      return { message: data.message || 'CNMuse 本地记录仍受保护，请先解除本地重复保护', type: 'warning' };
    }
    return { message: data.message || data.error || fallback, type: data.success ? 'success' : 'error' };
  };

  const jobTypeLabel = (type) => ({
    refresh_all_actors: '艺人名录更新', sync_actor: '单艺人同步',
    sync_subscriptions: '关注作品同步', organize_video: '单片整理',
    reconcile_subscriptions: '订阅全量对账派发', reconcile_actor: '单艺人全量对账',
    archive_detected_collection: '多视频合集归档',
    resolve_collection_main_video: '人工确认主视频',
    resolve_collection_parts: '人工确认 CD1/CD2',
    refresh_source_resources: '重新读取源站磁链', push_source_resources: '多磁链分别转存',
    push_source_supplements: '补充源链独立转存', check_source_page: '复查旧源页',
    recheck_source_resources: '旧页面源链滚动复查',
    publish_supplement: '补充内容正式发布',
    push_video: '批量转存影片',
    organize_all: '批量整理', mdc_fallback: 'MDC 失败兜底',
    verify_mdc_result: 'MDC 元数据核验',
    repair_mdc_code_only: 'MDC 单片试修',
    emby_refresh: 'Emby 刷新', emby_sync: 'Emby 入库比对'
  })[type] || type;

  const jobDurationLabel = (seconds) => {
    if (!Number.isFinite(seconds)) return '';
    if (seconds < 60) return Math.floor(seconds) + ' 秒';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + ' 分 ' + Math.floor(seconds % 60) + ' 秒';
    return Math.floor(minutes / 60) + ' 小时 ' + (minutes % 60) + ' 分';
  };

  const jobStatusLabel = (status, job = null) => {
    if (status === 'loading') return '读取状态…';
    if (status === 'failed' && job?.result?.partial) return '部分完成 · 待重试';
    if (status === 'queued' && job?.available_at) return '等待 MDC 串行发布锁';
    return ({
      queued: '排队中', running: '处理中', success: '已完成', failed: '失败待核查'
    })[status] || status;
  };

  const jobResultLabel = (job) => {
    if (job?.result?.collection_archived) return '现有目录已归档为合集';
    if (job?.result?.review_required) return '检测到多个主视频，等待合集确认';
    if (!job?.result?.partial) return '';
    const pages = job.result.failed_page_count || 0;
    const details = job.result.failed_detail_count || 0;
    return `已导入部分作品 · 失败页面 ${pages} · 失败详情 ${details}`;
  };

  root.CNMuseModules = root.CNMuseModules || {};
  root.CNMuseModules.helpers = {
    themeList,
    subDateOptions,
    cd2AuthList,
    webhookChannelList,
    notificationEventGroups,
    DEFAULT_NEW_CHANNEL_EVENTS,
    normalizeNotificationChannels,
    serializeNotificationChannels,
    parseDeepLinkQuery,
    formatDeliveryBadge,
    taskStatusOptions,
    taskStatusLabel,
    formatSubDateRange,
    formatFileSize,
    formatTime,
    formatWaitingSince,
    isSupportedResourceLink,
    transferOutcome,
    jobTypeLabel,
    jobDurationLabel,
    jobStatusLabel,
    jobResultLabel,
  };
})(typeof globalThis !== 'undefined' ? globalThis : window);
