const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');

test('both library views hand ingestion to the workbench and retain only browsing helpers',()=>{
 const html=fs.readFileSync('app/templates/index.html','utf8');
 const library=html.slice(html.indexOf('<div v-show="currentTab === \'videos\'"'),html.indexOf('<!-- ==================== TAB 3:'));
 for(const action of ['pushSingleVideo','archiveCollection','openCollectionReview','openCollectionLeftovers','openSharedResource','openMdcShortCodeReview','openResourceReplacement','openVideoMagnetEditor','openVideoStatusEditor','openSourceResources','organizeVideo','organizeAllVideos','batchPushVideos','batchOrganizeVideos','batchDeleteVideos','deleteVideo','deleteActorFromLibrary','toggleVideoSelection','toggleAllVisibleVideos']) {
   assert.ok(!library.includes('@click="'+action+'(') && !library.includes('@click="'+action+'"') && !library.includes('@click.stop="'+action+'('),action);
 }
 assert.equal((library.match(/<span>入库处理<\/span>/g)||[]).length,2);
 assert.equal((library.match(/libraryIntakeMeta\(v\)\.label/g)||[]).length,2);
 assert.ok(library.includes('copyText(v.magnet)'));assert.ok(library.includes('openScreenshotViewer'));
 assert.ok(library.includes('/nfo'));assert.ok(library.includes(':href="v.detail_url"'));
 assert.ok(!library.includes('批量转存'));assert.ok(!library.includes('全选当前页'));
});

test('opening exact workflow and returning to the library preserves its browsing filters',async()=>{
 const h=createUI();h.ui.currentTab.value='videos';
 Object.assign(h.ui.videoFilter,{q:'browsing title',actor:'kept actor',resource_attention:'missing',emby_status:'in_emby',page:3});
 const before={...h.ui.videoFilter};h.ui.openWorkbench({code:'outside-subscription'});
 assert.equal(h.ui.currentTab.value,'tasks');assert.equal(h.ui.workbenchRequest.value.code,'outside-subscription');
 assert.deepEqual({...h.ui.videoFilter},before);assert.equal(h.requests.length,0);
 await h.ui.handleWorkbenchAction('library',{code:'outside-subscription'});
 assert.equal(h.ui.currentTab.value,'videos');assert.deepEqual({...h.ui.videoFilter},before);
});

test('original resource preview is reachable in workbench and remains lazy until requested',async()=>{
 const h=createUI();h.ui.openWorkbench({code:'qa-one'});
 await h.ui.handleWorkbenchAction('preview',{code:'qa-one',title:'A local fixture',magnet:'magnet:?xt=urn:btih:fixture'});
 assert.equal(h.ui.currentTab.value,'tasks');assert.equal(h.ui.workbenchPreview.show,true);
 assert.equal(h.ui.workbenchOverlayOpen.value,true);assert.equal(h.requests.length,0);
 const reading=h.ui.loadPrimaryResourcePreview('workbench');
 assert.equal(h.requests[0].url,'/api/videos/qa-one/primary-resource');
 assert.equal(h.requests[0].options.method,undefined);
 h.requests[0].resolve(response({success:true,revision:'r1',candidates:[{id:'main',name:'main.mp4'}]}));await reading;
 assert.equal(h.ui.primaryResourcePreview.candidates.length,1);assert.equal(h.requests.length,1);
 h.ui.closeWorkbenchPreview();assert.equal(h.ui.workbenchOverlayOpen.value,false);
 assert.equal(h.ui.currentTab.value,'tasks');
});

test('unified library state never lets Emby membership hide pending verification or supplemental work',()=>{
 const h=createUI();
 for(const [stage,label] of [['metadata_conflict','元数据冲突'],['leftovers','剩余候选待确认'],['supplement_publish','补充内容待发布'],['awaiting_metadata','待核验元数据']]){
  const meta=h.ui.libraryIntakeMeta({in_emby:1,intake_pending:true,intake_stage:stage,intake_label:label,intake_group:'attention'});
  assert.equal(meta.label,label);assert.equal(meta.pending,true);assert.equal(meta.stage,stage);
 }
 assert.equal(h.ui.libraryIntakeMeta({in_emby:1,intake_pending:false,intake_stage:'complete',intake_label:'已完成',intake_group:'done'}).pending,false);
});

test('legacy library fallback puts shared review before leftovers and preserves higher priority conflicts',()=>{
 const h=createUI();
 const dual={in_emby:1,shared_review_pending_count:1,leftover_candidate_count:5};
 assert.equal(h.ui.libraryIntakeMeta(dual).label,'共享资源待确认');
 assert.equal(h.ui.libraryIntakeMeta(dual).pending,true);
 assert.equal(h.ui.libraryIntakeMeta({...dual,mdc_status:'metadata_conflict'}).label,'元数据冲突');
 assert.equal(h.ui.libraryIntakeMeta({...dual,mdc_status:'verification_pending'}).label,'待核验元数据');
 assert.equal(h.ui.libraryIntakeMeta({...dual,shared_review_pending_count:0}).label,'剩余候选待确认');
});

test('the shared review handoff opens the shared overview even when remaining candidates also exist',async()=>{
 const h=createUI();
 const opening=h.ui.handleWorkbenchAction('shared',{code:'dual-review',title:'合成双待办',shared_review_pending_count:1,leftover_candidate_count:5});
 assert.equal(h.requests[0].url,'/api/videos/dual-review/shared-resource');
 assert.equal(h.requests[0].options,undefined);
 h.requests[0].resolve(response({success:true,candidates:[],related_videos:[]}));await opening;
 assert.equal(h.ui.sharedResourceReview.show,true);
 assert.equal(h.ui.leftoverReview.show,false);
 assert.equal(h.requests.length,1);
});

test('notifications that name both a job and a film enter that film workflow without a write',()=>{
 const h=createUI();h.ui.openNotificationTarget({job_id:8782,video_code:'qa-one'});
 assert.equal(h.ui.currentTab.value,'tasks');assert.equal(h.ui.workbenchRequest.value.code,'qa-one');
 assert.equal(h.requests.length,0);
});

test('workbench publication opens the exact still-unpublished batch and does not publish on open',async()=>{
 const h=createUI();h.ui.openWorkbench({code:'qa-one'});
 const opening=h.ui.handleWorkbenchAction('publication',{code:'qa-one',supplement_publish_batch_id:7});await flush();
 assert.equal(h.ui.supplementPublication.show,true);assert.equal(h.ui.supplementPublication.batch_id,7);
 assert.equal(h.requests[0].url,'/api/videos/qa-one/supplement-publications?batch_id=7');
 h.requests[0].resolve(response({success:true,supplements:{batch:{id:7},resources:[]},batches:[],publications:[]}));await opening;
 assert.equal(h.ui.currentTab.value,'tasks');assert.equal(h.ui.supplementPublication.error,'');assert.equal(h.ui.supplementPublication.review_seed,null);assert.ok(h.requests.every(r=>!r.options?.method || r.options.method==='GET'));
});
