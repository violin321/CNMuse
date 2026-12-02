const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response} = require('./helpers/ui_harness.cjs');

test('primary readiness stays false until an explicit ready response has a valid snapshot revision', async () => {
  for (const readiness of [{review_revision:'a'.repeat(64)}, {resources_ready:true},
    {resources_ready:true, review_revision:'not-a-snapshot'}, {resources_ready:'true', review_revision:'a'.repeat(64)}]) {
    const {ui, requests} = createUI();
    assert.equal(ui.collectionReview.resources_ready, false);
    const pending = ui.openCollectionReview({code:'review1', title:'缺少审核证据'});
    assert.equal(ui.collectionReview.resources_ready, false);
    requests[0].resolve(response({success:true, candidates:[{path:'one.mp4'}], ...readiness}));
    await pending;
    assert.equal(ui.collectionReview.resources_ready, false);
    assert.match(ui.collectionReview.resource_warnings.join(' '), /重新核查/);
    await ui.resolveCollectionReview('single');
    assert.equal(requests.length, 1, 'An incomplete contract cannot send an approval');
  }
});

test('opening primary review explicitly refreshes candidates with POST', async () => {
  const {ui, requests} = createUI();
  const pending = ui.openCollectionReview({code:'review1',title:'审核'});
  assert.equal(requests[0].url, '/api/videos/review1/collection-review/refresh');
  assert.equal(requests[0].options?.method, 'POST');
  requests[0].resolve(response({success:true,resources_ready:true,review_revision:'a'.repeat(64),candidates:[{path:'new.mp4'}],candidate_count:1}));
  await pending;
  assert.equal(ui.collectionReview.selected_path, 'new.mp4');
  const approval = ui.resolveCollectionReview('single');
  assert.equal(JSON.parse(requests[1].options.body).review_revision, 'a'.repeat(64));
  requests[1].resolve(response({success:true,queued:true,job_id:1}));
  await approval;
});

test('primary approval cannot submit without the visible snapshot revision', async () => {
  const {ui, requests} = createUI();
  Object.assign(ui.collectionReview, {review_scope:'primary',resources_ready:true,selected_path:'old.mp4',review_revision:''});
  await ui.resolveCollectionReview('single');
  assert.equal(requests.length, 0);
  assert.match(ui.toasts.value.at(-1).message, /重新打开审核/);
});

test('primary preview carries the visible snapshot revision', () => {
  const {ui} = createUI();
  Object.assign(ui.collectionReview, {review_scope:'primary',code:'review1',review_revision:'a'.repeat(64)});
  assert.match(ui.collectionPreviewUrl('part 1.mp4'), /path=part%201.mp4&review_revision=a{64}$/);
});

test('primary preview without a visible snapshot cannot open the player', () => {
  const {ui} = createUI();
  Object.assign(ui.collectionReview, {review_scope:'primary',review_revision:'',preview_path:''});
  ui.openCollectionPreview({path:'old.mp4'});
  assert.equal(ui.collectionReview.preview_path, '');
  assert.match(ui.toasts.value.at(-1).message, /重新核查/);
});

test('opening retained candidates explicitly refreshes the requested generation with POST', async () => {
  const {ui, requests} = createUI();
  const pending = ui.openCollectionLeftovers({code:'review1'}, 8);
  assert.equal(requests[0].url, '/api/videos/review1/collection-leftovers/refresh?resource_id=8');
  assert.equal(requests[0].options?.method, 'POST');
  requests[0].resolve(response({success:true,candidates:[{id:2,state:'assigned_pending',assigned_code:'target'}]}));
  await pending;
  assert.equal(ui.leftoverReview.resource_id, 8);
  assert.equal(ui.leftoverReview.target_code, 'target');
});
