const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

test('shared resource warnings remain visible alongside available candidates and reset on reopen', async () => {
  const h=createUI(), {ui,requests}=h;
  const open=ui.openSharedResource({code:'source'});
  requests[0].resolve(response({success:true,message:'现有候选',warning:'已跳过一条损坏的旧资源记录',candidates:[{id:1}],related_videos:[]}));
  await open;
  assert.equal(ui.sharedResourceReview.warning,'已跳过一条损坏的旧资源记录');
  assert.equal(ui.sharedResourceReview.candidates.length,1);
  ui.closeSharedResource();
  const reopen=ui.openSharedResource({code:'another'});
  assert.equal(ui.sharedResourceReview.warning,'');
  requests[1].resolve(response({success:true,candidates:[],related_videos:[]}));await reopen;
  assert.equal(ui.sharedResourceReview.warning,'');
});

test('a shared-magnet response opens review without treating the accepted transfer as failed', async () => {
  const h = createUI(), {ui, requests} = h;
  const video = {code: 'target', title: 'Target', download_status: 'success'};
  const pending = ui.pushSingleVideo(video);
  requests[0].resolve(response({success: false, shared_resource: true,
    transfer_outcome: 'shared_resource_review', message: '已有相同磁链'}, {}, 409));
  await flush();
  assert.equal(ui.sharedResourceReview.show, true);
  assert.equal(video.download_status, 'success');
  assert.equal(h.pending('/api/videos/target/shared-resource').length, 1);
  await h.settle({success: true, related_videos: [{code: 'source'}], candidates: []});
  await pending;
  assert.equal(requests.filter(r => r.options?.method === 'POST').length, 1);
  assert.equal(ui.toasts.value[0].type, 'warning');
});

test('ordinary transfers never open or fetch staged candidates by default', async () => {
  const h = createUI(), {ui, requests} = h;
  const pending = ui.pushSingleVideo({code: 'target', download_status: 'pending'});
  requests[0].resolve(response({success: true, transfer_outcome: 'submitted'}));
  await h.settle({success: true});
  await pending;
  assert.equal(ui.sharedResourceReview.show, false);
  assert.equal(ui.leftoverReview.show, false);
  assert.equal(requests.some(r => /shared-resource|collection-leftovers/.test(r.url)), false);
});

test('opening a shared source reveals candidates and suggests the current target without saving or publishing', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.sharedResourceReview.show = true;
  ui.sharedResourceReview.code = 'target';
  const pending = ui.openSharedCandidateSource({code: 'source', title: 'Source'});
  assert.equal(ui.sharedResourceReview.show, false);
  assert.equal(requests[0].url, '/api/videos/source/collection-leftovers/refresh');
  requests[0].resolve(response({success: true, candidates: [{id: 1, state: 'pending_review'}]}));
  await pending;
  assert.equal(ui.leftoverReview.code, 'source');
  assert.equal(ui.leftoverReview.title, 'Source');
  assert.equal(ui.leftoverReview.target_code, 'target');
  assert.equal(ui.leftoverReview.selected_ids.length, 0);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].options?.method, 'POST');
});

test('a saved assignment is preserved when a shared source is reopened', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.sharedResourceReview.code = 'target';
  const pending = ui.openSharedCandidateSource({code: 'source'});
  requests[0].resolve(response({success: true,
    candidates: [{id: 1, state: 'assigned_pending', assigned_code: 'saved-target'}]}));
  await pending;
  assert.equal(ui.leftoverReview.target_code, 'saved-target');
  assert.deepEqual([...ui.leftoverReview.selected_ids], [1]);
  assert.equal(requests.length, 1);
});

test('failed candidate reads do not reopen the dialog or publish anything', async () => {
  const h = createUI(), {ui, requests} = h;
  ui.sharedResourceReview.code = 'target';
  const pending = ui.openSharedCandidateSource({code: 'source'});
  requests[0].resolve(response({detail: '暂存区不可用'}, {}, 503));
  await pending;
  assert.equal(ui.leftoverReview.show, false);
  assert.equal(ui.leftoverReview.target_code, '');
  assert.equal(requests.length, 1);
});

test('retained source carries its generation through read, preview, grouping, publishing and ignore', async () => {
  const h=createUI(),{ui,requests}=h;
  h.window.confirm = () => true;
  ui.sharedResourceReview.code='target';
  const opening=ui.openSharedCandidateSource({code:'source',title:'保留的旧资源',resource_id:7});
  assert.equal(requests[0].url,'/api/videos/source/collection-leftovers/refresh?resource_id=7');
  requests[0].resolve(response({success:true,candidates:[{id:3,state:'pending_review',candidate_path:'main.mp4'}]}));await opening;
  assert.equal(ui.leftoverReview.resource_id,7);
  assert.match(ui.leftoverPreviewUrl('main.mp4'),/path=main.mp4&resource_id=7$/);
  ui.leftoverReview.selected_ids=[3];
  const assigning=ui.assignCollectionLeftovers();
  assert.equal(requests[1].url,'/api/videos/source/collection-leftovers/assign?resource_id=7');
  requests[1].resolve(response({success:true}));await assigning;
  const publishing=ui.publishAssignedCollectionLeftovers('single');
  assert.equal(requests[2].url,'/api/videos/source/collection-leftovers/publish-assigned?resource_id=7');
  requests[2].resolve(response({success:true,queued:true,job_id:9}));await publishing;
  const ignoring=ui.ignoreCollectionLeftover({id:3});
  await flush();
  const ignoreRequest=requests.find(r => r.url.includes('/collection-leftovers/3/ignore'));
  assert.equal(ignoreRequest.url,'/api/videos/source/collection-leftovers/3/ignore?resource_id=7');
  ignoreRequest.resolve(response({success:true}));await ignoring;
});

test('late old-resource reads cannot populate a newer resource window',async()=>{
  const h=createUI(),{ui,requests}=h;
  const old=ui.openCollectionLeftovers({code:'same',resource_id:1});
  const current=ui.openCollectionLeftovers({code:'same'});
  requests[1].resolve(response({success:true,candidates:[{id:9,name:'new',state:'pending_review'}]}));await current;
  requests[0].resolve(response({success:true,candidates:[{id:1,name:'old',state:'pending_review'}]}));await old;
  assert.equal(ui.leftoverReview.resource_id,0);
  assert.equal(ui.leftoverReview.candidates[0].name,'new');
});
