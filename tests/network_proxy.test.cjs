const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response} = require('./helpers/ui_harness.cjs');

test('network probe uses current draft without saving settings and coalesces clicks', async () => {
  const {ui, requests} = createUI();
  ui.settingsLoaded.value = true;
  ui.settings.value = {base_url: 'https://source.test', proxy: 'socks5h://proxy.test:1080'};
  const probing = ui.testNetwork(false);
  await ui.testNetwork(false);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/settings/test-network');
  assert.deepEqual(JSON.parse(requests[0].options.body), {
    base_url: 'https://source.test', proxy: 'socks5h://proxy.test:1080', direct: false});
  requests[0].resolve(response({success: true, mode: 'proxy', elapsed_ms: 12}));
  await probing;
  assert.equal(ui.networkTest.testing, false);
  assert.equal(ui.networkTest.result.success, true);
});

test('direct comparison and explicit proxy clear do not erase unrelated settings', async () => {
  const {ui, requests} = createUI();
  ui.settingsLoaded.value = true;
  ui.settings.value = {base_url: 'https://source.test', proxy: '', proxy_configured: true, cd2_server_url: 'http://cd2.test'};
  ui.clearNetworkProxy();
  assert.equal(ui.settings.value.proxy, null);
  assert.equal(ui.settings.value.cd2_server_url, 'http://cd2.test');
  const probing = ui.testNetwork(true);
  assert.equal(JSON.parse(requests[0].options.body).direct, true);
  assert.equal(JSON.parse(requests[0].options.body).proxy, null);
  requests[0].resolve(response({success: false, mode: 'direct', error: '连接超时'}));
  await probing;
  assert.equal(ui.networkTest.result.error, '连接超时');
});

test('validation failure is readable and retryable', async () => {
  const {ui, requests} = createUI();
  ui.settingsLoaded.value = true;
  ui.settings.value = {base_url: 'https://source.test', proxy: 'invalid'};
  const probing = ui.testNetwork();
  requests[0].resolve(response({detail: 'proxy 端口必须为 1–65535'}, {}, 422));
  await probing;
  assert.equal(ui.networkTest.testing, false);
  assert.equal(ui.networkTest.result.success, false);
  assert.match(ui.networkTest.result.error, /端口/);
});

test('network failures release loading state and unloaded settings never probe', async () => {
  const {ui, requests} = createUI();
  await ui.testNetwork();
  assert.equal(requests.length, 0);
  ui.settingsLoaded.value = true;
  const probing = ui.testNetwork();
  requests[0].reject(Object.assign(new Error('aborted'), {name: 'AbortError'}));
  await probing;
  assert.equal(ui.networkTest.testing, false);
  assert.match(ui.networkTest.result.error, /测试超时/);
});
