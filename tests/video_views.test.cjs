// Run with: node --test tests/video_views.test.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const {withModules} = require('./helpers/load_modules.cjs');
const source = withModules(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'));
function createView(savedMode) {
  let ui;
  const store = new Map([['cnmuse_video_view_mode', savedMode]]);
  const ctx = {
    Vue: {
      ref: value => ({value}), reactive: value => value,
      computed: fn => ({get value() {return fn();}}),
      watch: () => {}, onMounted: () => {},
      createApp: options => ({mount() {ui = options.setup();}}),
    },
    localStorage: {getItem: key => store.get(key), setItem: (key,value) => store.set(key,value)},
    console: {log() {}},
    fetch() {throw new Error('Unexpected request');},
    AbortController, URLSearchParams, setTimeout, clearTimeout,
  };
  vm.runInNewContext(source, ctx);
  return {ui, store};
}
test('grid is default, invalid stored values fall back, list preference persists', () => {
  for (const saved of [undefined, 'bogus', 'grid']) assert.equal(createView(saved).ui.videoViewMode.value, 'grid');
  const {ui,store} = createView('list');
  assert.equal(ui.videoViewMode.value, 'list');
  ui.setVideoViewMode('grid');
  assert.equal(store.get('cnmuse_video_view_mode'), 'grid');
  ui.setVideoViewMode('unknown');
  assert.equal(ui.videoViewMode.value, 'grid');
});
test('selection only works in list mode and returning to grid clears it', async () => {
  const {ui} = createView();
  ui.videos.value = [{code:'one'},{code:'two'}];
  ui.toggleVideoSelection('one');
  ui.toggleAllVisibleVideos();
  assert.equal(ui.selectedVideoCount.value,0);
  ui.setVideoViewMode('list');
  ui.toggleVideoSelection('one');
  assert.equal(ui.selectedVideoCount.value,1);
  ui.toggleAllVisibleVideos();
  assert.equal(ui.selectedVideoCount.value,2);
  assert.equal(ui.allVisibleVideosSelected.value,true);
  ui.toggleAllVisibleVideos();
  assert.equal(ui.selectedVideoCount.value,0);
  ui.toggleVideoSelection('one');
  ui.setVideoViewMode('grid');
  assert.equal(ui.selectedVideoCount.value,0);
  // Even stale/injected selection cannot submit batches in poster mode.
  ui.selectedVideoCodes.add('one');
  await ui.batchPushVideos();
});
test('busy/loading lists cannot change selection or submit a duplicate batch', async () => {
  const {ui} = createView('list');
  ui.videos.value=[{code:'one'}];
  ui.videoLoading.value=true;
  ui.toggleAllVisibleVideos();
  ui.toggleVideoSelection('one');
  assert.equal(ui.selectedVideoCount.value,0);
  ui.videoLoading.value=false;
  ui.toggleVideoSelection('one');
  ui.videoBatchBusy.value=true;
  ui.toggleVideoSelection('one');
  ui.setVideoViewMode('grid');
  assert.equal(ui.selectedVideoCount.value,1);
  assert.equal(ui.videoViewMode.value,'list');
  await ui.batchPushVideos();
});
