const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');
const tasks = (id, total = 1) => response({tasks: [{id, video_code: 'v' + id}], total});
const videos = code => response({videos: [{code}], total: 1});

test('tasks reject late results and stale failures without touching selection or loading', async () => {
  const h = createUI(), {ui, requests} = h;
  const old = ui.fetchTasks(1);
  ui.taskFilter.q = 'new';
  const next = ui.fetchTasks(2);
  assert.equal(requests[0].options.signal.aborted, true);
  requests[1].resolve(tasks(2)); await next;
  ui.toggleTaskSelection(2);
  requests[0].resolve(tasks(1, 1185)); await old;
  assert.equal(ui.tasks.value[0].id, 2);
  assert.equal(ui.taskTotal.value, 1);
  assert.equal(ui.selectedTaskIds.has(2), true);
  const stale = ui.fetchTasks(3), latest = ui.fetchTasks(4);
  requests[2].reject(new Error('old failure')); await stale;
  assert.equal(ui.taskLoading.value, true);
  assert.equal(ui.taskError.value, '');
  requests[3].resolve(tasks(4)); await latest;
});

test('typing invalidates task results before debounce and Enter cancels the timer', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.tasks.value = [{id: 9}];
  const old = ui.fetchTasks(3);
  ui.taskFilter.q = 'new'; ui.debounceFetchTasks();
  requests[0].resolve(tasks(1)); await old;
  assert.equal(ui.taskFilter.page, 1);
  assert.equal(ui.tasks.value[0].id, 9);
  assert.equal(ui.taskLoading.value, true);
  ui.toggleTaskSelection(9); assert.equal(ui.selectedTaskCount.value, 0);
  const entered = ui.fetchTasks(1);
  assert.equal([...h.timers.values()].some(t => t.delay === 250), false);
  requests[1].resolve(tasks(2)); await entered;
});

test('task failure retains prior content but disables bulk actions; retry recovers', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.tasks.value = [{id: 9}];
  const first = ui.fetchTasks(); requests[0].resolve(response({}, {}, 500)); await first;
  assert.equal(ui.tasks.value[0].id, 9); assert.match(ui.taskError.value, /重试/);
  ui.toggleAllVisibleTasks(); await ui.batchDeleteTasks();
  assert.equal(ui.selectedTaskCount.value, 0); assert.equal(requests.length, 1);
  const retry = ui.fetchTasks(); requests[1].resolve(tasks(10)); await retry;
  assert.equal(ui.taskError.value, ''); assert.equal(ui.taskLoading.value, false);
});

test('same task query coalesces; preserved selection is pruned to current rows', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.selectedTaskIds.add(1); ui.selectedTaskIds.add(2);
  const first = ui.fetchTasks(2, {clearSelection: false});
  await ui.fetchTasks(2, {clearSelection: false});
  assert.equal(requests.length, 1);
  requests[0].resolve(tasks(2)); await first;
  assert.deepEqual([...ui.selectedTaskIds], [2]);
  const changed = ui.fetchTasks(2); ui.taskFilter.actor = 'different';
  requests[1].resolve(tasks(3)); await changed;
  assert.equal(ui.tasks.value[0].id, 2);
});

test('videos reject results in the debounce window and deduplicate current requests', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.videos.value = [{code: 'kept'}];
  const old = ui.fetchVideos(3);
  ui.videoFilter.q = 'new'; ui.debounceFetchVideos();
  requests[0].resolve(videos('old')); await old;
  assert.equal(ui.videos.value[0].code, 'kept'); assert.equal(ui.videoLoading.value, true);
  const next = h.fire(220); await ui.fetchVideos(1);
  assert.equal(requests.length, 2);
  requests[1].resolve(videos('new')); await next;
  assert.equal(ui.videos.value[0].code, 'new');
  const newer = ui.fetchVideos(2); ui.videoFilter.studio_id = 2;
  requests[2].resolve(videos('wrong studio')); await newer;
  assert.equal(ui.videos.value[0].code, 'new');
});

test('video Enter clears debounce; stale failure cannot clear newer loading or show a toast', async () => {
  const h = createUI(), {ui, requests} = h;
  const old = ui.fetchVideos(); ui.videoFilter.q = 'new'; ui.debounceFetchVideos();
  const entered = ui.fetchVideos(1);
  assert.equal([...h.timers.values()].some(t => t.delay === 220), false);
  requests[0].reject(new Error('stale')); await old;
  assert.equal(ui.videoLoading.value, true); assert.equal(ui.toasts.value.length, 0);
  requests[1].resolve(videos('new')); await entered;
});

test('first paint reads current directory, recent three works, stats, version, jobs and notifications', async () => {
  const h = createUI(); await h.mount();
  assert.equal(h.requests.length, 6);
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/notifications?')).length, 1);
  assert.ok(h.requests.some(r => r.url === '/api/videos/recent-subscribed?limit=3'));
  assert.equal(h.requests.filter(r => r.url !== '/api/videos/recent-subscribed?limit=3' && /^\/api\/(videos|tasks|logs|settings|account|studios)(\?|\/|$)/.test(r.url)).length, 0);
  await h.settle();
  assert.ok([...h.timers.values()].some(t => t.delay === 30000));
  assert.ok(![...h.timers.values()].some(t => t.delay === 10000 || t.delay === 3000));
});

test('navigation lazily loads lists and preserves video filters/page, metadata and unsaved settings', async () => {
  const h = createUI(), {ui} = h; await h.mount(); await h.settle();
  ui.videoFilter.q = 'test'; ui.videoFilter.page = 3;
  await h.tab('videos');
  const query = new URLSearchParams(h.pending('/api/videos?')[0].url.split('?')[1]);
  assert.equal(query.get('q'), 'test'); assert.equal(query.get('page'), '3');
  assert.equal(h.pending('/api/settings').length, 1);
  await h.settle(r => r.url === '/api/settings' ? {base_url: 'https://saved.test'} : {});
  ui.settings.value.base_url = 'https://unsaved.test';
  await h.tab('settings'); await h.settle(); await h.tab('tasks'); await h.settle();
  await h.tab('videos'); await h.settle(); await h.tab('settings');
  assert.equal(h.requests.filter(r => r.url === '/api/settings').length, 1);
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/studios?')).length, 1);
  assert.equal(ui.settings.value.base_url, 'https://unsaved.test');
});

test('failed lazy settings read can be retried and saving before load makes no write', async () => {
  const h = createUI(); await h.mount(); await h.settle(); await h.tab('settings');
  const failed = h.pending('/api/settings')[0]; failed.resolve(response({}, {}, 500)); await flush();
  assert.equal(h.ui.settingsLoaded.value, false);
  assert.equal(await h.ui.saveSettings(), false);
  assert.equal(h.requests.filter(r => r.options?.method === 'POST').length, 0);
  const retry = h.ui.fetchSettings(); h.pending('/api/settings')[0].resolve(response({base_url: 'retry'})); await retry;
  assert.equal(h.ui.settingsLoaded.value, true);
});

test('idle polling is 30s, active is 3s; request completion governs the next tick', async () => {
  const h = createUI(); await h.mount(); await h.settle();
  const poll = h.fire(30000);
  assert.equal(h.pending('/api/jobs?').length, 1);
  assert.ok(![...h.timers.values()].some(t => [3000, 30000].includes(t.delay)));
  await h.visible(true); assert.equal(h.pending('/api/jobs?').length, 1);
  await h.settle(r => r.url.startsWith('/api/jobs?') ? {jobs: [{id: 1, status: 'running'}], summary: {running: 1}} : {});
  await poll;
  assert.ok([...h.timers.values()].some(t => t.delay === 3000));
});

test('queued actions wake idle polling immediately and track the exact job', async () => {
  const h = createUI(); await h.mount(); await h.settle();
  const action = h.ui.triggerRefreshActors();
  h.pending('/api/actors/refresh-all')[0].resolve(response({success: true, job_id: 70, message: 'queued'})); await action; await flush();
  assert.equal(h.pending('/api/jobs?').length, 1);
  assert.equal(h.pending('/api/jobs/70').length, 1);
  assert.equal(h.ui.trackedJobs.value[0].id, 70);
  assert.ok(![...h.timers.values()].some(t => t.delay === 30000));
});

test('logs poll only in view; hidden page pauses timers, resumes and unmount never reschedules', async () => {
  const h = createUI(); await h.mount(); await h.settle();
  await h.tab('logs'); await h.settle([]);
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/logs')).length, 1);
  assert.ok([...h.timers.values()].some(t => t.delay === 10000));
  await h.tab('actors'); await h.settle();
  assert.ok(![...h.timers.values()].some(t => t.delay === 10000));
  await h.visible(false);
  assert.ok(![...h.timers.values()].some(t => [10000, 3000, 30000].includes(t.delay)));
  await h.visible(true);
  assert.equal(h.pending('/api/jobs?').length, 1);
  await h.unmount(); await h.settle();
  assert.ok(![...h.timers.values()].some(t => [10000, 3000, 30000].includes(t.delay)));
});

test('job completion invalidates in-flight metadata and refetches, but only current view', async () => {
  const h = createUI(); await h.mount();
  await h.settle(r => r.url.startsWith('/api/jobs?') ? {jobs: [{id: 1, status: 'running'}], summary: {running: 1}} : {});
  await h.tab('videos');
  const studio = h.pending('/api/studios?')[0];
  const jobRead = h.ui.fetchJobs();
  h.pending('/api/jobs?')[0].resolve(response({jobs: [{id: 1, status: 'success', job_type: 'sync_actor'}], summary: {}})); await jobRead;
  studio.resolve(response({studios: [{id: 1, name: 'old'}]})); await flush();
  assert.equal(h.pending('/api/studios?').length, 1);
  assert.equal(h.requests.filter(r => r.url.startsWith('/api/tasks') || r.url.startsWith('/api/logs')).length, 0);
  h.pending('/api/studios?')[0].resolve(response({studios: [{id: 1, name: 'new'}]})); await flush();
  assert.equal(h.ui.studios.value[0].name, 'new');
});

const logResponse = (ids, first, last, reset = false) => response(ids.map(id => ({id, message: 'log ' + id})), {
  'x-log-first-id': String(first), 'x-log-last-id': String(last), 'x-log-reset': String(reset),
});
test('logs use global cursor, merge in order, avoid unchanged renders and trim retention', async () => {
  const h = createUI(), {ui, requests} = h;
  let read = ui.fetchLogs(); requests.at(-1).resolve(logResponse([2, 1], 1, 3)); await read;
  const before = ui.logs.value;
  read = ui.fetchLogs(); assert.match(requests.at(-1).url, /after_id=3/);
  requests.at(-1).resolve(logResponse([], 1, 4)); await read;
  assert.equal(ui.logs.value, before);
  read = ui.fetchLogs(); assert.match(requests.at(-1).url, /after_id=4/);
  requests.at(-1).resolve(logResponse([6, 5], 2, 6)); await read;
  assert.deepEqual(Array.from(ui.logs.value, r => r.id), [6, 5, 2]);
});

test('failed log-scope switch retries a full read and stale responses cannot leak in', async () => {
  const h = createUI(), {ui, requests} = h;
  let read = ui.fetchLogs(); requests.at(-1).resolve(logResponse([2], 1, 2)); await read;
  const old = ui.fetchLogs(); ui.includeLegacyLogs.value = true;
  read = ui.fetchLogs(); requests.at(-1).resolve(response({}, {}, 500)); await read;
  read = ui.fetchLogs(); assert.ok(!requests.at(-1).url.includes('after_id'));
  requests.at(-1).resolve(logResponse([3, 2, 1], 1, 3)); await read;
  requests[1].resolve(logResponse([9], 1, 9)); await old;
  assert.deepEqual(Array.from(ui.logs.value, r => r.id), [3, 2, 1]);
});

test('logs handle restore, clear during pending read and bound burst history', async () => {
  const h = createUI(), {ui, requests} = h;
  let read = ui.fetchLogs(); requests.at(-1).resolve(logResponse([10], 1, 10)); await read;
  read = ui.fetchLogs(); requests.at(-1).resolve(logResponse([1], 1, 1, true)); await read;
  assert.deepEqual(Array.from(ui.logs.value, r => r.id), [1]);
  read = ui.fetchLogs();
  const pending = requests.at(-1), cleared = ui.clearLogs();
  requests.at(-1).resolve(response({success: true})); await cleared;
  pending.resolve(logResponse([11], 1, 11)); await read;
  assert.equal(ui.logs.value.length, 0);
  read = ui.fetchLogs(); assert.ok(!requests.at(-1).url.includes('after_id'));
  requests.at(-1).resolve(logResponse(Array.from({length: 310}, (_, i) => 310 - i), 1, 310)); await read;
  assert.equal(ui.logs.value.length, 300);
  read = ui.fetchLogs(); requests.at(-1).resolve(logResponse([], 0, 0, true)); await read;
  assert.equal(ui.logs.value.length, 0);
});

test('thumbnail URL policies preserve full profile quality and refresh invalidates failures', async () => {
  const h = createUI(), {ui, requests} = h;
  const actor = {id: 1, cover_url: 'https://madouqu.com/cover.jpg'};
  ui.actorProfile.data = {actor}; ui.allSubscribedActors.value = [actor];
  assert.match(ui.getActorPortraitUrl(actor), /size=avatar/);
  assert.match(ui.actorPortraitUrl.value, /size=card/);
  const old = ui.getActorPortraitUrl(actor);
  ui.actorImageError({target: {getAttribute: () => old}});
  assert.equal(ui.getActorPortraitUrl(actor), '');
  const refreshed = ui.refreshCover(actor); requests.at(-1).resolve(response({success: true})); await refreshed;
  assert.match(ui.getActorPortraitUrl(actor), /size=avatar&v=/);
  assert.notEqual(ui.getActorPortraitUrl(actor), old);
});
