const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createUI, response, flush } = require('./helpers/ui_harness.cjs');

test('source actor search aborts stale requests so late responses cannot overwrite newer results', async () => {
  const h = createUI();
  const first = h.ui.searchSourceActors('旧词');
  const second = h.ui.searchSourceActors('NANA');
  assert.equal(h.requests.length, 2);
  assert.match(h.requests[0].url, /\/api\/search\/actors\?q=/);
  assert.match(h.requests[1].url, /q=NANA/);

  h.requests[1].resolve(response({
    success: true,
    query: 'NANA',
    total: 1,
    items: [{ name: 'NANA', tag_url: 'https://madouqu.com/video/tag/nana/', video_count: 137, exists_locally: false, is_subscribed: false }],
  }));
  await second;
  h.requests[0].resolve(response({
    success: true,
    query: '旧词',
    total: 1,
    items: [{ name: '旧艺人', tag_url: 'https://madouqu.com/video/tag/old/', video_count: 1, exists_locally: false, is_subscribed: false }],
  }));
  await first;

  assert.equal(h.ui.sourceActorSearch.items.length, 1);
  assert.equal(h.ui.sourceActorSearch.items[0].name, 'NANA');
});

test('importing and subscribing a remote actor updates card state and refreshes actors list', async () => {
  const h = createUI();
  const s = h.ui.searchSourceActors('新人');
  h.requests[0].resolve(response({
    success: true,
    query: '新人',
    total: 1,
    items: [{
      wordpress_tag_id: 901,
      name: '新人甲',
      tag_slug: 'new-a',
      tag_url: 'https://madouqu.com/video/tag/new-a/',
      video_count: 12,
      exists_locally: false,
      is_subscribed: false,
    }],
  }));
  await s;

  const item = h.ui.sourceActorSearch.items[0];
  const imp = h.ui.importSourceActor(item, { subscribe: true, start_date: 'today', backfill_history: false });
  await flush();
  const postReq = h.requests.find((r) => r.url === '/api/search/actors/import-subscribe');
  assert.ok(postReq, 'expected POST /api/search/actors/import-subscribe');
  assert.equal(JSON.parse(postReq.options.body).subscribe, true);
  postReq.resolve(response({
    success: true,
    name: '新人甲',
    is_subscribed: 1,
    subscription_start_date: '2026-12-06',
    actor: { id: 88, name: '新人甲', is_subscribed: 1 },
  }));
  await imp;
  assert.equal(item.exists_locally, true);
  assert.equal(item.is_subscribed, true);
  assert.equal(item.actor_id, 88);
});

test('importing and pushing a remote video updates card status cleanly', async () => {
  const h = createUI();
  const s = h.ui.searchSourceVideos('TX-4165');
  h.requests[0].resolve(response({
    success: true,
    query: 'TX-4165',
    total: 1,
    items: [{
      code: 'tx4165',
      title: '测试片',
      detail_url: 'https://madouqu.com/video/tx4165/',
      publish_time: '2026-06-14',
      actors: ['NANA'],
      exact_code_match: true,
      in_local: false,
      in_emby: false,
      download_status: 'none',
    }],
  }));
  await s;

  const item = h.ui.sourceVideoSearch.items[0];
  const imp = h.ui.importSourceVideo(item, true);
  await flush();
  const postReq = h.requests.find((r) => r.url === '/api/search/videos/import');
  assert.ok(postReq, 'expected POST /api/search/videos/import');
  assert.deepEqual(JSON.parse(postReq.options.body), {
    detail_url: 'https://madouqu.com/video/tx4165/',
    auto_push: true,
  });
  postReq.resolve(response({
    success: true,
    created: true,
    pushed: true,
    push_skipped_reason: '',
    video: { code: 'tx4165', title: '测试片', in_emby: 0, download_status: 'success', mdc_status: 'none' },
  }));
  await imp;
  assert.equal(item.in_local, true);
  assert.equal(item.download_status, 'success');
});
