const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');
const video = {code:'test1',title:'测试影片',mdc_status:'collection_review'};
const snapshot = {success:true,resource_count:3,resources:[1,2,3].map(id=>({id,included:true,status:'success'})),batch:{state:'review'}};

test('source resource dialog opens read-only and supports many links', async () => {
  const h=createUI();const open=h.ui.openSourceResources(video);await flush();
  assert.equal(h.requests.length,1);assert.equal(h.requests[0].options,undefined);
  h.requests[0].resolve(response({...snapshot,resources:Array.from({length:61},(_,id)=>({id})),resource_count:61}));await open;
  assert.equal(h.ui.sourceResources.resources.length,61);
  h.ui.closeSourceResources();assert.equal(h.ui.sourceResources.show,false);
});

test('late fetch cannot replace another video or reopen closed dialog', async () => {
  const h=createUI();const first=h.ui.openSourceResources(video);await flush();
  h.ui.closeSourceResources();const second=h.ui.openSourceResources({...video,code:'test2'});await flush();
  h.requests[1].resolve(response(snapshot));await second;
  h.requests[0].resolve(response({...snapshot,resources:[]}));await first;
  assert.equal(h.ui.sourceResources.video.code,'test2');assert.equal(h.ui.sourceResources.resources.length,3);
});

test('include decision is explicit and repeated clicks do not duplicate writes', async () => {
  const h=createUI();const open=h.ui.openSourceResources(video);await flush();h.requests[0].resolve(response(snapshot));await open;
  const saving=h.ui.changeSourceResource('include',snapshot.resources[0]);
  const duplicate=h.ui.changeSourceResource('include',snapshot.resources[0]);
  assert.equal(h.requests.length,2);assert.equal(h.requests[1].options.method,'PATCH');
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{included:false});
  h.requests[1].resolve(response({...snapshot,resources:[{id:1,included:false}]}));await saving;await duplicate;
  assert.equal(h.ui.sourceResources.resources[0].included,false);
});

test('submit is queued once and conflicts preserve the dialog', async () => {
  const h=createUI();const open=h.ui.openSourceResources(video);await flush();h.requests[0].resolve(response(snapshot));await open;
  const saving=h.ui.changeSourceResource('submit');h.ui.changeSourceResource('submit');
  assert.equal(h.requests.length,2);assert.equal(h.requests[1].options.method,'POST');assert.match(h.requests[1].url,/source-resources\/submit$/);
  h.requests[1].resolve(response({detail:'发布任务尚未完成'}, {},409));await saving;
  assert.equal(h.ui.sourceResources.show,true);assert.match(h.ui.sourceResources.error,/发布任务/);
});

test('both library views lead to the workbench resource management and readiness still blocks publish', () => {
  const html=fs.readFileSync('app/templates/index.html','utf8');
  assert.equal((html.match(/资源与补充 · 去工作台<\/span>/g)||[]).length,2);
  assert.match(fs.readFileSync('app/static/workbench.js','utf8'),/act\('resources'\)/);
  assert.ok(html.includes("!collectionReview.resources_ready"));
  assert.match(html,/role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="source-resources-title"/);
  assert.match(html,/@keydown="sourceResourceKey"/);
});

test('collection primary action opens multi-source management before archive confirmation', async () => {
  const h=createUI();const action=h.ui.archiveCollection({...video,media_type:'collection',source_resource_count:3});await flush();
  assert.equal(h.requests.length,1);assert.match(h.requests[0].url,/source-resources$/);assert.equal(h.requests[0].options,undefined);
  h.requests[0].resolve(response(snapshot));await action;
  assert.equal(h.ui.sourceResources.show,true);
});
