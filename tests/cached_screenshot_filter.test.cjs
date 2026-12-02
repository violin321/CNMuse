const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createUI} = require('./helpers/ui_harness.cjs');
const params = request => new URL(request.url, 'http://localhost').searchParams;

test('cache filter defaults off, resets page, composes with other dimensions and toggles off', async () => {
  const h = createUI(), {ui, requests} = h;
  assert.equal(ui.videoFilter.screenshot_cache, 'all');
  Object.assign(ui.videoFilter, {actor: 'Test actor', studio_id: 7, q: 'tx1001', page: 4});
  const loading = ui.toggleCachedScreenshotsFilter();
  assert.equal(params(requests[0]).get('screenshot_cache'), 'cached');
  assert.equal(params(requests[0]).get('page'), '1');
  assert.equal(params(requests[0]).get('actor'), 'Test actor');
  assert.equal(params(requests[0]).get('studio_id'), '7');
  assert.equal(params(requests[0]).get('q'), 'tx1001');
  await h.settle({videos: [], total: 0}); await loading;
  const next = ui.fetchVideos(2);
  assert.equal(params(requests[1]).get('screenshot_cache'), 'cached');
  await h.settle(); await next;
  const off = ui.toggleCachedScreenshotsFilter();
  assert.equal(params(requests[2]).get('screenshot_cache'), 'all');
  await h.settle(); await off;
});

test('cache filter participates in paging and stale-request keys in both views', async () => {
  for (const mode of ['list', 'grid']) {
    const h = createUI(), {ui, requests} = h;
    ui.setVideoViewMode(mode);
    const unfiltered = ui.fetchVideos(3);
    const cached = ui.toggleCachedScreenshotsFilter();
    assert.equal(requests[0].options.signal.aborted, true);
    assert.equal(params(requests[1]).get('screenshot_cache'), 'cached');
    await h.settle({videos: [{code: 'only-cached'}], total: 2});
    await unfiltered; await cached;
    const next = ui.fetchVideos(2);
    assert.equal(params(requests[2]).get('screenshot_cache'), 'cached');
    assert.equal(params(requests[2]).get('page'), '2');
    await h.settle(); await next;
    const off = ui.toggleCachedScreenshotsFilter();
    assert.equal(params(requests[3]).get('screenshot_cache'), 'all');
    await h.settle(); await off;
  }
});

test('cache filter is an active condition, reset clears it, quick status preserves it', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.videoFilter.screenshot_cache = 'cached';
  assert.equal(ui.isFiltered.value, true);
  ui.selectQuickStatus('in_emby');
  assert.equal(params(requests[0]).get('screenshot_cache'), 'cached');
  await h.settle();
  ui.resetFilters();
  assert.equal(ui.videoFilter.screenshot_cache, 'all');
  assert.equal(ui.isFiltered.value, false);
  await h.settle();
});

test('opening a specific recent work or actor library clears the cache restriction', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.videoFilter.screenshot_cache = 'cached';
  const opening = ui.openRecentVideo({code: 'tx1001'});
  assert.equal(params(requests[0]).get('screenshot_cache'), 'all');
  await h.settle(); await opening;
  ui.videoFilter.screenshot_cache = 'cached';
  ui.actorProfile.data = {actor: {name: 'Test'}};
  ui.openActorProfileLibrary('tx1002');
  assert.equal(ui.videoFilter.screenshot_cache, 'all');
  await h.settle();
});

test('toolbar exposes a labelled keyboard-accessible pressed-state toggle outside either results view', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/templates/index.html'), 'utf8');
  const button = html.match(/<button[^>]*@click="toggleCachedScreenshotsFilter"[\s\S]*?<\/button>/)[0];
  assert.match(button, /type="button"/);
  assert.match(button, /:aria-pressed="videoFilter.screenshot_cache === 'cached'"/);
  assert.match(button, /已缓存截图/);
  assert.match(button, /可与其他筛选叠加/);
});
