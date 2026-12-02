const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const publishedVideo = {code:'preview-fixture', title:'预览核查测试影片', in_emby:1,
  mdc_status:'done', source_resource_count:3, supplement_resource_count:2};
const supplement = {success:true, revision:'a'.repeat(64), batch:{id:1, state:'review'},
  resources:[{id:12, status:'success', decision:'pending', selected_paths:[], candidates:[
    {path:'补充目录/第一段.mp4', name:'第一段.mp4', size:123456},
    {path:'补充目录/第二段.mp4', name:'第二段.mp4', size:123456},
  ]}], available_count:0, rejected_count:0};

async function inspectPublishedSupplement(initial = supplement) {
  const h = createUI();
  const snapshot = structuredClone(initial);
  const open = h.ui.openSourceResources({...publishedVideo});
  await flush();
  h.requests[0].resolve(response({success:true, resource_count:3, resources:[],
    batch:null, source_check:{state:'ok'}, supplements:snapshot}));
  await flush();
  assert.match(h.requests[1].url, /source-resources\/supplements$/,
    'opening a supplemental batch automatically inspects landed video candidates');
  h.requests[1].resolve(response(snapshot));
  await open;
  assert.equal(h.ui.sourceResources.supplements.resources[0].candidates.length, snapshot.resources[0].candidates.length);
  assert.equal(h.ui.sourceResources.supplementForms[12].decision, 'pending');
  assert.equal(h.requests.some(request => request.options?.method), false,
    'opening and inspecting candidates must remain read only');
  return h;
}

function reviewSaveDisabled(review) {
  const html = fs.readFileSync('app/templates/index.html', 'utf8');
  const click = html.indexOf('@click="resolveCollectionReview()"');
  assert.ok(click >= 0, 'the actual review save button must exist');
  const attributes = html.slice(html.lastIndexOf('<button', click), html.indexOf('>', click));
  const expression = attributes.match(/:disabled="([^"]+)"/)[1];
  return Boolean(new Function('collectionReview', `return (${expression});`)(review));
}

for (const candidateCount of [1, 2]) {
  test(`a supplement with ${candidateCount} candidates can save one selected segment for later cross-link publication`, async () => {
    const initial = structuredClone(supplement);
    initial.resources[0].candidates = initial.resources[0].candidates.slice(0, candidateCount);
    const h = await inspectPublishedSupplement(initial);
    const member = h.ui.sourceResources.supplements.resources[0];
    await h.ui.reviewSourceSupplement(member);
    h.ui.setCollectionReviewMode('multipart');
    if (candidateCount === 2) h.ui.toggleCollectionPart(member.candidates[0].path);
    const selected = [member.candidates[candidateCount - 1].path];
    assert.deepEqual([...h.ui.collectionReview.selected_paths], selected);
    assert.equal(h.ui.collectionReviewSelectionReady.value, true);
    assert.equal(h.ui.collectionReviewProgressStep.value, 3);
    assert.equal(reviewSaveDisabled(h.ui.collectionReview), false,
      'saving a supplemental judgment must allow one segment from the current link');
    const saving = h.ui.resolveCollectionReview();
    assert.equal(h.requests.length, 3, 'the selected segment must reach the judgment API');
    const payload = JSON.parse(h.requests[2].options.body);
    assert.deepEqual(payload, {revision: initial.revision, decision: 'parts', selected_paths: selected, note: ''});
    const fresh = {...initial, revision: 'd'.repeat(64), resources: [{...member, decision: 'parts', selected_paths: selected}]};
    h.requests[2].resolve(response(fresh));
    await flush();
    h.requests[3].resolve(response(fresh));
    await saving;
    assert.equal(h.ui.collectionReview.show, false);
    assert.equal(h.ui.sourceResources.show, true);
    assert.deepEqual([...h.ui.sourceResources.supplementForms[12].selected_paths], selected);
    assert.equal(h.ui.sourceResources.supplementForms[12].decision, 'parts');
    assert.equal(h.requests.some(request => /resolve-collection-review|supplement-publications/.test(request.url)), false);
  });
}

test('supplement segment judgment still requires a selection and keeps input on conflict', async () => {
  const h = await inspectPublishedSupplement();
  const member = h.ui.sourceResources.supplements.resources[0];
  await h.ui.reviewSourceSupplement(member);
  h.ui.setCollectionReviewMode('multipart');
  member.candidates.forEach(candidate => h.ui.toggleCollectionPart(candidate.path));
  assert.equal(reviewSaveDisabled(h.ui.collectionReview), true);
  assert.equal(h.ui.collectionReviewSelectionReady.value, false);
  await h.ui.resolveCollectionReview();
  assert.equal(h.requests.length, 2);
  assert.match(h.ui.collectionReview.error, /选择/);
  member.candidates.forEach(candidate => h.ui.toggleCollectionPart(candidate.path));
  h.ui.moveCollectionPart(member.candidates[1].path, -1);
  h.ui.collectionReview.supplement_note = '按预览确定的顺序';
  const order = [...h.ui.collectionReview.selected_paths];
  const saving = h.ui.resolveCollectionReview();
  h.requests[2].resolve(response({detail: '资源已变化，请重新核查'}, {}, 409));
  await saving;
  assert.equal(h.ui.collectionReview.show, true);
  assert.equal(h.ui.collectionReview.saving, false);
  assert.deepEqual([...h.ui.collectionReview.selected_paths], order);
  assert.equal(h.ui.collectionReview.supplement_note, '按预览确定的顺序');
  assert.match(h.ui.collectionReview.error, /资源已变化/);
});

test('primary multipart publication still requires at least two selected files', async () => {
  const h = createUI();
  const open = h.ui.openCollectionReview({code: 'original-parts', title: '原主资源审核'});
  h.requests[0].resolve(response({success: true, resources_ready:true, review_revision:'a'.repeat(64), candidates: [{path: 'one.mp4', name: '第一段'}], candidate_count: 1}));
  await open;
  h.ui.setCollectionReviewMode('multipart');
  assert.equal(reviewSaveDisabled(h.ui.collectionReview), true);
  assert.equal(h.ui.collectionReviewSelectionReady.value, false);
  await h.ui.resolveCollectionReview();
  assert.equal(h.requests.length, 1);
  assert.match(h.ui.toasts.value.at(-1).message, /至少选择两个/);
});

test('landed supplemental candidates have a playback preview before a content decision', async () => {
  await inspectPublishedSupplement();
  const html = fs.readFileSync('app/templates/index.html', 'utf8');
  const start = html.indexOf('aria-label="补充资源内容审核"');
  const markup = html.slice(start, html.indexOf('</section>', start));
  assert.match(markup, /<(?:button|a)\b[^>]*(?:@click|:href)="[^"]*(?:Preview|preview)[^"]*candidate/,
    'the existing two landed videos can only be checked by name: no preview action is rendered');
  assert.match(markup, /<video\b[^>]*controls[^>]*preload="metadata"/);
  assert.match(markup, /:href="cd2ConsoleUrl"[^>]*>在 CD2 打开<\/a>/);
  assert.match(markup, /当前候选 0 个，尚未确认视频落盘/);
});

test('supplement preview is scoped to the current member and encodes the revision and path', async () => {
  const h = await inspectPublishedSupplement();
  const member = h.ui.sourceResources.supplements.resources[0];
  const originalForm = JSON.stringify(h.ui.sourceResources.supplementForms[12]);
  h.ui.sourceResources.video.code = '预览 code/#';
  h.ui.openSourceSupplementPreview(member, member.candidates[0]);
  const preview = h.ui.sourceSupplementPreviewUrl();
  assert.match(preview, /^\/api\/videos\/%E9%A2%84%E8%A7%88%20code%2F%23\/source-resources\/supplements\/12\/preview\?/);
  const query = new URL('http://localhost' + preview).searchParams;
  assert.equal(query.get('path'), '补充目录/第一段.mp4');
  assert.equal(query.get('revision'), supplement.revision);
  assert.equal(h.ui.sourceSupplementPreviewUrl(999, member.candidates[0].path), '');
  assert.equal(h.ui.sourceSupplementPreviewUrl(12, '../elsewhere.mp4'), '');
  h.ui.openSourceSupplementPreview({id:999}, {path:'elsewhere.mp4'});
  assert.equal(h.ui.sourceResources.preview_path, member.candidates[0].path);
  assert.equal(JSON.stringify(h.ui.sourceResources.supplementForms[12]), originalForm);
  assert.equal(h.requests.length, 2, 'playing a preview does not enqueue or save anything');
});

test('switching or closing preview releases the player without changing selected files', async () => {
  const h = await inspectPublishedSupplement();
  const member = h.ui.sourceResources.supplements.resources[0];
  const actions = [];
  h.document.getElementById = id => id === 'source-supplement-preview' ? {
    pause: () => actions.push('pause'), removeAttribute: name => actions.push('remove:' + name), load: () => actions.push('load'),
  } : null;
  h.ui.openSourceSupplementPreview(member, member.candidates[0]);
  h.ui.handleSourceSupplementPreviewError();
  assert.match(h.ui.sourceResources.preview_error, /CD2/);
  h.ui.openSourceSupplementPreview(member, member.candidates[1]);
  assert.equal(h.ui.sourceResources.preview_name, '第二段.mp4');
  assert.equal(h.ui.sourceResources.preview_error, '');
  h.ui.handleSourceSupplementPreviewError({currentTarget:{dataset:{previewMember:'12', previewPath:member.candidates[0].path}}});
  assert.equal(h.ui.sourceResources.preview_error, '', 'a detached player error cannot replace the active preview');
  h.ui.closeSourceResources();
  assert.equal(h.ui.sourceResources.preview_member, 0);
  assert.equal(h.ui.sourceResources.preview_path, '');
  assert.equal(h.ui.sourceSupplementPreviewUrl(), '');
  assert.deepEqual(actions.slice(-3), ['pause', 'remove:src', 'load']);
  assert.deepEqual([...h.ui.sourceResources.supplementForms[12].selected_paths], []);
});

test('refresh clears preview immediately and a late inspection cannot populate another film', async () => {
  const h = await inspectPublishedSupplement();
  const member = h.ui.sourceResources.supplements.resources[0];
  h.ui.openSourceSupplementPreview(member, member.candidates[0]);
  const pending = h.ui.inspectSourceSupplements();
  assert.equal(h.ui.sourceResources.preview_path, '');
  h.ui.closeSourceResources();
  const next = h.ui.openSourceResources({...publishedVideo, code:'another-film'});
  await flush();
  h.requests[3].resolve(response({success:true, resources:[], resource_count:1, supplements:null}));
  await next;
  h.requests[2].resolve(response(supplement));
  await pending;
  assert.equal(h.ui.sourceResources.video.code, 'another-film');
  assert.equal(h.ui.sourceResources.supplements, null);
  assert.equal(h.ui.sourceResources.preview_path, '');
});

test('a published film with a new supplemental batch can enter video confirmation again', async () => {
  const h = await inspectPublishedSupplement();
  assert.equal(h.ui.sourceResources.batch, null,
    'a completed original source batch is distinct from the new supplement batch');
  const html = fs.readFileSync('app/templates/index.html', 'utf8');
  const start = html.indexOf('id="source-resources-dialog"');
  const markup = html.slice(start, html.indexOf('<!-- Save only:', start));
  const entries = [...markup.matchAll(/<button\b([^>]*@click="[^"]*(?:reviewSourceResources|[Rr]eview[Ss]ource[Ss]upplement)[^"]*"[^>]*)>/g)];
  assert.ok(entries.some(([, attributes]) => !attributes.includes('v-if=') || /supplements/.test(attributes)),
    'the only video confirmation entry is hidden behind sourceResources.batch.state=review; the new supplement batch never unlocks it');
});

test('supplement video review opens from existing candidates and closes back without changing the original video', async () => {
  const h = await inspectPublishedSupplement();
  const film = {...h.ui.sourceResources.video};
  const member = h.ui.sourceResources.supplements.resources[0];
  await h.ui.reviewSourceSupplement(member);
  assert.equal(h.requests.length, 2, 'reviewing inspected candidates does not call the original collection endpoints');
  assert.equal(h.ui.collectionReview.review_scope, 'supplement');
  assert.equal(h.ui.collectionReview.supplement_member_id, 12);
  assert.equal(h.ui.collectionReview.supplement_revision, supplement.revision);
  assert.equal(h.ui.collectionReview.candidates.length, 2);
  assert.equal(h.ui.sourceResources.show, false);
  h.ui.openCollectionPreview(member.candidates[0]);
  assert.match(h.ui.collectionPreviewUrl(member.candidates[0].path), /source-resources\/supplements\/12\/preview\?/);
  const focused = [];
  h.document.getElementById = id => ({focus: () => focused.push(id)});
  h.ui.closeCollectionReview();
  await flush();
  assert.equal(h.ui.sourceResources.show, true);
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.ui.collectionReview.preview_path, '');
  assert.ok(focused.includes('source-supplement-review-12'));
  assert.deepEqual(h.ui.sourceResources.video, film);
});

for (const [mode, decision] of [['single', 'alternative'], ['multipart', 'parts'], ['collection', 'collection']]) {
  test(`supplement ${mode} saves only content judgment with fresh candidate inspection`, async () => {
    const h = await inspectPublishedSupplement();
    const member = h.ui.sourceResources.supplements.resources[0];
    await h.ui.reviewSourceSupplement(member);
    h.ui.setCollectionReviewMode(mode);
    h.ui.collectionReview.selected_path = member.candidates[1].path;
    h.ui.collectionReview.selected_paths = [member.candidates[1].path, member.candidates[0].path];
    h.ui.collectionReview.supplement_note = '看过预览后确认';
    const saving = h.ui.resolveCollectionReview();
    assert.equal(h.requests.length, 3);
    assert.match(h.requests[2].url, /source-resources\/supplements\/12$/);
    assert.equal(h.requests[2].options.method, 'PATCH');
    const payload = JSON.parse(h.requests[2].options.body);
    assert.equal(payload.decision, decision);
    assert.equal(payload.revision, supplement.revision);
    assert.equal(payload.note, '看过预览后确认');
    const expectedPaths = mode === 'single' ? [member.candidates[1].path]
      : mode === 'multipart' ? [member.candidates[1].path, member.candidates[0].path] : member.candidates.map(item => item.path);
    assert.deepEqual(payload.selected_paths, expectedPaths);
    const fresh = {...supplement, revision:'b'.repeat(64), resources:[{...member, decision, selected_paths:expectedPaths, note:payload.note}]};
    h.requests[2].resolve(response(fresh));
    await flush();
    assert.match(h.requests[3].url, /source-resources\/supplements$/);
    assert.equal(h.requests[3].options, undefined);
    h.requests[3].resolve(response(fresh));
    await saving;
    assert.equal(h.ui.collectionReview.show, false);
    assert.equal(h.ui.sourceResources.show, true);
    assert.equal(h.ui.sourceResources.supplements.revision, fresh.revision);
    assert.deepEqual([...h.ui.sourceResources.supplementForms[12].selected_paths], expectedPaths);
    assert.equal(h.ui.sourceResources.video.in_emby, 1);
    assert.equal(h.ui.sourceResources.video.mdc_status, 'done');
    assert.equal(h.requests.some(request => /resolve-collection-review|\/collection-review$/.test(request.url)), false);
  });
}

test('completed supplemental judgments remain read only with preview available', async () => {
  const h = await inspectPublishedSupplement();
  h.ui.sourceResources.supplements.batch.state = 'reviewed';
  const member = h.ui.sourceResources.supplements.resources[0];
  await h.ui.reviewSourceSupplement(member);
  assert.equal(h.ui.collectionReview.supplement_readonly, true);
  await h.ui.resolveCollectionReview('collection');
  assert.equal(h.requests.length, 2);
  h.ui.openCollectionPreview(member.candidates[0]);
  assert.match(h.ui.collectionPreviewUrl(member.candidates[0].path), /supplements\/12\/preview/);
});

test('late supplemental judgment cannot replace another film or reopen its review', async () => {
  const h = await inspectPublishedSupplement();
  const member = h.ui.sourceResources.supplements.resources[0];
  await h.ui.reviewSourceSupplement(member);
  h.ui.collectionReview.selected_path = member.candidates[0].path;
  const saving = h.ui.resolveCollectionReview('single');
  const next = h.ui.openSourceResources({...publishedVideo, code:'another-film'});
  await flush();
  h.requests[3].resolve(response({success:true, resources:[], resource_count:1, supplements:null}));
  await next;
  h.requests[2].resolve(response({...supplement, revision:'c'.repeat(64)}));
  await saving;
  assert.equal(h.ui.sourceResources.video.code, 'another-film');
  assert.equal(h.ui.sourceResources.supplements, null);
  assert.equal(h.ui.collectionReview.show, false);
  assert.equal(h.requests.length, 4);
});

test('the original primary video confirmation keeps its publishing endpoint after supplemental review', async () => {
  const h = await inspectPublishedSupplement();
  await h.ui.reviewSourceSupplement(h.ui.sourceResources.supplements.resources[0]);
  h.ui.closeCollectionReview();
  const open = h.ui.openCollectionReview({code:'original-review', title:'原有审核影片'});
  h.requests[2].resolve(response({success:true, resources_ready:true, review_revision:'a'.repeat(64), source_folder:'/staging/original', candidates:[{path:'main.mp4',name:'主视频'}], candidate_count:1}));
  await open;
  assert.equal(h.ui.collectionReview.review_scope, 'primary');
  assert.equal(h.ui.collectionReview.supplement_readonly, false);
  const submit = h.ui.resolveCollectionReview('single');
  assert.match(h.requests[3].url, /original-review\/resolve-collection-review$/);
  assert.equal(h.requests[3].options.method, 'POST');
  assert.deepEqual(JSON.parse(h.requests[3].options.body), {action:'single',review_revision:'a'.repeat(64),candidate_path:'main.mp4',candidate_paths:null});
  h.requests[3].resolve(response({success:true, queued:true, job_id:21}));
  await submit;
  assert.equal(h.ui.collectionReview.show, false);
});
