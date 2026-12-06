const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');

const { loadModulesCode } = require('./helpers/load_modules.cjs');
const { createUI, response, flush } = require('./helpers/ui_harness.cjs');

test('helpers normalize, toggle, and serialize multi-channel notification config', () => {
  const sandbox = { URLSearchParams };
  vm.runInNewContext(loadModulesCode(), sandbox);
  const h = sandbox.CNMuseModules.helpers;

  assert.equal(Array.isArray(h.notificationEventGroups), true);
  assert.equal(h.notificationEventGroups.length, 4);

  const normalized = h.normalizeNotificationChannels({
    notification_channels: {
      telegram: { enabled: true, events: ['review_alerts', 'emby_ready'] },
    },
  });
  assert.equal(normalized.telegram.enabled, true);
  assert.deepEqual([...normalized.telegram.events], ['review_alerts', 'emby_ready']);
  assert.equal(normalized.bark.enabled, false);
  assert.deepEqual([...normalized.bark.events], ['review_alerts', 'emby_ready', 'sync_digest']);

  const serialized = JSON.parse(h.serializeNotificationChannels(normalized));
  assert.equal(serialized.telegram.enabled, true);
  assert.equal(serialized.bark.enabled, false);
});

test('helpers parse allowed deep-link queries and reject unknown tabs', () => {
  const sandbox = { URLSearchParams };
  vm.runInNewContext(loadModulesCode(), sandbox);
  const h = sandbox.CNMuseModules.helpers;

  assert.deepEqual({ ...h.parseDeepLinkQuery('?tab=workbench&q=TX-4165') }, { tab: 'workbench', q: 'TX-4165' });
  assert.deepEqual({ ...h.parseDeepLinkQuery('?tab=library&q=HKD-20') }, { tab: 'library', q: 'HKD-20' });
  assert.deepEqual({ ...h.parseDeepLinkQuery('?tab=settings') }, { tab: 'settings', q: '' });
  assert.equal(h.parseDeepLinkQuery('?tab=evil&q=123'), null);
  assert.equal(h.parseDeepLinkQuery(''), null);
});

test('helpers format delivery status badges with retry enabled only on failed status', () => {
  const sandbox = { URLSearchParams };
  vm.runInNewContext(loadModulesCode(), sandbox);
  const h = sandbox.CNMuseModules.helpers;

  const sent = h.formatDeliveryBadge({ id: 1, channel: 'telegram', status: 'sent', attempt: 1, max_attempts: 3 });
  assert.equal(sent.tone, 'success');
  assert.equal(sent.canRetry, false);
  assert.match(sent.label, /Telegram/);

  const retrying = h.formatDeliveryBadge({ id: 2, channel: 'bark', status: 'pending', attempt: 1, max_attempts: 3 });
  assert.equal(retrying.tone, 'warning');
  assert.equal(retrying.canRetry, false);
  assert.match(retrying.label, /1\/3/);

  const failed = h.formatDeliveryBadge({ id: 3, channel: 'wecom', status: 'failed', attempt: 3, max_attempts: 3, last_error: 'timeout' });
  assert.equal(failed.tone, 'error');
  assert.equal(failed.canRetry, true);
});

test('settings module supports per-channel toggling, serialization on save, and explicit channel test', async () => {
  const h = createUI();
  const load = h.ui.fetchSettings();
  h.requests[0].resolve(response({
    webhook_enabled: 'false',
    webhook_type: 'telegram',
    telegram_spoiler: 'false',
    cnmuse_public_url: '',
    notification_channels: {
      telegram: { enabled: false, events: ['review_alerts', 'emby_ready', 'sync_digest'] },
      bark: { enabled: false, events: ['review_alerts', 'emby_ready', 'sync_digest'] },
    },
  }));
  await load;

  h.ui.toggleNotificationChannel('telegram', true);
  h.ui.toggleChannelEventGroup('telegram', 'transfer_process');
  assert.equal(h.ui.notificationChannels.telegram.enabled, true);
  assert.equal(h.ui.notificationChannels.telegram.events.includes('transfer_process'), true);

  const testReq = h.ui.testNotification('bark');
  await flush();
  // First saves settings with serialized notification_channels_json
  const saveReq = h.requests.find((r) => r.url === '/api/settings' && r.options?.method === 'POST');
  assert.ok(saveReq, 'testNotification should save settings first');
  const savedPayload = JSON.parse(saveReq.options.body).settings;
  assert.equal(JSON.parse(savedPayload.notification_channels_json).telegram.enabled, true);
  saveReq.resolve(response({ success: true, settings: savedPayload }));
  await flush();

  const probeReq = h.requests.find((r) => r.url === '/api/settings/test-notification');
  assert.ok(probeReq, 'expected POST /api/settings/test-notification');
  assert.deepEqual(JSON.parse(probeReq.options.body), { channel: 'bark' });
  probeReq.resolve(response({ success: true, message: 'bark ok' }));
  await testReq;
});

test('notifications module retries a failed delivery and refreshes snapshot', async () => {
  const h = createUI();
  const initial = h.ui.fetchNotifications();
  h.requests[0].resolve(response({
    success: true,
    items: [{
      id: 9,
      title: '冲突告警',
      level: 'error',
      read_at: null,
      deliveries: [{ id: 42, channel: 'bark', status: 'failed', attempt: 3, max_attempts: 3, last_error: 'timeout' }],
    }],
    unread_count: 1, latest_id: 9, total: 1, total_count: 1, read_count: 0, has_more: false,
  }));
  await initial;

  const retrying = h.ui.retryNotificationDelivery(h.ui.notifications.items[0].deliveries[0]);
  await flush();
  const retryReq = h.requests.find((r) => r.url === '/api/notifications/deliveries/42/retry');
  assert.ok(retryReq, 'expected retry POST request');
  retryReq.resolve(response({ success: true, id: 42, status: 'pending' }));
  await flush();
  const refreshReq = h.requests[h.requests.length - 1];
  refreshReq.resolve(response({
    success: true,
    items: [{
      id: 9,
      title: '冲突告警',
      level: 'error',
      read_at: null,
      deliveries: [{ id: 42, channel: 'bark', status: 'pending', attempt: 0, max_attempts: 3, last_error: '' }],
    }],
    unread_count: 1, latest_id: 9, total: 1, total_count: 1, read_count: 0, has_more: false,
  }));
  await retrying;
  assert.equal(h.ui.notifications.items[0].deliveries[0].status, 'pending');
});
