const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');
const film={code:'supplement-finish',title:'补充内容审核',in_emby:1};
const supplement={success:true,revision:'a'.repeat(64),batch:{state:'review'},resources:[{id:12,decision:'alternative',selected_paths:['new.mp4'],note:'已比对',candidates:[{path:'new.mp4',name:'new.mp4'}]}]};
async function open(h){
  const pending=h.ui.openSourceResources({...film});await flush();
  h.requests[0].resolve(response({success:true,resources:[],resource_count:2,supplements:supplement}));await flush();
  h.requests[1].resolve(response(structuredClone(supplement)));await pending;
}

test('finishing a supplemental batch closes the dialog, releases players and refreshes workbench and library',async()=>{
  const h=createUI();await open(h);
  h.ui.openSourceSupplementPreview(h.ui.sourceResources.supplements.resources[0],supplement.resources[0].candidates[0]);
  Object.assign(h.ui.primaryResourcePreview,{owner:'source',code:film.code,revision:'b'.repeat(64),candidate_id:'c'.repeat(64)});
  const calls=[];
  h.document.getElementById=id=>['source-supplement-preview','primary-resource-preview-source'].includes(id)?{
    pause(){calls.push(id+':pause');},removeAttribute(name){calls.push(id+':'+name);},load(){calls.push(id+':load');}
  }:null;
  const before=h.ui.workbenchRevision.value;
  const pending=h.ui.saveSourceSupplement();await flush();
  assert.match(h.requests[2].url,/supplements\/finish$/);
  assert.equal(h.requests[2].options.method,'POST');
  assert.deepEqual(JSON.parse(h.requests[2].options.body),{revision:supplement.revision});
  h.requests[2].resolve(response({...supplement,revision:'d'.repeat(64),batch:{state:'reviewed'}}));await pending;await flush();
  assert.equal(h.ui.sourceResources.show,false);
  assert.equal(h.ui.sourceResources.saving,false);
  assert.equal(h.ui.sourceResources.preview_path,'');
  assert.equal(h.ui.primaryResourcePreview.owner,'');
  assert.ok(calls.includes('source-supplement-preview:pause'));
  assert.ok(calls.includes('primary-resource-preview-source:src'));
  assert.equal(h.ui.workbenchRevision.value,before+1);
  assert.ok(h.requests.some(request=>request.url.startsWith('/api/videos?')));
  assert.ok(h.requests.some(request=>request.url.startsWith('/api/notifications?')));
  await h.settle({success:true,videos:[],items:[],total:0});
});

test('failed batch completion keeps the dialog, selected judgment and server error visible',async()=>{
  const h=createUI();await open(h);
  const before=JSON.stringify(h.ui.sourceResources.supplementForms);
  const revision=h.ui.workbenchRevision.value;
  const pending=h.ui.saveSourceSupplement();await flush();
  h.requests[2].resolve(response({detail:'仍有补充资源未完成内容判断'}, {},409));await pending;
  assert.equal(h.ui.sourceResources.show,true);
  assert.equal(h.ui.sourceResources.saving,false);
  assert.match(h.ui.sourceResources.error,/未完成内容判断/);
  assert.equal(JSON.stringify(h.ui.sourceResources.supplementForms),before);
  assert.equal(h.ui.workbenchRevision.value,revision);
  assert.equal(h.requests.length,3);
});

test('saving one supplemental judgment keeps the batch dialog open for remaining resources',async()=>{
  const h=createUI();await open(h);
  const pending=h.ui.saveSourceSupplement(h.ui.sourceResources.supplements.resources[0]);await flush();
  assert.match(h.requests[2].url,/supplements\/12$/);
  assert.equal(h.requests[2].options.method,'PATCH');
  h.requests[2].resolve(response({...supplement,revision:'e'.repeat(64)}));await pending;await flush();
  assert.equal(h.ui.sourceResources.show,true);
  assert.equal(h.ui.sourceResources.saving,false);
  assert.equal(h.ui.sourceResources.supplements.batch.state,'review');
  assert.equal(h.ui.sourceResources.supplementForms[12].note,'已比对');
  await h.settle({success:true,videos:[],items:[],total:0});
});
