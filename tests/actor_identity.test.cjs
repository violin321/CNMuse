const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const { withModules } = require('./helpers/load_modules.cjs');
const source = withModules(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'));
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
const actor = (id, name, extra = {}) => ({ id, name, canonical_actor_id: id, identity_revision: 'group-' + id,
  identity_sources: [{ id, name, video_count: 3 }], ...extra });
function createUI(fetch) {
  let ui;
  const calls = [];
  const ctx = {
    Vue: { ref: value => ({ value }), reactive: value => value, computed: fn => ({ get value() { return fn(); } }),
      watch() {}, onMounted() {}, createApp: options => ({ mount() { ui = options.setup(); }, component() {} }) },
    localStorage: { getItem() {}, setItem() {} }, sessionStorage: { getItem() {}, setItem() {} },
    console: { log() {}, error() {} }, AbortController, URLSearchParams, URL,
    setTimeout() {}, clearTimeout() {},
    window: { location: { href: 'http://test.local/?actor=1', origin: 'http://test.local', search: '?actor=1' },
      history: { pushState() {}, replaceState() {} }, scrollTo() {} },
    fetch: async (url, options) => {
      calls.push({ url, options });
      return await fetch?.(url, options) || response({});
    }
  };
  vm.runInNewContext(source, ctx);
  ui.actorProfile.id = 1;
  ui.actorProfile.data = { actor: actor(1, '梓怡') };
  return { ui, calls, ctx };
}
function ready(ui) {
  ui.actorIdentity.show = true;
  ui.actorIdentity.actor = actor(1, '梓怡');
  ui.selectActorIdentityTarget(actor(2, '梓怡学妹'));
}
const preview = { source_actor: actor(2, '梓怡学妹'), target_actor: actor(1, '梓怡'),
  source_sources: [{ id: 2, name: '梓怡学妹' }], target_sources: [{ id: 1, name: '梓怡' }],
  source_video_count: 5, target_video_count: 4, overlap_video_count: 2, merged_video_count: 7,
  subscription: { is_subscribed: true, subscription_start_date: 'all' }, external_profile_conflict: true,
  review_revision: 'review-exact-snapshot' };

test('opening identity reads current group without submitting writes', async () => {
  const group = actor(1, '梓怡', { aliases: ['梓怡学妹'], source_count: 2 });
  const { ui, calls } = createUI(url => response({ success: true, actor: group }));
  await ui.openActorIdentity();
  assert.equal(ui.actorIdentity.actor.name, '梓怡');
  assert.equal(ui.actorIdentity.show, true);
  assert.equal(ui.actorIdentityReady.value, false);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/actors/1/identity');
  assert.equal(calls[0].options, undefined);
});

test('opening an alias profile changes to canonical identity without calling retired external routes', async () => {
  let replacedUrl = '';
  const { ui, calls, ctx } = createUI(url => response(url.includes('/profile?')
    ? { actor: actor(1, '梓怡') } : { profile: null }));
  ctx.window.history.replaceState = (_, __, url) => { replacedUrl = String(url); };
  ui.actorProfile.id = 2;
  await ui.fetchActorProfile();
  assert.equal(ui.actorProfile.id, 1);
  assert.match(replacedUrl, /actor=1/);
  assert.ok(!calls.some(call => call.url.includes('/external-data')));
});

test('source search includes original names and deduplicates canonical identities', async () => {
  const { ui, calls } = createUI(() => response({ actors: [
    actor(1, '梓怡'), { id: 9, name: '梓怡旧名', canonical_actor_id: 1, canonical_name: '梓怡' },
    { id: 2, name: '梓怡学妹', canonical_actor_id: 2, canonical_name: '梓怡学妹' },
    { id: 8, name: '学妹旧名', canonical_actor_id: 2, canonical_name: '梓怡学妹' }
  ] }));
  ready(ui); ui.actorIdentity.query = '梓怡';
  await ui.searchActorIdentity();
  assert.equal(new URLSearchParams(calls[0].url.split('?')[1]).get('include_aliases'), 'true');
  assert.equal(ui.actorIdentity.candidates.length, 1);
  assert.equal(ui.actorIdentity.candidates[0].id, 2);
  assert.equal(ui.actorIdentity.target, null);
});

test('late search response cannot restore candidates after input changes', async () => {
  let resolve;
  const { ui, calls } = createUI(() => new Promise(done => resolve = done));
  ready(ui); ui.actorIdentity.query = '梓怡';
  const pending = ui.searchActorIdentity();
  ui.actorIdentity.query = '其他'; ui.resetActorIdentitySearch();
  assert.equal(calls[0].options.signal.aborted, true);
  resolve(response({ actors: [actor(2, '过期')] })); await pending;
  assert.equal(ui.actorIdentity.candidates.length, 0);
  assert.equal(ui.actorIdentity.searched, false);
});

test('preview preserves current main name by directing the other group into it', async () => {
  const { ui, calls } = createUI(() => response({ success: true, preview }));
  ready(ui);
  assert.equal(ui.actorIdentityReady.value, false);
  await ui.previewActorIdentity();
  assert.equal(calls[0].url, '/api/actors/2/identity/preview');
  assert.deepEqual(JSON.parse(calls[0].options.body), { target_actor_id: 1 });
  assert.equal(ui.actorIdentity.preview.merged_video_count, 7);
  assert.equal(ui.actorIdentityReady.value, true);
  assert.equal(calls.filter(call => call.url.endsWith('/merge')).length, 0);
});

test('changing main display name invalidates preview and reverses merge direction', async () => {
  const { ui, calls } = createUI(() => response({ success: true, preview }));
  ready(ui); await ui.previewActorIdentity();
  ui.selectActorIdentityPrimary('target');
  assert.equal(ui.actorIdentity.preview, null);
  assert.equal(ui.actorIdentityReady.value, false);
  await ui.previewActorIdentity();
  assert.equal(calls[1].url, '/api/actors/1/identity/preview');
  assert.equal(JSON.parse(calls[1].options.body).target_actor_id, 2);
});

test('closing while preview is loading prevents its late response restoring confirmation', async () => {
  let resolve;
  const { ui } = createUI(() => new Promise(done => resolve = done));
  ready(ui);
  const pending = ui.previewActorIdentity();
  ui.closeActorIdentity();
  resolve(response({ success: true, preview })); await pending;
  assert.equal(ui.actorIdentity.show, false);
  assert.equal(ui.actorIdentity.preview, null);
  assert.equal(ui.actorIdentityReady.value, false);
});

test('confirmation sends reviewed revision once and refreshes all dependent views', async () => {
  let resolve;
  const { ui, calls } = createUI((url, options) => {
    if (url.endsWith('/merge')) return new Promise(done => resolve = done);
    if (url.includes('/profile?')) return response({ actor: actor(1, '梓怡') });
    if (url.includes('/api/actors?')) return response({ actors: [], total: 0, facets: {} });
    return response({});
  });
  ready(ui); ui.actorIdentity.preview = preview;
  const pending = ui.confirmActorIdentity();
  await ui.confirmActorIdentity();
  assert.equal(calls.filter(call => call.url.endsWith('/merge')).length, 1);
  assert.equal(ui.actorIdentity.saving, true);
  ui.closeActorIdentity(); assert.equal(ui.actorIdentity.show, true);
  assert.deepEqual(JSON.parse(calls[0].options.body), { target_actor_id: 1, review_revision: 'review-exact-snapshot' });
  resolve(response({ success: true, actor: actor(1, '梓怡') })); await pending;
  assert.equal(ui.actorIdentity.show, false);
  assert.equal(ui.workbenchRevision.value, 1);
  assert.ok(calls.some(call => call.url === '/api/stats'));
  assert.ok(calls.some(call => call.url === '/api/videos/actors'));
  assert.equal(calls.some(call => /\/sync|\/subscribe|\/transfer|\/download/.test(call.url)), false);
});

test('conflicting reviewed revision removes confirmation until fresh identity is read', async () => {
  const { ui } = createUI(() => response({ detail: 'changed' }, 409));
  ready(ui); ui.actorIdentity.preview = preview;
  await ui.confirmActorIdentity();
  assert.equal(ui.actorIdentity.actor, null);
  assert.equal(ui.actorIdentity.preview, null);
  assert.equal(ui.actorIdentityReady.value, false);
  assert.match(ui.actorIdentity.error, /重新读取身份/);
  assert.equal(ui.actorIdentity.saving, false);
});

test('non-root detach is a local preview and confirmation uses group revision', async () => {
  const { ui, calls } = createUI(() => response({ detail: 'changed' }, 409));
  ready(ui);
  ui.actorIdentity.actor = actor(1, '梓怡', { identity_sources: [{ id: 1, name: '梓怡' }, { id: 2, name: '梓怡学妹' }] });
  ui.previewActorIdentityDetach({ id: 1, name: '梓怡' });
  assert.equal(ui.actorIdentity.preview, null);
  ui.previewActorIdentityDetach({ id: 2, name: '梓怡学妹' });
  assert.equal(calls.length, 0);
  assert.equal(ui.actorIdentityReady.value, true);
  await ui.confirmActorIdentity();
  assert.equal(calls[0].url, '/api/actors/2/identity/detach');
  assert.deepEqual(JSON.parse(calls[0].options.body), { review_revision: 'group-1' });
});

test('failed saves keep reviewed selection available for explicit retry', async () => {
  const { ui } = createUI(() => response({ detail: '服务暂时不可用' }, 503));
  ready(ui); ui.actorIdentity.preview = preview;
  await ui.confirmActorIdentity();
  assert.equal(ui.actorIdentity.preview.review_revision, 'review-exact-snapshot');
  assert.equal(ui.actorIdentityReady.value, true);
  assert.match(ui.actorIdentity.error, /暂时不可用/);
});

test('aliases and group counters do not add overlapping source video totals', () => {
  const { ui } = createUI();
  const group = actor(1, '梓怡', { aliases: ['梓怡', '梓怡学妹', '梓怡学妹'], source_count: 2,
    video_count: 200, identity_sources: [{ id: 1, video_count: 100 }, { id: 2, video_count: 100 }], library_video_count: 7 });
  assert.equal(ui.actorIdentitySourceCount(group), 2);
  assert.equal(ui.actorIdentityAliases(group).join('、'), '梓怡学妹');
  assert.equal(ui.actorIdentitySourceUrl({ tag_url: 'javascript:alert(1)' }), '');
  const template = fs.readFileSync(path.join(__dirname, '../app/templates/index.html'), 'utf8');
  assert.match(template, /去重后 \{\{ actorIdentity\.preview\.merged_video_count \}\} 部/);
  assert.match(template, /aria-labelledby="actor-identity-title"/);
  assert.match(template, /v-if="actorIdentitySourceCount\(actor\) > 1"/);
});

test('following an identity tracks every source backfill and sync job by source name', async () => {
  const jobs = [{ id: 12, name: '梓怡', status: 'queued', duplicate: false },
    { id: 14, name: '梓怡学妹', status: 'running', duplicate: true }];
  const backfillJobs = [{ id: 11, name: '梓怡', status: 'queued', duplicate: false },
    { id: 13, name: '梓怡学妹', status: 'queued', duplicate: false }];
  const { ui } = createUI((url, options) => url.endsWith('/subscribe')
    ? response({ success: true, name: '梓怡', source_count: 2, subscription_start_date: 'all',
      job_id: 12, backfill_job_id: 11, jobs, backfill_jobs: backfillJobs })
    : url.startsWith('/api/jobs') ? new Promise(() => {}) : response({}));
  const group = actor(1, '梓怡', { source_count: 2, identity_sources: [{ id: 1, name: '梓怡' }, { id: 2, name: '梓怡学妹' }] });
  ui.actorProfile.id = null;
  ui.openSubscribeModal(group); ui.subscribeModal.backfillHistory = true;
  await ui.confirmSubscribe();
  assert.equal(ui.trackedJobs.value.length, 4);
  assert.equal(ui.trackedJobs.value.find(job => job.id === 13).payload.name, '梓怡学妹');
  assert.equal(ui.trackedJobs.value.find(job => job.id === 14).status, 'running');
  assert.match(ui.toasts.value.at(-1).message, /2 个来源/);
});

test('manual synchronization tracks every source job and preserves running duplicate status', async () => {
  const { ui } = createUI(url => url.endsWith('/sync')
    ? response({ success: true, job_id: 21, source_count: 2, duplicate: false,
      jobs: [{ id: 21, name: '梓怡', status: 'queued', duplicate: false },
        { id: 22, name: '梓怡学妹', status: 'running', duplicate: true }] })
    : url.startsWith('/api/jobs') ? new Promise(() => {}) : response({}));
  ui.actorProfile.id = null;
  await ui.syncSingleActor(actor(1, '梓怡'));
  assert.equal(ui.trackedJobs.value.length, 2);
  assert.equal(ui.trackedJobs.value.find(job => job.id === 22).payload.name, '梓怡学妹');
  assert.equal(ui.trackedJobs.value.find(job => job.id === 22).status, 'running');
  assert.match(ui.toasts.value.at(-1).message, /2 个来源/);
});

test('an identity card reports source histories separately instead of one source success', () => {
  const { ui } = createUI();
  const group = actor(1, '梓怡', { source_count: 2, history_status: 'success', history_complete: 1,
    history_result: JSON.stringify({ history_complete: true, pages_scanned: 9 }),
    identity_sources: [
      { id: 1, name: '梓怡', history_status: 'success', history_complete: 1, history_pages_scanned: 9 },
      { id: 2, name: '梓怡学妹', history_status: 'failed', history_complete: 0, history_pages_scanned: 2 }
    ] });
  const text = ui.backfillStatusText(group);
  assert.match(text, /梓怡：已扫至末页/);
  assert.match(text, /梓怡学妹：未完成/);
  assert.match(ui.backfillStatusText(group.identity_sources[1]), /未完成/);
});

test('identity reconciliation reports each source independently', () => {
  const { ui } = createUI();
  const group = actor(1, '梓怡', { source_count: 2, reconcile_status: 'success', last_reconciled_at: '2026-10-20',
    identity_sources: [{ id: 1, name: '梓怡', reconcile_status: 'success', last_reconciled_at: '2026-10-20' },
      { id: 2, name: '梓怡学妹', reconcile_status: 'running' }] });
  assert.match(ui.reconcileStatusText(group), /梓怡：已完成全量对账/);
  assert.match(ui.reconcileStatusText(group), /梓怡学妹：全量对账进行中/);
});
