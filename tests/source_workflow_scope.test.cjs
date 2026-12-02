const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

// Compile the shipped dialog, including its real v-if branches and button
// bindings. VNode inspection avoids a browser dependency and does not run an
// event handler, inspect a remote folder or make a publication request.
const runtime = {console:{warn() {}, error() {}}};
vm.runInNewContext(fs.readFileSync('app/static/vue.global.prod.js', 'utf8'), runtime);
const html = fs.readFileSync('app/templates/index.html', 'utf8');
const start = html.indexOf('<section id="source-resources-dialog"');
const end = html.indexOf('\n      </div>\n    </transition>', start);
assert.ok(start >= 0 && end > start, 'The shipped source dialog is absent');
const render = runtime.Vue.compile(html.slice(start, end), {decodeEntities:text => text});
const textOf = node => typeof node === 'string' ? node
  : Array.isArray(node) ? node.map(textOf).join(' ')
  : node?.type === 'details' && !node.props?.open ? textOf(node.children?.filter(child => child?.type === 'summary'))
  : typeof node?.children === 'string' ? node.children
  : Array.isArray(node?.children) ? node.children.map(textOf).join(' ') : '';
function nodesOf(node, output = []) {
  if (Array.isArray(node)) node.forEach(child => nodesOf(child, output));
  else if (node && typeof node === 'object') {
    output.push(node);
    if (Array.isArray(node.children)) nodesOf(node.type === 'details' && !node.props?.open
      ? node.children.filter(child => child?.type === 'summary') : node.children, output);
  }
  return output;
}
function dialog(h) {
  const context = new Proxy(h.ui, {get(target, key) {
    const value = target[key];
    return value && Object.getOwnPropertyDescriptor(value, 'value')?.get ? value.value : value;
  }});
  const tree = render(context, []);
  return {text:textOf(tree).replace(/\s+/g, ' '), nodes:nodesOf(tree)};
}
const buttons = view => view.nodes.filter(node => node.type === 'button');
const button = (view, label) => buttons(view).find(node => textOf(node).trim() === label);
const blockedReason = '源页检查已过期，请先重新读取源站后补充转存';
const checkedAt = '2026-10-17T10:35:00';
const sourceCheck = {state:'ok', failures:0, note:'源页已核对', last_checked_at:checkedAt};
const review = {source_revision:'source-one', can_transfer:false, can_confirm_source_change:false,
  source_decision_pending:false, blocked_reason:blockedReason, transfer_blocked_code:'source_evidence_expired',
  primary_presence:'unknown', primary_presence_message:'来源证据已过期，暂不能判断当前链接关系。',
  source_freshness:{status:'expired', last_checked_at:checkedAt, expires_at:'2026-10-18T10:35:00', ttl_hours:24}};
const member = (id, decision = 'pending', landed = false) => ({id, status:'success', decision,
  selected_paths:decision === 'pending' ? [] : [`supplement-${id}/video.mp4`],
  candidates:landed ? [{path:`supplement-${id}/video.mp4`, name:`补充视频${id}.mp4`}] : []});
async function open({resources = [member(1), member(2), member(3), member(4)], batchState = 'review',
  available = 0, rejected = 0, check = sourceCheck, sourceReview = review, video = {}, batch = true} = {}) {
  const h = createUI();
  const supplements = {success:true, revision:'a'.repeat(64),
    batch:batch ? {id:7, state:batchState} : null, resources, available_count:available, rejected_count:rejected,
    source_check:check, source_review:sourceReview};
  const opening = h.ui.openSourceResources({code:'xb5290', title:'合成补充流程范围测试', in_emby:1,
    mdc_status:'success', ...video});
  await flush();
  h.requests[0].resolve(response({success:true, resource_count:5, resources:[], source_check:check,
    source_review:sourceReview, supplements}));
  await flush();
  if (batch) h.requests[1].resolve(response(supplements));
  await opening;
  return h;
}

test('xb5290 accepted pending supplements have no irrelevant transfer gate when no links can be submitted', async () => {
  const h = await open();
  const view = dialog(h);
  assert.doesNotMatch(view.text, /补充转存提示|仅新增转存受限|请先重新读取源站后补充转存/);
  assert.match(view.text, /已有补充资源可继续核查与审核/);
  assert.match(view.text, /源页核查已过期/);
  assert.match(view.text, /最近源页核查：2026-10-17 10:35/);
  assert.doesNotMatch(view.text, /源页已核对/);
  assert.equal(view.nodes.filter(node => node.type === 'button' && textOf(node).includes('审核此补充资源')).length, 4);
  assert.equal(h.requests.length, 2, 'Rendering the saved state must make no additional request');
});

test('expired source blocks only an available new transfer and offers a nearby explicit source check', async () => {
  const h = await open({resources:[member(1, 'pending', true)], available:2});
  const view = dialog(h);
  assert.match(view.text, /仅新增转存受限/);
  assert.match(view.text, /已提交的补充资源仍可继续核查、审核与查看发布记录/);
  assert.ok(button(view, '先核查源页'));
  assert.equal(Boolean(button(view, '补充转存 2 条新增资源')?.props.disabled), true);
  const reviewButton = buttons(view).find(node => textOf(node).includes('审核此补充资源'));
  assert.equal(Boolean(reviewButton.props.disabled), false, 'The source gate cannot disable existing candidate review');
});

test('reviewed supplemental files keep a clear publication entry while the source evidence is expired', async () => {
  const h = await open({batchState:'reviewed', resources:[member(1, 'alternative', true)]});
  const view = dialog(h);
  assert.match(view.text, /已有补充资源已审核，可继续确认发布文件/);
  assert.doesNotMatch(view.text, /补充转存提示|仅新增转存受限/);
  assert.equal(Boolean(button(view, '继续发布已审核文件')?.props.disabled), false);
});

test('a publication needing review opens its records instead of implying source refresh is required', async () => {
  const h = await open({batchState:'reviewed', resources:[member(1, 'alternative', true)],
    video:{publication_review_count:1}});
  const view = dialog(h);
  assert.match(view.text, /已有补充发布结果待核查，请查看发布记录/);
  assert.ok(button(view, '核查补充发布记录'));
  assert.doesNotMatch(view.text, /补充转存提示|仅新增转存受限/);
});

test('new links without an existing batch expose only the new transfer gate and truthful source age', async () => {
  const h = await open({resources:[], batch:false, available:1});
  const view = dialog(h);
  assert.match(view.text, /仅新增转存受限/);
  assert.ok(button(view, '先核查源页'));
  assert.match(view.text, /最近源页核查：2026-10-17 10:35/);
  assert.doesNotMatch(view.text, /已有补充资源可继续|源页已核对/);
});

test('failure counters override an ok historical observation while local review stays available', async () => {
  const h = await open({resources:[member(1, 'pending', true)], available:1,
    check:{...sourceCheck, state:'ok', failures:2},
    sourceReview:{...review, transfer_blocked_code:'source_read_failed', blocked_reason:'源页请求失败，请先重新读取源站；原资源保留',
      source_freshness:{...review.source_freshness, status:'fresh'}}});
  const view = dialog(h);
  assert.match(view.text, /本次源页读取失败/);
  assert.match(view.text, /仅新增转存受限/);
  assert.match(view.text, /已有补充资源可继续核查与审核/);
  assert.doesNotMatch(view.text, /源页已核对/);
  assert.equal(Boolean(button(view, '补充转存 1 条新增资源')?.props.disabled), true);
});

test('source checking and local snapshot reads have distinct action labels and unknown times are honest', async () => {
  for (const status of ['missing', 'invalid_time']) {
    const h = await open({check:{state:'ok', note:'源页已核对'}, sourceReview:{...review,
      source_freshness:{status, last_checked_at:null, expires_at:null, ttl_hours:24}}});
    const view = dialog(h);
    assert.ok(button(view, '刷新本地状态'));
    assert.ok(button(view, '重新读取源站'));
    assert.match(view.text, /最近源页核查：尚无有效时间记录/);
    assert.doesNotMatch(view.text, /源页已核对/);
  }
});

test('legacy source snapshots cannot enable a transfer from state ok without its revision and freshness evidence', async () => {
  for (const options of [
    {check:{state:'ok', failures:2}},
    {check:{state:'ok'}},
    {check:{state:'ok', last_checked_at:checkedAt}},
    {check:{state:'ok', last_checked_at:new Date().toISOString()}},
    {check:{state:'ok', last_checked_at:new Date().toISOString()}, sourceReview:{can_transfer:true}},
  ]) {
    const h = await open({available:1, batch:false, ...options, sourceReview:options.sourceReview || null});
    assert.equal(h.ui.canTransferSourceSupplements.value, false);
    const view = dialog(h);
    assert.equal(Boolean(button(view, '补充转存 1 条新增资源')?.props.disabled), true);
    assert.ok(button(view, '先核查源页'));
  }
});

test('only explicit rejected retries get their own scoped warning, without disabling saved publication work', async () => {
  const h = await open({batchState:'reviewed', resources:[member(1, 'alternative', true)], rejected:1});
  const view = dialog(h);
  assert.match(view.text, /仅补充重试受限/);
  assert.equal(Boolean(button(view, '仅重试明确被拒的资源')?.props.disabled), true);
  assert.equal(Boolean(button(view, '继续发布已审核文件')?.props.disabled), false);
});

test('an expired old keep-primary decision cannot advertise a current source confirmation', async () => {
  const h = await open({sourceReview:{...review, source_decision:{decision:'keep_primary'}}});
  const view = dialog(h);
  assert.match(view.text, /源页核查已过期/);
  assert.doesNotMatch(view.text, /本次来源已核对|来源再次变化时会重新提醒/);
});

test('transfer readiness requires the server freshness, canonical revision and exact boolean permission', async () => {
  const ready = {...review, source_revision:'b'.repeat(64), can_transfer:true,
    source_freshness:{...review.source_freshness, status:'fresh'}};
  for (const sourceReview of [
    {...ready, source_freshness:undefined},
    {...ready, source_revision:'source-one'},
    {...ready, source_revision:123},
    {...ready, can_transfer:'true'},
    {...ready, can_transfer:false, requires_source_change_confirmation:'true', can_confirm_source_change:true},
    {...ready, can_transfer:false, requires_source_change_confirmation:true, can_confirm_source_change:'true'},
  ]) {
    const h = await open({available:1, check:{...sourceCheck, last_checked_at:new Date().toISOString()}, sourceReview});
    h.ui.sourceResources.confirm_source_change = true;
    assert.equal(h.ui.canTransferSourceSupplements.value, false);
  }
});

test('legacy recent timestamps cannot advertise a verified source while transfer evidence is missing', async () => {
  const h = await open({available:1, check:{state:'ok', note:'源页已核对', last_checked_at:new Date().toISOString()},
    sourceReview:{source_revision:'a'.repeat(64), can_transfer:true}});
  const view = dialog(h);
  assert.match(view.text, /源页核查时效尚未确认/);
  assert.doesNotMatch(view.text, /源页已核对|本次来源已核对/);
  assert.equal(h.ui.canTransferSourceSupplements.value, false);
});
