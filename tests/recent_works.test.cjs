const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response} = require('./helpers/ui_harness.cjs');

test('recent works coalesce reads and do not load the full followed-actor catalog', async () => {
  const {ui, requests} = createUI();
  const first = ui.fetchSubscribedActors({recentOnly: true});
  const second = ui.fetchRecentSubscribedVideos();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/videos/recent-subscribed?limit=3');
  requests[0].resolve(response({videos: [{id: 1, code: 'tx4938', publish_time: '2026-09-22'}]}));
  await first; await second;
  assert.equal(ui.recentSubscribedVideos.value[0].code, 'tx4938');
  assert.equal(ui.allSubscribedActors.value.length, 0);
  assert.equal(ui.recentVideosLoading.value, false);
});

test('recent work failure preserves content, surfaces retry, and clears error on recovery', async () => {
  const {ui, requests} = createUI();
  ui.recentSubscribedVideos.value = [{id: 1}];
  const first = ui.fetchRecentSubscribedVideos();
  requests[0].resolve(response({}, {}, 500)); assert.equal(await first, false);
  assert.equal(ui.recentSubscribedVideos.value[0].id, 1);
  assert.match(ui.recentVideosError.value, /重试/);
  const retry = ui.fetchRecentSubscribedVideos(); requests[1].resolve(response({videos: []}));
  assert.equal(await retry, true);
  assert.equal(ui.recentVideosError.value, '');
  assert.equal(ui.recentSubscribedVideos.value.length, 0);
});

test('opening a recent work clears incompatible library filters and opens the work, not actor', async () => {
  const {ui, requests} = createUI();
  Object.assign(ui.videoFilter, {actor: '其他艺人', studio_id: 9, page: 5,
    media_type: 'collection', pipeline_status: 'subscription_pending',
    subscription_stage: 'mdc_failed', status: 'failed', emby_status: 'in_emby', date_range: '7d'});
  const opening = ui.openRecentVideo({code: 'tx4938'});
  assert.equal(ui.currentTab.value, 'videos');
  const params = new URL(requests[0].url, 'http://localhost').searchParams;
  assert.equal(params.get('q'), 'tx4938');
  assert.equal(params.get('page'), '1');
  assert.equal(params.has('actor'), false);
  assert.equal(params.has('studio_id'), false);
  for (const field of ['media_type','pipeline_status','subscription_stage','status','emby_status','date_range']) assert.equal(params.get(field), 'all');
  requests[0].resolve(response({videos: [{code: 'tx4938'}], total: 1})); await opening;
  assert.equal(ui.videos.value[0].code, 'tx4938');
});

test('clearing video search cancels debounce, keeps filters, restores focus and rejects late results', async () => {
  const h = createUI(), {ui, requests} = h;
  let focused = 0; ui.videoSearchInput.value = {focus() {focused++;}};
  Object.assign(ui.videoFilter, {actor: '甲', studio_id: 2, q: 'old'});
  const stale = ui.fetchVideos(4);
  ui.videoFilter.q = 'new'; ui.debounceFetchVideos();
  const cleared = ui.clearVideoSearch();
  assert.equal(ui.videoFilter.q, ''); assert.equal(focused, 1);
  assert.equal([...h.timers.values()].some(t => t.delay === 220), false);
  assert.equal(requests[0].options.signal.aborted, true);
  const params = new URL(requests[1].url, 'http://localhost').searchParams;
  assert.equal(params.get('actor'), '甲'); assert.equal(params.get('studio_id'), '2');
  assert.equal(params.get('page'), '1'); assert.equal(params.has('q'), false);
  requests[1].resolve(response({videos: [{code: 'correct'}], total: 1})); await cleared;
  requests[0].resolve(response({videos: [{code: 'stale'}], total: 3})); await stale;
  assert.equal(ui.videos.value[0].code, 'correct'); assert.equal(ui.videoTotal.value, 1);
});

test('directory reconcile status keeps progress but leaves timestamps to the profile', () => {
  const {ui} = createUI();
  assert.equal(ui.reconcileStatusText({last_reconciled_at: '2026-09-22T12:00:00'}), '已完成全量对账');
  assert.equal(ui.reconcileStatusText({reconcile_status: 'running'}), '全量对账进行中');
});
