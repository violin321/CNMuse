const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const source = (overrides = {}) => ({code: 'source', title: '共享来源', has_staging: true, ...overrides});
const candidate = (overrides = {}) => ({id: 1, source_code: 'source', resource_id: 0,
  name: 'main.mp4', candidate_path: 'main.mp4', state: 'pending_review', assigned_code: null,
  review_revision: 'a'.repeat(64), eligible: true, blocked_reason: '', ...overrides});
async function opened({sources = [source()], items = [], libraryMatches = [], warning = ''} = {}) {
  const h = createUI();
  const opening = h.ui.openSharedResource({code: 'target', title: '当前影片'});
  h.requests[0].resolve(response({success: true, code: 'target', candidates: items,
    related_videos: sources, same_title_in_library: libraryMatches, warning}));
  await opening;
  return h;
}

function dialogTexts(ui) {
  const context = {console: {warn() {}}};
  vm.runInNewContext(fs.readFileSync('app/static/vue.global.prod.js', 'utf8'), context);
  const html = fs.readFileSync('app/templates/index.html', 'utf8');
  const dialog = html.slice(html.indexOf('<!-- Shared BTIH review'), html.indexOf('<!-- Leftover staged candidates'));
  const render = context.Vue.compile(dialog, {decodeEntities: value => value});
  const state = Object.fromEntries(Object.entries(ui).map(([key, value]) =>
    [key, value && typeof value === 'object' && 'value' in value ? value.value : value]));
  const texts = [];
  function walk(node) {
    if (!node) return;
    if (Array.isArray(node)) {node.forEach(walk); return;}
    if (typeof node === 'string') {texts.push(node); return;}
    if (node.children && typeof node.children.default === 'function') {walk(node.children.default()); return;}
    walk(node.children);
  }
  walk(render(state, []));
  return texts.join('\n');
}

test('empty shared candidates expose the staging read action outside more processing', () => {
  const template = fs.readFileSync('app/templates/index.html', 'utf8');
  const dialog = template.slice(template.indexOf('<!-- Shared BTIH review'), template.indexOf('<!-- Leftover staged candidates'));
  const main = dialog.slice(0, dialog.indexOf('<details'));
  assert.match(main, /sharedRefreshSources/);
  assert.match(main, /refreshSharedCandidateSource\(item\)/);
  assert.match(main, /读取暂存文件/);
  assert.match(main, /没有可审核的视频文件/);
  assert.match(main, /没有新增的待审核文件/);
});

test('workbench group entry opens shared review and keeps group mode after reading an empty source', async () => {
  const workbench = fs.readFileSync('app/static/workbench.js', 'utf8');
  assert.match(workbench, /@click="act\('group-review', item\)">集中审核归属/);
  const h = createUI();
  const opening = h.ui.handleWorkbenchAction('group-review', {code:'target',title:'当前影片'});
  assert.equal(h.ui.sharedResourceReview.show,true);
  assert.equal(h.requests[0].url,'/api/videos/target/shared-resource');
  h.requests[0].resolve(response({success:true,code:'target',related_videos:[source()],candidates:[]}));
  await opening;
  assert.match(dialogTexts(h.ui), /读取暂存文件/);
  const reading = h.ui.refreshSharedCandidateSource(h.ui.sharedRefreshSources.value[0]);
  assert.equal(h.requests[1].url,'/api/videos/source/collection-leftovers/refresh');
  h.requests[1].resolve(response({success:true,scan_completed:true,scanned_candidate_count:1,scanned_candidate_paths:['main.mp4']}));
  await flush();
  h.requests[2].resolve(response({success:true,code:'target',related_videos:[source()],candidates:[candidate()]}));
  await reading;
  assert.equal(h.ui.sharedResourceReview.mode,'group');
  assert.equal(h.ui.sharedResourceReview.candidates[0].name,'main.mp4');
});

test('shared refresh sources include only the current snapshot staging generations', async () => {
  const {ui} = await opened({sources: [source(), source({code: 'retained', resource_id: 7}),
    source({code: 'missing', has_staging: false}), source({code: 'invalid', resource_id: -2}),
    source({code: '', resource_id: 3}), source({code: 'untrusted', has_staging: 'true'})]});
  assert.deepEqual(Array.from(ui.sharedRefreshSources.value, item => [item.code, item.resource_id || 0]),
    [['source', 0], ['retained', 7]]);
});

test('explicit staging read keeps the shared dialog and reloads the target without selecting or publishing', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(ui.sharedResourceReview.loading, true);
  assert.equal(ui.leftoverReview.show, false);
  assert.equal(ui.sharedConfirmationReady.value, false);
  assert.equal(requests[1].url, '/api/videos/source/collection-leftovers/refresh');
  assert.equal(requests[1].options.method, 'POST');
  requests[1].resolve(response({success: true, candidates: [candidate()]}));
  await flush();
  assert.equal(requests[2].url, '/api/videos/target/shared-resource');
  assert.equal(requests[2].options?.method, undefined);
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
  await refresh;
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(ui.sharedResourceReview.loading, false);
  assert.equal(ui.sharedResourceReview.candidates.length, 1);
  assert.deepEqual([...ui.sharedResourceReview.selected_keys], []);
  assert.equal(ui.sharedConfirmationReady.value, false);
  assert.equal(requests.length, 3);
  assert.equal(requests.some(r => /\/(assign|publish-assigned|confirm)(?:\?|$)/.test(r.url)), false);
});

test('staging read invalidates old selection and preview and suppresses duplicate clicks', async () => {
  const {ui, requests} = await opened({items: [candidate()]});
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  ui.openSharedPreview(ui.sharedResourceReview.candidates[0]);
  ui.sharedResourceReview.preview_error = 'old preview failure';
  const refresh = ui.refreshSharedCandidateSource(source());
  await ui.refreshSharedCandidateSource(source());
  await ui.confirmSharedCandidates();
  assert.equal(requests.length, 2);
  assert.deepEqual([...ui.sharedResourceReview.selected_keys], []);
  assert.equal(ui.sharedResourceReview.preview_key, '');
  assert.equal(ui.sharedResourceReview.preview_error, '');
  requests[1].resolve(response({detail: '暂存区不可用'}, {}, 503));
  await refresh;
});

test('failed staging reads remain visible and can be retried without a target reload', async () => {
  const {ui, requests} = await opened();
  const failed = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({detail: '暂存区不可用'}, {}, 503));
  await failed;
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(ui.sharedResourceReview.loading, false);
  assert.match(ui.sharedResourceReview.error, /暂存区不可用/);
  assert.equal(ui.sharedRefreshSources.value.length, 1);
  assert.equal(requests.length, 2);
  const retry = ui.refreshSharedCandidateSource(source());
  assert.equal(ui.sharedResourceReview.error, '');
  requests[2].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0, scanned_candidate_paths: [],
    pending_count: 0, candidates: []}));
  await flush();
  requests[3].resolve(response({success: true, code: 'target', candidates: [], related_videos: [source()]}));
  await retry;
  assert.equal(ui.sharedResourceReview.error, '');
  assert.equal(ui.sharedResourceReview.warning, '');
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.scanned_candidate_count, 0);
});

test('retained staging read preserves the exact resource generation in its request', async () => {
  const retained = source({code: 'old source', resource_id: 7});
  const {ui, requests} = await opened({sources: [retained]});
  const refresh = ui.refreshSharedCandidateSource(retained);
  assert.equal(requests[1].url, '/api/videos/old%20source/collection-leftovers/refresh?resource_id=7');
  requests[1].resolve(response({success: true}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate({source_code: 'old source', resource_id: 7})]}));
  await refresh;
  assert.equal(ui.sharedResourceReview.candidates[0].resource_id, 7);
});

test('unrelated or changed source generations cannot initiate a staging read', async () => {
  const {ui, requests} = await opened();
  for (const invalid of [source({code: 'other'}), source({resource_id: 2}), source({resource_id: -1})]) {
    await ui.refreshSharedCandidateSource(invalid);
  }
  assert.equal(requests.length, 1);
});

test('closing a shared dialog during staging read prevents a late target reload', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  ui.closeSharedResource();
  requests[1].resolve(response({success: true}));
  await refresh;
  assert.equal(requests.length, 2);
  assert.equal(ui.sharedResourceReview.show, false);
  assert.equal(ui.sharedResourceReview.loading, false);
  assert.equal(ui.sharedResourceReview.candidates.length, 0);
});

test('changing targets during staging read prevents a late reload of the earlier target', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  const newer = ui.openSharedResource({code: 'new-target', title: '新影片'});
  requests[2].resolve(response({success: true, code: 'new-target', candidates: [candidate({name: 'new.mp4'})]}));
  await newer;
  requests[1].resolve(response({success: true}));
  await refresh;
  assert.equal(requests.length, 3);
  assert.equal(ui.sharedResourceReview.code, 'new-target');
  assert.equal(ui.sharedResourceReview.candidates[0].name, 'new.mp4');
});

test('a late target snapshot after staging read cannot replace a new target or its loading state', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true}));
  await flush();
  const newer = ui.openSharedResource({code: 'new-target'});
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate({name: 'old.mp4'})]}));
  await refresh;
  assert.equal(ui.sharedResourceReview.code, 'new-target');
  assert.equal(ui.sharedResourceReview.loading, true);
  assert.equal(ui.sharedResourceReview.candidates.length, 0);
  requests[3].resolve(response({success: true, code: 'new-target', candidates: [candidate({name: 'new.mp4'})]}));
  await newer;
  assert.equal(ui.sharedResourceReview.loading, false);
  assert.equal(ui.sharedResourceReview.candidates[0].name, 'new.mp4');
});

test('an empty completed scan is distinguished from unscanned staging and resets on reopening', async () => {
  const {ui, requests} = await opened();
  assert.equal(ui.sharedRefreshSources.value[0].scan_result, null);
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0, scanned_candidate_paths: [],
    pending_count: 0, candidates: []}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [], related_videos: [source()]}));
  await refresh;
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.scanned_candidate_count, 0);
  const reopening = ui.openSharedResource({code: 'target'});
  requests[3].resolve(response({success: true, code: 'target', candidates: [], related_videos: [source()]}));
  await reopening;
  assert.equal(ui.sharedRefreshSources.value[0].scan_result, null);
});

test('physical files with no pending candidates remain distinct from an empty staging scan', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 3, scanned_candidate_paths: ['a.mp4', 'b.mp4', 'c.mp4'],
    pending_count: 0, candidates: []}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [], related_videos: [source()]}));
  await refresh;
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.scanned_candidate_count, 3);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.no_pending, true);
});

test('scan warnings survive the target reload and never imply a completed empty scan', async () => {
  for (const result of [{scan_completed: false, scanned_candidate_count: null, scanned_candidate_paths: null},
    {scan_completed: true, scanned_candidate_count: 0, scanned_candidate_paths: []}]) {
    const {ui, requests} = await opened();
    const refresh = ui.refreshSharedCandidateSource(source());
    requests[1].resolve(response({success: true, ...result,
      candidates: [], warning: '暂存目录读取异常，保留已有记录'}));
    await flush();
    requests[2].resolve(response({success: true, code: 'target', candidates: [], related_videos: [source()],
      warning: '部分旧资源记录不可用'}));
    await refresh;
    assert.match(ui.sharedResourceReview.warning, /暂存目录读取异常/);
    assert.match(ui.sharedResourceReview.warning, /部分旧资源记录不可用/);
    assert.equal(ui.sharedRefreshSources.value[0].scan_result, null);
  }
});

test('a failed target reload cannot show a completed empty result from the earlier scan', async () => {
  const {ui, requests} = await opened();
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0, scanned_candidate_paths: [],
    pending_count: 0, candidates: []}));
  await flush();
  requests[2].resolve(response({detail: '审核记录暂时不可用'}, {}, 503));
  await refresh;
  assert.match(ui.sharedResourceReview.error, /审核记录暂时不可用/);
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result, null);
});

test('matching library records populate a factual hint and reset on reopen and close', async () => {
  const {ui, requests} = await opened({libraryMatches: ['source', 'source', '', null, 4]});
  assert.deepEqual([...ui.sharedResourceReview.same_title_in_library], ['source']);
  const reopen = ui.openSharedResource({code: 'other-target'});
  assert.deepEqual([...ui.sharedResourceReview.same_title_in_library], []);
  requests[1].resolve(response({success: true, code: 'other-target', candidates: [],
    same_title_in_library: ['other-source']}));
  await reopen;
  assert.deepEqual([...ui.sharedResourceReview.same_title_in_library], ['other-source']);
  ui.closeSharedResource();
  assert.deepEqual([...ui.sharedResourceReview.same_title_in_library], []);
});

test('staging reload refreshes matching-library hints without hiding or disabling real candidates', async () => {
  const {ui, requests} = await opened({libraryMatches: ['old-source']});
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 1, scanned_candidate_paths: ['main.mp4'],
    pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()],
    related_videos: [source()], same_title_in_library: ['source']}));
  await refresh;
  assert.deepEqual([...ui.sharedResourceReview.same_title_in_library], ['source']);
  assert.equal(ui.sharedResourceReview.candidates.length, 1);
  assert.equal(ui.sharedRefreshSources.value.length, 1);
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  assert.equal(ui.sharedConfirmationReady.value, true);
  assert.equal(requests.length, 3);
});

test('a completed empty scan disables cached missing candidates and keeps its status visible', async () => {
  const {ui, requests} = await opened({items: [candidate()]});
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0,
    scanned_candidate_paths: [], pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
  await refresh;
  const cached = ui.sharedResourceReview.candidates[0];
  assert.equal(cached.eligible, false);
  assert.match(cached.blocked_reason, /本次暂存目录未读到该文件.*历史记录/);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 1);
  ui.toggleSharedCandidate(cached);
  assert.equal(ui.sharedConfirmationReady.value, false);
  assert.match(dialogTexts(ui), /暂存区没有可审核的视频文件/);
  assert.match(dialogTexts(ui), /历史候选/);
});

test('source actions and scan results render alongside cached candidates', async () => {
  const {ui} = await opened({items: [candidate()]});
  ui.sharedResourceReview.source_reads[JSON.stringify(['source', 0])] = {
    scanned_candidate_count: 0, no_pending: false, missing_count: 1};
  const text = dialogTexts(ui);
  assert.match(text, /来源 source/);
  assert.match(text, /重新读取暂存文件/);
  assert.match(text, /暂存区没有可审核的视频文件/);
});

test('failed refreshes preserve warnings belonging to the retained candidate snapshot', async () => {
  const {ui, requests} = await opened({items: [candidate()], warning: '旧资源快照异常，已跳过1条记录'});
  const refresh = ui.refreshSharedCandidateSource(source());
  assert.match(ui.sharedResourceReview.warning, /旧资源快照异常/);
  requests[1].resolve(response({detail: '暂存文件读取失败'}, {}, 503));
  await refresh;
  assert.match(ui.sharedResourceReview.warning, /旧资源快照异常/);
  assert.match(ui.sharedResourceReview.error, /暂存文件读取失败/);
  assert.equal(ui.sharedResourceReview.candidates.length, 1);
  assert.equal(ui.sharedResourceReview.candidates[0].eligible, true);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result, null);
});

test('missing-file restrictions apply only to the scanned source generation', async () => {
  const sources = [source(), source({resource_id: 7}), source({code: 'other'})];
  const items = [candidate(), candidate({id: 2, candidate_path: 'present.mp4'}),
    candidate({resource_id: 7}), candidate({source_code: 'other'})];
  const {ui, requests} = await opened({sources, items});
  const refresh = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 1,
    scanned_candidate_paths: ['present.mp4'], pending_count: 4, candidates: items}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: items, related_videos: sources}));
  await refresh;
  assert.deepEqual(Array.from(ui.sharedResourceReview.candidates, item => item.eligible), [false, true, true, true]);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 1);
  assert.equal(ui.sharedRefreshSources.value[1].scan_result, null);
  assert.equal(ui.sharedRefreshSources.value[2].scan_result, null);
});

test('a later successful scan restores only eligibility returned by the new snapshot', async () => {
  const {ui, requests} = await opened({items: [candidate()]});
  const missing = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0,
    scanned_candidate_paths: [], pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
  await missing;
  assert.equal(ui.sharedResourceReview.candidates[0].eligible, false);
  const found = ui.refreshSharedCandidateSource(source());
  requests[3].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 1,
    scanned_candidate_paths: ['main.mp4'], pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[4].resolve(response({success: true, code: 'target', candidates: [candidate({eligible: false,
    blocked_reason: '候选已分配给其他影片'})], related_videos: [source()]}));
  await found;
  assert.equal(ui.sharedResourceReview.candidates[0].eligible, false);
  assert.match(ui.sharedResourceReview.candidates[0].blocked_reason, /其他影片/);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 0);
});

test('refreshing a second source cannot revive candidates missing from an earlier source scan', async () => {
  for (const secondSource of [source({code: 'other'}), source({resource_id: 7})]) {
    const sources = [source(), secondSource];
    const items = [candidate(), candidate({id: 2, source_code: secondSource.code,
      resource_id: secondSource.resource_id || 0, candidate_path: 'found.mp4'})];
    const h = await opened({sources, items}), {ui, requests} = h;
    const first = ui.refreshSharedCandidateSource(sources[0]);
    requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0,
      scanned_candidate_paths: [], pending_count: 1, candidates: [items[0]]}));
    await flush();
    requests[2].resolve(response({success: true, code: 'target', candidates: items, related_videos: sources}));
    await first;
    assert.deepEqual(Array.from(ui.sharedResourceReview.candidates, item => item.eligible), [false, true]);
    const second = ui.refreshSharedCandidateSource(sources[1]);
    requests[3].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 1,
      scanned_candidate_paths: ['found.mp4'], pending_count: 1, candidates: [items[1]]}));
    await flush();
    requests[4].resolve(response({success: true, code: 'target', candidates: items, related_videos: sources}));
    await second;
    assert.deepEqual(Array.from(ui.sharedResourceReview.candidates, item => item.eligible), [false, true]);
    assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 1);
    assert.equal(ui.sharedRefreshSources.value[1].scan_result.missing_count, 0);
    ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
    assert.equal(ui.sharedConfirmationReady.value, false);
  }
});

test('failed rereads preserve prior missing-file evidence through errors and later snapshots', async () => {
  for (const failsWithStatus of [true, false]) {
    const {ui, requests} = await opened({items: [candidate()]});
    const first = ui.refreshSharedCandidateSource(source());
    requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0,
      scanned_candidate_paths: [], pending_count: 1, candidates: [candidate()]}));
    await flush();
    requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
    await first;
    const retry = ui.refreshSharedCandidateSource(source());
    assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 1);
    if (failsWithStatus) requests[3].resolve(response({detail: '读取失败'}, {}, 503));
    else {
      requests[3].resolve(response({success: true, scan_completed: false, scanned_candidate_count: null,
        scanned_candidate_paths: null, warning: '读取失败，保留缓存', candidates: [candidate()]}));
      await flush();
      requests[4].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
    }
    await retry;
    assert.equal(ui.sharedResourceReview.candidates[0].eligible, false);
    assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 1);
    ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
    assert.equal(ui.sharedConfirmationReady.value, false);
  }
});

test('only a successful reread finding the missing path replaces its scan restriction', async () => {
  const {ui, requests} = await opened({items: [candidate()]});
  const first = ui.refreshSharedCandidateSource(source());
  requests[1].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 0,
    scanned_candidate_paths: [], pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[2].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
  await first;
  assert.equal(ui.sharedResourceReview.candidates[0].eligible, false);
  const found = ui.refreshSharedCandidateSource(source());
  requests[3].resolve(response({success: true, scan_completed: true, scanned_candidate_count: 1,
    scanned_candidate_paths: ['main.mp4'], pending_count: 1, candidates: [candidate()]}));
  await flush();
  requests[4].resolve(response({success: true, code: 'target', candidates: [candidate()], related_videos: [source()]}));
  await found;
  assert.equal(ui.sharedResourceReview.candidates[0].eligible, true);
  assert.equal(ui.sharedRefreshSources.value[0].scan_result.missing_count, 0);
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  assert.equal(ui.sharedConfirmationReady.value, true);
});
