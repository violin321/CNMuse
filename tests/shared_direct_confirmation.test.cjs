const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const candidate = (overrides = {}) => ({id: 1, source_code: 'source', resource_id: 0,
  name: 'main.mp4', candidate_path: 'disc/main.mp4', state: 'pending_review',
  assigned_code: null, review_revision: 'a'.repeat(64), eligible: true, blocked_reason: '', ...overrides});
async function opened(items = [candidate()]) {
  const h = createUI();
  const opening = h.ui.openSharedResource({code: 'target', title: '当前影片'});
  h.requests[0].resolve(response({success: true, code: 'target', candidates: items, related_videos: []}));
  await opening;
  return h;
}

test('shared dialog renders candidate selection and one explicit confirmation action', () => {
  const template = fs.readFileSync('app/templates/index.html', 'utf8');
  const dialog = template.slice(template.indexOf('<!-- Shared BTIH review'), template.indexOf('<!-- Leftover staged candidates'));
  assert.match(dialog, /type="checkbox"/);
  assert.match(dialog, /confirmSharedCandidates/);
  assert.match(dialog, /当前影片/);
});

test('shared opening only reads a snapshot and never preselects or saves anything', async () => {
  const {ui, requests} = await opened([candidate({state: 'assigned_pending', assigned_code: 'target'})]);
  assert.deepEqual([...ui.sharedResourceReview.selected_keys], []);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].options?.method, undefined);
});

test('one selected candidate is confirmed atomically for the current target', async () => {
  const h = await opened(), {ui, requests} = h;
  let confirmations = 0;
  h.window.confirm = message => { confirmations++; assert.match(message, /target/); return true; };
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  const confirmation = ui.confirmSharedCandidates();
  assert.equal(confirmations, 1);
  assert.equal(requests[1].url, '/api/videos/target/shared-resource/confirm');
  assert.equal(requests[1].options.method, 'POST');
  assert.deepEqual(JSON.parse(requests[1].options.body), {source_code: 'source', resource_id: 0,
    review_revision: 'a'.repeat(64), candidate_ids: [1], action: 'single'});
  assert.equal(ui.sharedResourceReview.saving, true);
  ui.closeSharedResource();
  await ui.confirmSharedCandidates();
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(requests.length, 2, 'a pending confirmation cannot be repeated');
  requests[1].resolve(response({success: true, queued: true, job_id: 91}));
  await confirmation;
  assert.equal(ui.sharedResourceReview.show, false);
  assert.equal(ui.sharedResourceReview.saving, false);
  assert.equal(ui.trackedJobs.value[0].id, 91);
  assert.equal(requests.some(r => /\/(assign|publish-assigned|refresh)$/.test(r.url)), false);
  await h.settle({success: true});
});

test('cancel keeps selection and performs no write', async () => {
  const h = await opened(), {ui, requests} = h;
  h.window.confirm = () => false;
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  await ui.confirmSharedCandidates();
  assert.equal(requests.length, 1);
  assert.equal(ui.sharedSelectedCandidates.value.length, 1);
  assert.equal(ui.sharedResourceReview.saving, false);
});

test('parts follow the visible order, including retained-generation identity', async () => {
  const h = await opened([candidate({id: 6, resource_id: 7, name: 'second.mp4'}),
    candidate({id: 2, resource_id: 7, name: 'first.mp4'})]), {ui, requests} = h;
  h.window.confirm = message => {assert.match(message, /CD1.*first\.mp4/s); return true;};
  ui.sharedResourceReview.candidates.forEach(ui.toggleSharedCandidate);
  ui.moveSharedCandidate(ui.sharedResourceReview.candidates[1], -1);
  assert.deepEqual(Array.from(ui.sharedSelectedCandidates.value, item => item.id), [2, 6]);
  const confirmation = ui.confirmSharedCandidates();
  assert.deepEqual(JSON.parse(requests[1].options.body), {source_code: 'source', resource_id: 7,
    review_revision: 'a'.repeat(64), candidate_ids: [2, 6], action: 'multipart'});
  requests[1].resolve(response({success: true, queued: true, job_id: 92}));
  await confirmation;
  await h.settle({success: true});
});

test('identical numeric IDs from different generations cannot mix in one confirmation', async () => {
  const h = await opened([candidate(), candidate({resource_id: 9}), candidate({source_code: 'other'})]), {ui} = h;
  const [first, retained, other] = ui.sharedResourceReview.candidates;
  assert.notEqual(ui.sharedCandidateKey(first), ui.sharedCandidateKey(retained));
  assert.notEqual(ui.sharedCandidateKey(first), ui.sharedCandidateKey(other));
  ui.toggleSharedCandidate(first);
  assert.equal(ui.sharedCandidateDisabled(retained), true);
  ui.toggleSharedCandidate(retained);
  ui.toggleSharedCandidate(other);
  assert.equal(ui.sharedSelectedCandidates.value.length, 1);
  ui.toggleSharedCandidate(first);
  ui.toggleSharedCandidate(retained);
  assert.equal(ui.sharedSelectedCandidates.value[0].resource_id, 9);
});

test('missing or malformed eligibility and revision never permit selection', async () => {
  for (const overrides of [{eligible: false}, {eligible: 'true'}, {eligible: undefined},
    {review_revision: ''}, {review_revision: 'bad'}, {id: -1}, {resource_id: -2},
    {source_code: ''}, {assigned_code: 'another', state: 'assigned_pending'}]) {
    const {ui, requests} = await opened([candidate(overrides)]);
    const item = ui.sharedResourceReview.candidates[0];
    assert.equal(ui.sharedCandidateDisabled(item), true, JSON.stringify(overrides));
    ui.toggleSharedCandidate(item);
    await ui.confirmSharedCandidates();
    assert.equal(ui.sharedSelectedCandidates.value.length, 0);
    assert.equal(requests.length, 1);
  }
});

test('server conflicts keep the visible selection and explain reopening before retry', async () => {
  const h = await opened(), {ui, requests} = h;
  h.window.confirm = () => true;
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  const confirmation = ui.confirmSharedCandidates();
  requests[1].resolve(response({detail: '候选来源已变化，请重新核对'}, {}, 409));
  await confirmation;
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(ui.sharedSelectedCandidates.value.length, 1);
  assert.equal(ui.sharedResourceReview.saving, false);
  assert.match(ui.sharedResourceReview.error, /已变化|重新核对/);
  assert.equal(requests.length, 2);
});

test('unknown response cannot be presented as a successful publication', async () => {
  const h = await opened(), {ui, requests} = h;
  h.window.confirm = () => true;
  ui.toggleSharedCandidate(ui.sharedResourceReview.candidates[0]);
  const confirmation = ui.confirmSharedCandidates();
  requests[1].resolve(response({success: true, queued: 'true', job_id: 9}));
  await confirmation;
  assert.equal(ui.sharedResourceReview.show, true);
  assert.match(ui.sharedResourceReview.error, /确认|排队/);
  assert.equal(ui.trackedJobs.value.length, 0);
});

test('late shared reads cannot replace a newer target or reopen a closed dialog', async () => {
  const h = createUI(), {ui, requests} = h;
  const older = ui.openSharedResource({code: 'old'});
  const newer = ui.openSharedResource({code: 'new'});
  requests[1].resolve(response({success: true, code: 'new', candidates: [candidate({name: 'new'})]}));
  await newer;
  requests[0].resolve(response({success: true, code: 'old', candidates: [candidate({name: 'old'})]}));
  await older;
  assert.equal(ui.sharedResourceReview.code, 'new');
  assert.equal(ui.sharedResourceReview.candidates[0].name, 'new');
  const closing = ui.openSharedResource({code: 'closed'});
  ui.closeSharedResource();
  requests[2].resolve(response({success: true, code: 'closed', candidates: [candidate()]}));
  await closing;
  assert.equal(ui.sharedResourceReview.show, false);
  assert.equal(ui.sharedResourceReview.candidates.length, 0);
});

test('shared preview uses the source code and retained generation without publishing', async () => {
  const {ui, requests} = await opened([candidate({source_code: 'origin', resource_id: 8, candidate_path: 'part 1.mp4'})]);
  const item = ui.sharedResourceReview.candidates[0];
  ui.openSharedPreview(item);
  assert.equal(ui.sharedResourceReview.preview_key, ui.sharedCandidateKey(item));
  assert.equal(ui.sharedCandidatePreviewUrl(item), '/api/videos/origin/collection-leftovers/preview?path=part%201.mp4&resource_id=8');
  assert.equal(requests.length, 1);
  ui.openSharedPreview(item);
  assert.equal(ui.sharedResourceReview.preview_key, '');
});

test('late fallback reads cannot prefill another review with the old target', async () => {
  for (const newerSource of [{code: 'new-source', resource_id: 9}, {code: 'source', resource_id: 0}]) {
    const h = await opened(), {ui, requests} = h;
    const older = ui.openSharedCandidateSource({code: 'source', resource_id: 0});
    const newer = ui.openCollectionLeftovers(newerSource, newerSource.resource_id);
    requests[2].resolve(response({success: true, candidates: []}));
    await newer;
    requests[1].resolve(response({success: true, candidates: []}));
    await older;
    assert.equal(ui.leftoverReview.code, newerSource.code);
    assert.equal(ui.leftoverReview.resource_id, newerSource.resource_id);
    assert.equal(ui.leftoverReview.target_code, '', 'the old target must not reach the newer request');
  }
});

test('late preview errors cannot mark another file or a closed preview as failed', async () => {
  const {ui} = await opened([candidate(), candidate({id: 2, candidate_path: 'other.mp4'})]);
  const [first, second] = ui.sharedResourceReview.candidates;
  ui.openSharedPreview(first);
  const oldEvent = {currentTarget: {dataset: {previewKey: ui.sharedCandidateKey(first)}}};
  ui.openSharedPreview(second);
  ui.handleSharedPreviewError(oldEvent);
  assert.equal(ui.sharedResourceReview.preview_error, '');
  ui.handleSharedPreviewError({currentTarget: {dataset: {previewKey: ui.sharedCandidateKey(second)}}});
  assert.match(ui.sharedResourceReview.preview_error, /无法播放/);
  ui.closeSharedResource();
  ui.handleSharedPreviewError(oldEvent);
  assert.equal(ui.sharedResourceReview.preview_error, '');
});
