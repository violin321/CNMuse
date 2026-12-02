const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');
const video={code:'test1',title:'中性测试',in_emby:1};
const sourceCheck={state:'ok',last_checked_at:new Date().toISOString()};
const sourceFreshness={status:'fresh',last_checked_at:sourceCheck.last_checked_at,expires_at:new Date(Date.now()+86400000).toISOString(),ttl_hours:24};
const sourceReview={source_revision:'f'.repeat(64),source_freshness:sourceFreshness,can_transfer:true};
const state={success:true,resource_count:3,resources:[],source_check:sourceCheck,source_review:sourceReview,supplements:{success:true,revision:'a'.repeat(64),source_check:sourceCheck,source_review:sourceReview,batch:{state:'review'},resources:[{id:2,decision:'pending',selected_paths:[],candidates:[]}],available_count:0,rejected_count:1}};
async function open(h,snapshot=state){ const ready=h.ui.openSourceResources({...video});await flush();h.requests[0].resolve(response(snapshot));await flush();h.requests[1].resolve(response(snapshot.supplements));await ready; }
test('supplement candidates load read only and classification remains explicit',async()=>{
 const h=createUI();await open(h); const loading=h.ui.inspectSourceSupplements();
 assert.equal(h.requests[2].options,undefined);
 h.requests[2].resolve(response({...state.supplements,resources:[{id:2,decision:'pending',candidates:[{path:'one.mp4'}]}]}));await loading;
 assert.equal(h.ui.sourceResources.supplementForms[2].decision,'pending');
 await h.ui.saveSourceSupplement(h.ui.sourceResources.supplements.resources[0]);
 assert.equal(h.requests.length,3);assert.match(h.ui.sourceResources.error,/内容分类/);
});
test('explicit rejected retry queues once with dedicated payload',async()=>{
 const h=createUI();await open(h);
 const action=h.ui.changeSourceResource('retry_supplements');h.ui.changeSourceResource('retry_supplements');
 assert.equal(h.requests.length,3);assert.match(h.requests[2].url,/supplements$/);
 assert.deepEqual(JSON.parse(h.requests[2].options.body),{retry_rejected:true,source_revision:'f'.repeat(64)});
 h.requests[2].resolve(response({success:true,queued:true,job_id:9,message:'已排队'}));await action;
});
test('late landing inspection cannot populate another film dialog',async()=>{
 const h=createUI();await open(h);const pending=h.ui.inspectSourceSupplements();
 h.ui.closeSourceResources();const other=h.ui.openSourceResources({...video,code:'test2'});await flush();
 h.requests[3].resolve(response({...state,supplements:null}));await other;
 h.requests[2].resolve(response(state.supplements));await pending;
 assert.equal(h.ui.sourceResources.video.code,'test2');assert.equal(h.ui.sourceResources.supplements,null);
});
test('decision includes revision and conflict retains user input',async()=>{
 const h=createUI();await open(h);h.ui.sourceResources.supplementForms[2]={decision:'parts',selected_paths:['one.mp4'],note:'确认分段'};
 const pending=h.ui.saveSourceSupplement({id:2});const req=h.requests[2];
 assert.equal(req.options.method,'PATCH');assert.equal(JSON.parse(req.options.body).revision,'a'.repeat(64));
 req.resolve(response({detail:'资源已变化'}, {},409));await pending;
 assert.equal(h.ui.sourceResources.show,true);assert.equal(h.ui.sourceResources.supplementForms[2].note,'确认分段');
});
test('library filters and source recheck controls expose followups',()=>{
 const html=fs.readFileSync('app/templates/index.html','utf8');
 for(const value of ['supplement','missing','conflict','redirect']) assert.ok(html.includes('value="'+value+'"'));
 assert.ok(html.includes('settings.source_recheck_enabled'));assert.ok(html.includes('settings.source_recheck_batch_size'));
 assert.match(html,/libraryIntakeMeta\(v\)\.pending/);
 assert.match(fs.readFileSync('app/static/workbench.js','utf8'),/v\.supplement_pending_count>0/);
});
test('existing collection action preserves original workflow after supplemental history',async()=>{
 const source=fs.readFileSync('app/static/app.js','utf8');
 const h=createUI({code:'const confirm = () => false;\n'+source});
 await h.ui.archiveCollection({...video,media_type:'collection',source_resource_count:3,supplement_resource_count:2});
 assert.equal(h.requests.length,0);assert.equal(h.ui.sourceResources.show,false);
});

function reviewedState(review, sourceState='ok') {
 review={...review,source_freshness:sourceFreshness};
 return {...state, source_check:{...sourceCheck,state:sourceState}, source_review:review,
   supplements:{...state.supplements,source_review:review,source_check:{...sourceCheck,state:sourceState}}};
}
test('source change requires explicit review and sends the exact current source revision',async()=>{
 const review={source_revision:'a'.repeat(64),primary_in_current:false,requires_source_change_confirmation:true,
   can_confirm_source_change:true,can_transfer:false,blocked_reason:'请确认源页新链接，原主链保留'};
 const h=createUI();await open(h,reviewedState(review,'magnet_conflict'));
 assert.equal(h.ui.canTransferSourceSupplements.value,false);
 await h.ui.changeSourceResource('supplements');
 assert.equal(h.requests.length,2);assert.equal(h.ui.sourceResources.error,review.blocked_reason);
 h.ui.sourceResources.confirm_source_change=true;
 assert.equal(h.ui.canTransferSourceSupplements.value,true);
 const submit=h.ui.changeSourceResource('supplements');
 assert.deepEqual(JSON.parse(h.requests[2].options.body),{source_revision:'a'.repeat(64),confirm_source_change:true});
 h.requests[2].resolve(response({success:true,queued:true,job_id:19,message:'已排队'}));await submit;
 h.ui.closeSourceResources();assert.equal(h.ui.sourceResources.confirm_source_change,false);
});
test('a changed source revision clears a previous source-change confirmation',async()=>{
 const review={source_revision:'a'.repeat(64),primary_in_current:false,requires_source_change_confirmation:true,
   can_confirm_source_change:true,can_transfer:false};
 const h=createUI();await open(h,reviewedState(review,'magnet_conflict'));
 h.ui.sourceResources.confirm_source_change=true;
 const inspect=h.ui.inspectSourceSupplements();
 h.requests[2].resolve(response({...state.supplements,source_review:{...review,source_revision:'b'.repeat(64)}}));await inspect;
 assert.equal(h.ui.sourceResources.confirm_source_change,false);
 assert.equal(h.ui.canTransferSourceSupplements.value,false);
});
test('normal additions carry a source revision and rejected retries retain their dedicated flag',async()=>{
 const review={source_revision:'c'.repeat(64),primary_in_current:true,can_transfer:true,
   requires_source_change_confirmation:false,can_confirm_source_change:false};
 const h=createUI();await open(h,reviewedState(review));
 const submit=h.ui.changeSourceResource('retry_supplements');
 assert.deepEqual(JSON.parse(h.requests[2].options.body),{retry_rejected:true,source_revision:'c'.repeat(64)});
 h.requests[2].resolve(response({success:true,queued:true,job_id:20,message:'已排队'}));await submit;
});
test('redirected source pages stay blocked even with an old checked confirmation',async()=>{
 const review={source_revision:'redirect-source',primary_in_current:false,requires_source_change_confirmation:true,
   can_confirm_source_change:true,can_transfer:false,blocked_reason:'源页跳转，不能确认当前作品'};
 const h=createUI();await open(h,reviewedState(review,'redirect'));
 h.ui.sourceResources.confirm_source_change=true;
 assert.equal(h.ui.canTransferSourceSupplements.value,false);
 await h.ui.changeSourceResource('supplements');
 assert.equal(h.requests.length,2);assert.equal(h.ui.sourceResources.error,review.blocked_reason);
 const html=fs.readFileSync('app/templates/index.html','utf8');
 assert.match(html,/我已核对源页变化，单独转存当前新链接，保留原片/);
 assert.match(html,/resource\.role_label/);
 assert.match(html,/原主链接（保留）/);
 assert.match(html,/sourceResources\.source_review\.primary_magnet/);
 assert.match(html,/补充文件尚未发布，原入库版本保留/);
});


test('workbench supplemental review selects the current review batch without opening a historical save flow',async()=>{
 const h=createUI();const opening=h.ui.openSourceResources({...video,supplement_review_batch_id:7});await flush();
 h.requests[0].resolve(response(state));await flush();
 assert.equal(h.requests[1].url,'/api/videos/test1/source-resources/supplements?batch_id=7');
 h.requests[1].resolve(response({...state.supplements,batch:{id:7,state:'review'}}));await opening;
 assert.equal(h.ui.sourceResources.supplements.batch.id,7);assert.equal(h.requests.length,2);
 assert.ok(h.requests.every(r=>!r.options?.method || r.options.method==='GET'));
});
