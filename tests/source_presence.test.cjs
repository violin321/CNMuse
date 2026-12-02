const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

// Compile the real toolbar and relationship notice with the shipped Vue runtime.
// Rendering VNodes keeps this regression deterministic without mocking its v-if chain.
const vue = {console};
vm.runInNewContext(fs.readFileSync('app/static/vue.global.prod.js', 'utf8'), vue);
const html = fs.readFileSync('app/templates/index.html', 'utf8');
const start = html.indexOf('<div class="source-overview-toolbar">');
const end = html.indexOf('<section v-if="sourceResources.source_review?.source_decision_pending"', start);
assert.ok(start >= 0 && end > start, 'The source overview status fragment is absent');
const render = vue.Vue.compile('<div>' + html.slice(start, end) + '</div>', {decodeEntities: text => text});
const visibleText = node => typeof node === 'string' ? node
  : Array.isArray(node) ? node.map(visibleText).join(' ')
  : typeof node?.children === 'string' ? node.children
  : Array.isArray(node?.children) ? node.children.map(visibleText).join(' ') : '';
function statusText(h) {
  const unwrapped = new Proxy(h.ui, {get(target, key) {
    const value = target[key];
    return value && Object.getOwnPropertyDescriptor(value, 'value')?.get ? value.value : value;
  }});
  return visibleText(render(unwrapped, []));
}
async function open(snapshot) {
  const h = createUI();
  const ready = h.ui.openSourceResources({code: 'tx753-fixture', title: '合成来源关系测试', in_emby: 1});
  await flush();
  h.requests[0].resolve(response({success: true, resources: [], batch: null, supplements: null, ...snapshot,
    source_check:{last_checked_at:new Date().toISOString(),...snapshot.source_check},
    source_review:{source_freshness:{status:'fresh',last_checked_at:new Date().toISOString(),ttl_hours:24},...snapshot.source_review}}));
  await ready;
  return h;
}
const failedCheck = {state: 'ok', note: '源页已核对', failures: 2};
const historicDecision = {decision: 'keep_primary'};

test('a failed read overrides the historical ok note and previous decision in the real source template', async () => {
  const h = await open({source_check: failedCheck, source_review: {
    primary_in_current: false, source_decision: historicDecision,
    primary_presence: 'unknown', primary_presence_message: '本次读取失败，原 ED2K 主资源与当前 Magnet 的关系暂无法确认。',
  }});
  const text = statusText(h);
  assert.match(text, /本次源页读取失败/);
  assert.match(text, /历史资源/);
  assert.doesNotMatch(text, /本次来源已核对|源页已核对|原主链接已不在/);
  assert.match(text, /原 ED2K 主资源与当前 Magnet 的关系暂无法确认/);
  assert.equal(h.requests.length, 1, 'Status rendering must not make a remote or media request');
});

test('legacy boolean source snapshots cannot assert that the primary link disappeared', async () => {
  for (const primary_in_current of [false, true, undefined]) {
    const h = await open({source_check: failedCheck, source_review: {primary_in_current}});
    const text = statusText(h);
    assert.match(text, /关系尚未核验/);
    assert.doesNotMatch(text, /已不在|已消失|源页已核对/);
  }
});

test('verified ED2K versus Magnet evidence displays only the backend relationship explanation', async () => {
  const message = '当前源页列出 Magnet，未列出原 ED2K 主链接；链接类型不同不代表作品消失，原入库版本保留。';
  const h = await open({source_check: {state: 'ok', failures: 0, note: '源页已核对'}, source_review: {
    primary_in_current: false, primary_presence: 'not_listed', primary_presence_message: message,
  }});
  const text = statusText(h);
  assert.ok(text.includes(message));
  assert.doesNotMatch(text, /原主链接已不在当前源页/);
});

test('present and unknown backend statuses retain their exact message without inferring from a boolean', async () => {
  for (const [primary_presence, message] of [
    ['present', '已核验的源页仍列出原主链接。'],
    ['unknown', '源页证据已经过期，暂不能确认原主链接的关系。'],
  ]) {
    const h = await open({source_check: {state: 'ok', failures: 0}, source_review: {
      primary_presence, primary_presence_message: message, primary_in_current: false,
    }});
    const text = statusText(h);
    assert.ok(text.includes(message));
    assert.doesNotMatch(text, /原主链接已不在/);
  }
});

test('the actual present status with an empty backend message does not become an unknown warning', async () => {
  const h = await open({source_check: {state: 'ok', failures: 0, note: '源页已核对'}, source_review: {
    primary_presence: 'present', primary_presence_message: '', primary_in_current: true,
  }});
  const text = statusText(h);
  assert.doesNotMatch(text, /关系尚未核验|已不在|已消失/);
  assert.match(text, /源页已核对/);
});

test('fresh current decisions still render while explicit failed states override them without a failure counter', async () => {
  const h = await open({source_check: {state: 'ok', failures: 0, note: '源页已核对'},
    source_review: {source_decision: historicDecision}});
  assert.match(statusText(h), /本次来源已核对 · 保留原资源/);
  for (const state of ['network_error', 'invalid_page']) {
    h.ui.sourceResources.check = {state, note: '历史观察记录'};
    assert.match(statusText(h), /本次源页读取失败/);
    assert.doesNotMatch(statusText(h), /本次来源已核对/);
  }
});
