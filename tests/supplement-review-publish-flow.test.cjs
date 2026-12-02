const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const film = {code:'bridge-film/#', title:'补充审核串联测试', in_emby:1, mdc_status:'success'};
const revision = character => character.repeat(64);
const plain = value => JSON.parse(JSON.stringify(value));
const member = (id, decision = 'pending', paths = [`resource-${id}/video.mp4`], options = {}) => ({
  id, batch_id:7, status:'success', decision,
  selected_paths:decision === 'pending' ? [] : [...paths], note:'',
  candidates:paths.map(path => ({path, name:path.split('/').at(-1), size:123456})),
  ...options,
});
const snapshot = (resources, state = 'review', rev = revision('a'), batchId = 7) => ({
  success:true, revision:rev, batch:{id:batchId, state}, resources:structuredClone(resources),
});
const primary = {id:revision('9'), name:'Original.mp4', size:234567, source_label:'原主资源'};
const publication = supplements => ({success:true, batches:[supplements.batch], supplements, publications:[],
  primary_files:{candidates:[primary], error:''}});
const matching = (h, pattern) => h.requests.filter(request => pattern.test(request.url));
const pendingRequest = (h, pattern) => {
  const pending = matching(h, pattern).filter(request => !request.done);
  assert.equal(pending.length, 1, `expected exactly one pending request matching ${pattern}`);
  return pending[0];
};
const respond = async (h, pattern, body, status = 200) => {
  await flush();
  const request = pendingRequest(h, pattern);
  request.resolve(response(structuredClone(body), {}, status));
  await flush();
  return request;
};
const patchPattern = /source-resources\/supplements\/\d+$/;
const finishPattern = /source-resources\/supplements\/finish$/;
const publicationPattern = /supplement-publications(?:\?|$)/;
const exactBatch = batchId => new RegExp(`supplement-publications\\?batch_id=${batchId}$`);

async function openSource(initial, video = film) {
  const h = createUI();
  const opening = h.ui.openSourceResources({...video});
  await flush();
  await respond(h, /source-resources$/, {success:true, resource_count:2, resources:[], supplements:initial});
  await respond(h, /source-resources\/supplements$/, initial);
  await opening;
  return h;
}

async function review(h, memberId, mode = 'single', paths, note = '预览确认') {
  const resource = h.ui.sourceResources.supplements.resources.find(item => item.id === memberId);
  await h.ui.reviewSourceSupplement(resource);
  h.ui.setCollectionReviewMode(mode);
  h.ui.collectionReview.supplement_note = note;
  if (paths) {
    h.ui.collectionReview.selected_path = paths[0] || '';
    h.ui.collectionReview.selected_paths = [...paths];
  }
}

async function switchToOtherFilm(h) {
  const other = {...film, code:'different-film', title:'另一个作品'};
  const supplements = snapshot([member(99, 'pending', ['new-film/preview.mp4'], {batch_id:8})], 'review', revision('f'), 8);
  const opening = h.ui.openSourceResources({...other});
  await respond(h, /different-film\/source-resources$/, {success:true, resource_count:3,
    resources:[{id:88, status:'success', label:'新作品资源'}], batch:{id:80}, supplements});
  await respond(h, /different-film\/source-resources\/supplements$/, supplements);
  await opening;
  return plain(h.ui.sourceResources);
}

function assertReadOnlyPublication(h) {
  assert.equal(h.requests.some(request => /supplement-publications\/(?:plan|[^/]+\/(?:confirm|resume))$/.test(request.url)), false,
    'entering publication must not generate a plan, confirm one or queue files');
  assert.equal(h.requests.some(request => /(?:\/push|\/organize|\/transfer)(?:\?|$)/.test(request.url)), false);
  assert.equal(h.ui.supplementPublication.plan, null);
  assert.equal(h.ui.supplementPublication.confirmed, false);
}

test('the existing save-only review keeps PATCH behavior and does not finish or enter publication', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview();
  await flush();
  const saved = snapshot([member(11, 'alternative')], 'review', revision('b'));
  const request = await respond(h, patchPattern, saved);
  assert.equal(request.options.method, 'PATCH');
  assert.deepEqual(JSON.parse(request.options.body), {revision:initial.revision, decision:'alternative',
    selected_paths:['resource-11/video.mp4'], note:'预览确认'});
  await respond(h, /source-resources\/supplements$/, saved);
  await saving;
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.sourceResources.supplements.batch.state, 'review');
  assert.equal(matching(h, finishPattern).length, 0);
  assert.equal(matching(h, publicationPattern).length, 0);
});

test('save and continue performs PATCH then finish then a batch-scoped read with only the current alternative selected', async () => {
  const initial = snapshot([member(11), member(12, 'alternative')]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview('single', true);
  await flush();
  assert.equal(matching(h, finishPattern).length, 0);
  const saved = snapshot([member(11, 'alternative'), member(12, 'alternative')], 'review', revision('b'));
  await respond(h, patchPattern, saved);
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.sourceResources.show, true);
  const finish = pendingRequest(h, finishPattern);
  assert.equal(finish.options.method, 'POST');
  assert.deepEqual(JSON.parse(finish.options.body), {revision:saved.revision});
  const reviewed = snapshot(saved.resources, 'reviewed', revision('c'));
  await respond(h, finishPattern, reviewed);
  assert.equal(h.ui.sourceResources.show, false);
  assert.equal(h.ui.supplementPublication.show, true);
  const load = pendingRequest(h, exactBatch(7));
  assert.equal(load.options.method, undefined);
  assert.match(load.url, /bridge-film%2F%23\/supplement-publications\?batch_id=7$/);
  await respond(h, exactBatch(7), publication(reviewed));
  await saving;
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:11, path:'resource-11/video.mp4'}]);
  assert.equal(h.ui.supplementPublication.layout, 'single');
  assert.equal(h.ui.supplementPublicationSelectionReady.value, true);
  assert.equal(h.requests.indexOf(finish) > h.requests.findIndex(request => patchPattern.test(request.url)), true);
  assertReadOnlyPublication(h);
  await h.settle({success:true, videos:[], items:[], total:0});
});

test('a remaining pending member keeps the saved judgment on the source page without finishing', async () => {
  const initial = snapshot([member(11), member(12)]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview('single', true);
  const saved = snapshot([member(11, 'alternative'), member(12)], 'review', revision('b'));
  await respond(h, patchPattern, saved);
  await saving;
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.sourceResources.supplementForms[11].decision, 'alternative');
  assert.match(h.ui.sourceResources.notice, /还有 1 条资源待审核/);
  assert.equal(h.ui.sourceResources.saving, false);
  assert.equal(matching(h, finishPattern).length, 0);
  assert.equal(matching(h, publicationPattern).length, 0);
});

test('a single saved segment joins the verified primary and can become CD1 in a fresh global plan', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11, 'multipart', ['resource-11/video.mp4']);
  const saving = h.ui.resolveCollectionReview('multipart', true);
  const saved = snapshot([member(11, 'parts')], 'review', revision('b'));
  const request = await respond(h, patchPattern, saved);
  const reviewed = snapshot(saved.resources, 'reviewed', revision('c'));
  await respond(h, finishPattern, reviewed);
  await respond(h, exactBatch(7), publication(reviewed));
  await saving;
  assert.equal(JSON.parse(request.options.body).decision, 'parts');
  assert.deepEqual(plain(h.ui.sourceResources.supplementForms[11].selected_paths), ['resource-11/video.mp4']);
  assert.equal(h.ui.supplementPublication.kind, 'merge_parts');
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{primary_id:primary.id}, {member_id:11,path:'resource-11/video.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value, true);
  h.ui.setSupplementPublicationPart(1, 0);
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:11,path:'resource-11/video.mp4'}, {primary_id:primary.id}]);
  assert.equal(matching(h, finishPattern).length, 1);
  assertReadOnlyPublication(h);
});

test('cross-link parts preserve member order and each member saved path order', async () => {
  const one = member(11, 'parts', ['one/first.mp4', 'one/second.mp4']);
  one.selected_paths.reverse();
  const two = member(12, 'parts', ['two/third.mp4', 'two/fourth.mp4']);
  two.selected_paths.reverse();
  const initial = snapshot([member(10, 'alternative'), one, two]);
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication(12);
  const reviewed = snapshot(initial.resources, 'reviewed', revision('b'));
  await respond(h, finishPattern, reviewed);
  await respond(h, exactBatch(7), publication(reviewed));
  await continuing;
  assert.equal(matching(h, patchPattern).length, 0);
  assert.equal(h.ui.supplementPublication.layout, 'parts');
  assert.equal(h.ui.supplementPublication.kind, 'merge_parts');
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [
    {primary_id:primary.id},
    {member_id:11, path:'one/second.mp4'}, {member_id:11, path:'one/first.mp4'},
    {member_id:12, path:'two/fourth.mp4'}, {member_id:12, path:'two/third.mp4'},
  ]);
  assertReadOnlyPublication(h);
  await h.settle({success:true, videos:[], items:[], total:0});
});

test('current alternative wins over other members parts when continuing that resource', async () => {
  const initial = snapshot([member(11, 'parts', ['one.mp4', 'two.mp4']), member(12, 'alternative')], 'reviewed');
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication(12);
  await respond(h, exactBatch(7), publication(initial));
  await continuing;
  assert.equal(h.ui.supplementPublication.layout, 'single');
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:12, path:'resource-12/video.mp4'}]);
  assert.equal(matching(h, finishPattern).length, 0);
  assertReadOnlyPublication(h);
});

test('excluded classifications may finish the review without opening an empty publication page', async () => {
  const initial = snapshot(['duplicate', 'collection', 'unrelated', 'deferred'].map((decision, index) => member(11 + index, decision)));
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication();
  await respond(h, finishPattern, snapshot(initial.resources, 'reviewed', revision('b')));
  await continuing;
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.sourceResources.supplements.batch.state, 'reviewed');
  assert.equal(h.ui.sourceResources.error, '');
  assert.match(h.ui.sourceResources.notice, /审核已完成/);
  assert.equal(h.ui.supplementPublication.show, false);
  assert.equal(matching(h, publicationPattern).length, 0);
  await h.settle({success:true, videos:[], items:[], total:0});
});

test('unavailable or unselected candidates do not open an empty publication page', async () => {
  const initial = snapshot([member(11, 'alternative', ['one.mp4'], {status:'failed'}),
    member(12, 'parts', ['two.mp4'], {selected_paths:[]})]);
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication(11);
  await respond(h, finishPattern, snapshot(initial.resources, 'reviewed', revision('b')));
  await continuing;
  assert.equal(h.ui.sourceResources.supplements.batch.state, 'reviewed');
  assert.equal(h.ui.supplementPublication.show, false);
  assert.equal(matching(h, publicationPattern).length, 0);
  await h.settle({success:true, videos:[], items:[], total:0});
});

for (const original of [{in_emby:0, mdc_status:'success'}, {in_emby:1, mdc_status:'done'}]) {
  test(`an original with in_emby=${original.in_emby} and mdc_status=${original.mdc_status} keeps the saved judgment without finishing`, async () => {
    const initial = snapshot([member(11)]);
    const h = await openSource(initial, {...film, ...original});
    await review(h, 11);
    const saving = h.ui.resolveCollectionReview('single', true);
    const saved = snapshot([member(11, 'alternative')], 'review', revision('b'));
    await respond(h, patchPattern, saved);
    await saving;
    assert.equal(h.ui.collectionReview.show, false);
    assert.equal(h.ui.sourceResources.show, true);
    assert.equal(h.ui.sourceResources.supplementForms[11].decision, 'alternative');
    assert.match(h.ui.sourceResources.notice, /原主资源尚未完成正式入库/);
    assert.equal(matching(h, finishPattern).length, 0);
    assert.equal(matching(h, publicationPattern).length, 0);
  });
}

test('PATCH conflict preserves the classification, notes and segment order in the review', async () => {
  const initial = snapshot([member(11, 'pending', ['first.mp4', 'second.mp4'])]);
  const h = await openSource(initial);
  await review(h, 11, 'multipart', ['second.mp4', 'first.mp4'], '已核对次序');
  const before = plain({mode:h.ui.collectionReview.mode, paths:h.ui.collectionReview.selected_paths,
    note:h.ui.collectionReview.supplement_note});
  const saving = h.ui.resolveCollectionReview('multipart', true);
  await respond(h, patchPattern, {detail:'资源版本已变化'}, 409);
  await saving;
  assert.equal(h.ui.collectionReview.show, true);
  assert.equal(h.ui.collectionReview.saving, false);
  assert.deepEqual(plain({mode:h.ui.collectionReview.mode, paths:h.ui.collectionReview.selected_paths,
    note:h.ui.collectionReview.supplement_note}), before);
  assert.match(h.ui.collectionReview.error, /资源版本已变化/);
  assert.equal(matching(h, finishPattern).length, 0);
  assert.equal(matching(h, publicationPattern).length, 0);
});

test('finish conflict keeps a saved decision and continuation refreshes the exact batch without repeating PATCH', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11, 'single', ['resource-11/video.mp4'], '确认当前版本');
  const saving = h.ui.resolveCollectionReview('single', true);
  const saved = snapshot([member(11, 'alternative', ['resource-11/video.mp4'], {note:'确认当前版本'})], 'review', revision('b'));
  await respond(h, patchPattern, saved);
  await respond(h, finishPattern, {detail:'批次版本已变化'}, 409);
  await saving;
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.sourceResources.supplementForms[11].note, '确认当前版本');
  assert.match(h.ui.sourceResources.error, /判断已保存.*批次版本已变化/);
  const continuing = h.ui.continueSourceSupplementPublication();
  const refreshed = snapshot(saved.resources, 'review', revision('d'));
  await respond(h, exactBatch(7), publication(refreshed));
  const finish = pendingRequest(h, finishPattern);
  assert.deepEqual(JSON.parse(finish.options.body), {revision:refreshed.revision});
  const reviewed = snapshot(saved.resources, 'reviewed', revision('e'));
  await respond(h, finishPattern, reviewed);
  await respond(h, exactBatch(7), publication(reviewed));
  await continuing;
  assert.equal(matching(h, patchPattern).length, 1);
  assert.equal(matching(h, finishPattern).length, 2);
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:11, path:'resource-11/video.mp4'}]);
  assertReadOnlyPublication(h);
  await h.settle({success:true, videos:[], items:[], total:0});
});

test('a timed-out finish reconciles a committed reviewed batch instead of posting finish again', async () => {
  const initial = snapshot([member(11, 'alternative')]);
  const h = await openSource(initial);
  const first = h.ui.continueSourceSupplementPublication(11);
  pendingRequest(h, finishPattern).reject(new Error('网络超时'));
  await first;
  assert.match(h.ui.sourceResources.error, /判断已保存.*网络超时/);
  const continuing = h.ui.continueSourceSupplementPublication();
  const reviewed = snapshot(initial.resources, 'reviewed', revision('d'));
  await respond(h, exactBatch(7), publication(reviewed));
  assert.equal(matching(h, finishPattern).length, 1);
  await respond(h, exactBatch(7), publication(reviewed));
  await continuing;
  assert.equal(h.ui.supplementPublication.supplements.revision, revision('d'));
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:11, path:'resource-11/video.mp4'}]);
  assert.equal(matching(h, patchPattern).length, 0);
  assertReadOnlyPublication(h);
});

test('retry reconciliation uses only fresh candidates and does not restore a removed selected path', async () => {
  const initial = snapshot([member(11, 'alternative')]);
  const h = await openSource(initial);
  const first = h.ui.continueSourceSupplementPublication(11);
  pendingRequest(h, finishPattern).reject(new Error('网络超时'));
  await first;
  const continuing = h.ui.continueSourceSupplementPublication();
  const reviewed = snapshot([member(11, 'alternative', ['resource-11/video.mp4'], {candidates:[]})], 'reviewed', revision('d'));
  await respond(h, exactBatch(7), publication(reviewed));
  assert.deepEqual(plain(h.ui.sourceResources.supplements.resources[0].candidates), []);
  await respond(h, exactBatch(7), publication(reviewed));
  await continuing;
  assert.deepEqual(plain(h.ui.supplementPublication.selected), []);
  assert.equal(h.ui.supplementPublicationSelectionReady.value, false);
  assert.match(h.ui.supplementPublication.notice, /部分文件暂时不可用/);
  assert.equal(matching(h, finishPattern).length, 1);
  assertReadOnlyPublication(h);
});

test('publication loading failure retains the review seed and retries only its pinned historical batch', async () => {
  const initial = snapshot([member(11, 'parts', ['second.mp4', 'first.mp4'])], 'reviewed', revision('a'), 4);
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication(11);
  await respond(h, exactBatch(4), {detail:'发布记录暂时不可用'}, 503);
  await continuing;
  const seed = plain(h.ui.supplementPublication.review_seed);
  assert.deepEqual(seed, {batch_id:4, kind:'merge_parts', layout:'parts', selected:[{member_id:11, path:'second.mp4'}, {member_id:11, path:'first.mp4'}]});
  assert.equal(h.ui.supplementPublication.show, true);
  assert.match(h.ui.supplementPublication.error, /暂时不可用/);
  const loading = h.ui.loadSupplementPublications();
  await respond(h, exactBatch(4), {...publication(initial), batches:[{id:9,state:'reviewed'}, initial.batch]});
  await loading;
  assert.equal(h.ui.supplementPublication.batch_id, 4);
  assert.equal(h.ui.supplementPublication.review_seed, null);
  assert.equal(h.ui.supplementPublication.error, '');
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{primary_id:primary.id}, ...seed.selected]);
  assert.equal(matching(h, /supplement-publications$/).length, 0);
  assertReadOnlyPublication(h);
});

test('an unexpected batch response cannot consume the pinned review seed or select historical defaults', async () => {
  const initial = snapshot([member(11, 'alternative')], 'reviewed');
  const h = await openSource(initial);
  const continuing = h.ui.continueSourceSupplementPublication(11);
  await respond(h, exactBatch(7), publication(snapshot([member(21, 'alternative')], 'reviewed', revision('b'), 9)));
  await continuing;
  assert.equal(h.ui.supplementPublication.batch_id, 7);
  assert.equal(h.ui.supplementPublication.review_seed.batch_id, 7);
  assert.equal(h.ui.supplementPublication.selected.length, 0);
  assert.match(h.ui.supplementPublication.error, /发布批次已变化/);
  const loading = h.ui.loadSupplementPublications();
  await respond(h, exactBatch(7), publication(initial));
  await loading;
  assert.deepEqual(plain(h.ui.supplementPublication.selected), [{member_id:11, path:'resource-11/video.mp4'}]);
  assertReadOnlyPublication(h);
});

test('repeated clicks cannot duplicate PATCH, finish or publication loading', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview('single', true);
  await h.ui.resolveCollectionReview('single', true);
  assert.equal(matching(h, patchPattern).length, 1);
  const saved = snapshot([member(11, 'alternative')], 'review', revision('b'));
  await respond(h, patchPattern, saved);
  await h.ui.continueSourceSupplementPublication(11);
  assert.equal(matching(h, finishPattern).length, 1);
  const reviewed = snapshot(saved.resources, 'reviewed', revision('c'));
  await respond(h, finishPattern, reviewed);
  await h.ui.continueSourceSupplementPublication(11);
  assert.equal(matching(h, exactBatch(7)).length, 1);
  await respond(h, exactBatch(7), publication(reviewed));
  await saving;
  assert.equal(matching(h, patchPattern).length, 1);
  assert.equal(matching(h, finishPattern).length, 1);
  assert.equal(matching(h, publicationPattern).length, 1);
  assert.equal(h.ui.sourceResources.saving, false);
  assert.equal(h.ui.supplementPublication.loading, false);
  assertReadOnlyPublication(h);
  await h.settle({success:true, videos:[], items:[], total:0});
});

test('a PATCH response arriving after a film switch cannot finish or reopen the old publication', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview('single', true);
  const patch = pendingRequest(h, patchPattern);
  const current = await switchToOtherFilm(h);
  const before = h.ui.workbenchRevision.value;
  patch.resolve(response(snapshot([member(11, 'alternative')], 'review', revision('b'))));
  await saving;
  await flush();
  assert.deepEqual(plain(h.ui.sourceResources), current);
  assert.equal(h.ui.sourceResources.video.code, 'different-film');
  assert.equal(h.ui.sourceResources.supplements.batch.id, 8);
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.supplementPublication.show, false);
  assert.equal(h.ui.workbenchRevision.value, before);
  assert.equal(matching(h, finishPattern).length, 0);
  assert.equal(matching(h, publicationPattern).length, 0);
});

test('a finish response arriving after a film switch cannot overwrite the new source or open old publication', async () => {
  const initial = snapshot([member(11)]);
  const h = await openSource(initial);
  await review(h, 11);
  const saving = h.ui.resolveCollectionReview('single', true);
  const saved = snapshot([member(11, 'alternative')], 'review', revision('b'));
  await respond(h, patchPattern, saved);
  const finish = pendingRequest(h, finishPattern);
  const current = await switchToOtherFilm(h);
  const before = h.ui.workbenchRevision.value;
  finish.resolve(response(snapshot(saved.resources, 'reviewed', revision('c'))));
  await saving;
  await flush();
  assert.deepEqual(plain(h.ui.sourceResources), current);
  assert.equal(h.ui.sourceResources.video.code, 'different-film');
  assert.equal(h.ui.sourceResources.supplements.batch.id, 8);
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.sourceResources.saving, false);
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.supplementPublication.show, false);
  assert.equal(h.ui.workbenchRevision.value, before);
  assert.equal(matching(h, finishPattern).length, 1);
  assert.equal(matching(h, publicationPattern).length, 0);
  assert.equal(h.requests.some(request => /\/api\/(?:videos|notifications)\?/.test(request.url)), false,
    'an obsolete finish result must not trigger the old film refresh or notification flow');
});
