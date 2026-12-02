const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const video = {code:'sample one/#', title:'Neutral movie', in_emby:1};
const resource = {id:11,batch_id:7,status:'success',decision:'alternative',selected_paths:['disc/one.mp4','disc/two.mp4'],candidates:[
  {path:'disc/one.mp4',name:'one.mp4',size:101}, {path:'disc/two.mp4',name:'two.mp4',size:202},
  {path:'unreviewed.mp4',size:303}
]};
const state = {success:true,batches:[{id:8,state:'review'},{id:7,state:'reviewed'}],
  supplements:{revision:'a'.repeat(64),batch:{id:7,state:'reviewed'},resources:[resource,
    {id:12,batch_id:7,status:'uncertain',decision:'parts',selected_paths:['one.mp4'],candidates:[{path:'one.mp4',name:'other one.mp4',size:404}]},
    {id:13,batch_id:7,status:'success',decision:'duplicate',selected_paths:['duplicate.mp4'],candidates:[{path:'duplicate.mp4',size:505}]}]},
  publications:[]};
const plan = {id:'b'.repeat(32),revision:'c'.repeat(64),state:'draft',kind:'supplement',layout:'single',batch_id:7,
  manifest:{targets:['/115/library/Neutral/Neutral - CNMuse-version.mp4'],video_targets:['/115/library/Neutral/Neutral - CNMuse-version.mp4'],
    prepare_root:'/115/staging/test1/publication',archive_root:'/115/staging/test1/retained-original'}};
const plain = value => JSON.parse(JSON.stringify(value));
const primary = [{id:'d'.repeat(64),name:'Original A.mp4',size:505,source_label:'已发布原主资源'},
  {id:'e'.repeat(64),name:'Original B.mp4',size:606,source_label:'已发布原主资源'}];
const withPrimary = (overrides = {}) => ({...state, primary_files:{candidates:primary,error:''}, ...overrides});
async function open(h, data=state, film=video) {
  const pending=h.ui.openSupplementPublication(film);await flush();
  h.requests.at(-1).resolve(response(data));await pending;
}
async function prepare(h, publication=plan) {
  const pending=h.ui.prepareSupplementPublication();await flush();
  h.requests.at(-1).resolve(response({success:true,publication}));await pending;
}

test('opening the publication sheet only reads reviewed history and never queues files', async()=>{
  const h=createUI();await open(h);
  assert.match(h.requests[0].url,/sample%20one%2F%23\/supplement-publications$/);
  assert.equal(h.requests[0].options.method,undefined);
  assert.equal(h.ui.supplementPublication.batch_id,7);
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.selected.length,0);
  assert.equal(h.ui.supplementPublicationCandidates.value.length,3);
  assert.equal(h.ui.supplementPublicationPreviewUrl(),'');
});

test('single selection and cross-link ordered parts use only saved reviewed candidates',async()=>{
  const h=createUI();await open(h);
  const candidates=h.ui.supplementPublicationCandidates.value;
  h.ui.toggleSupplementPublicationFile(candidates[0]);
  h.ui.toggleSupplementPublicationFile(candidates[1]);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:11,path:'disc/two.mp4'}]);
  h.ui.setSupplementPublicationOption('layout','parts');
  h.ui.toggleSupplementPublicationFile(candidates[2]);
  h.ui.moveSupplementPublicationFile(1,-1);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:12,path:'one.mp4'},{member_id:11,path:'disc/two.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  h.ui.toggleSupplementPublicationFile({key:'forged',member_id:11,path:'unreviewed.mp4'});
  assert.equal(h.ui.supplementPublication.selected.length,2);
});

test('plan request pins reviewed batch revision and exact cross-link order without confirming',async()=>{
  const h=createUI();await open(h);
  h.ui.setSupplementPublicationOption('layout','parts');
  h.ui.setSupplementPublicationOption('kind','replace');
  const candidates=h.ui.supplementPublicationCandidates.value;
  h.ui.toggleSupplementPublicationFile(candidates[2]);h.ui.toggleSupplementPublicationFile(candidates[0]);
  const pending=h.ui.prepareSupplementPublication();await flush();
  const request=h.requests.at(-1);
  assert.match(request.url,/supplement-publications\/plan$/);
  assert.deepEqual(JSON.parse(request.options.body),{batch_id:7,revision:'a'.repeat(64),
    selected:[{member_id:12,path:'one.mp4'},{member_id:11,path:'disc/one.mp4'}],kind:'replace',layout:'parts'});
  request.resolve(response({success:true,publication:{...plan,kind:'replace',layout:'parts'}}));await pending;
  assert.equal(h.ui.supplementPublication.confirmed,false);
  assert.equal(h.ui.supplementPublication.show,true);
  await h.ui.confirmSupplementPublication();
  assert.equal(h.requests.length,2);
});

test('changing selected order or options invalidates a previous confirmation',async()=>{
  const h=createUI();await open(h);
  const candidates=h.ui.supplementPublicationCandidates.value;
  h.ui.toggleSupplementPublicationFile(candidates[0]);await prepare(h);
  h.ui.supplementPublication.confirmed=true;
  h.ui.setSupplementPublicationOption('layout','parts');
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.confirmed,false);
  h.ui.toggleSupplementPublicationFile(candidates[2]);await prepare(h);
  h.ui.supplementPublication.confirmed=true;
  h.ui.moveSupplementPublicationFile(0,1);
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.confirmed,false);
});

test('plan failure keeps file selection and user options for correction',async()=>{
  const h=createUI();await open(h);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);
  h.ui.setSupplementPublicationOption('kind','replace');
  const before=JSON.stringify(h.ui.supplementPublication.selected);
  const pending=h.ui.prepareSupplementPublication();await flush();
  h.requests.at(-1).resolve(response({detail:'原片目录尚未核验'}, {},409));await pending;
  assert.equal(h.ui.supplementPublication.show,true);
  assert.equal(h.ui.supplementPublication.kind,'replace');
  assert.equal(JSON.stringify(h.ui.supplementPublication.selected),before);
  assert.match(h.ui.supplementPublication.error,/尚未核验/);
});

test('explicit confirmation queues the exact saved plan once and closes after a valid receipt',async()=>{
  const h=createUI();await open(h);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);await prepare(h);
  h.ui.supplementPublication.confirmed=true;
  const pending=h.ui.confirmSupplementPublication();h.ui.confirmSupplementPublication();await flush();
  const requests=h.requests.filter(request=>request.url.endsWith('/confirm'));
  assert.equal(requests.length,1);
  assert.deepEqual(JSON.parse(requests[0].options.body),{revision:plan.revision,confirmed:true});
  requests[0].resolve(response({success:true,queued:true,job_id:42,publication:{...plan,state:'queued'}}));await pending;
  assert.equal(h.ui.supplementPublication.show,false);
});

test('confirmation failure or missing queue receipt preserves plan, checkbox and selection',async()=>{
  for(const body of [{detail:'发布确认已变化'}, {success:true,queued:true}, {success:true,queued:false,job_id:42}]) {
    const h=createUI();await open(h);
    h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);await prepare(h);
    h.ui.supplementPublication.confirmed=true;
    const pending=h.ui.confirmSupplementPublication();await flush();
    h.requests.at(-1).resolve(response(body,{},body.detail?409:200));await pending;
    assert.equal(h.ui.supplementPublication.show,true);
    assert.equal(h.ui.supplementPublication.confirmed,true);
    assert.equal(h.ui.supplementPublication.selected.length,1);
    assert.equal(h.ui.supplementPublication.plan.id,plan.id);
    assert.ok(h.ui.supplementPublication.error);
  }
});

test('historical batch switch clears prior plan and previews while stale responses stay isolated',async()=>{
  const h=createUI();await open(h);
  const candidate=h.ui.supplementPublicationCandidates.value[0];
  h.ui.openSupplementPublicationPreview(candidate);
  const pending=h.ui.loadSupplementPublications(8);await flush();
  const old=h.requests.at(-1);
  assert.match(old.url,/\?batch_id=8$/);
  assert.equal(h.ui.supplementPublicationPreviewUrl(),'');
  h.ui.closeSupplementPublication(false);
  assert.equal(old.options.signal.aborted,true);
  await open(h,{...state,supplements:{...state.supplements,batch:{id:9,state:'reviewed'}}},{code:'other',title:'Other'});
  old.resolve(response({...state,supplements:{...state.supplements,batch:{id:8,state:'review'}}}));await pending;
  assert.equal(h.ui.supplementPublication.video.code,'other');
  assert.equal(h.ui.supplementPublication.batch_id,9);
});

test('supplement playback is explicit, historical-batch scoped and released on close',async()=>{
  const h=createUI();await open(h);
  const candidate=h.ui.supplementPublicationCandidates.value[2];
  h.ui.openSupplementPublicationPreview(candidate);
  const url=new URL(h.ui.supplementPublicationPreviewUrl(),'http://localhost');
  assert.equal(url.searchParams.get('batch_id'),'7');
  assert.equal(url.searchParams.get('revision'),'a'.repeat(64));
  assert.equal(url.searchParams.get('path'),'one.mp4');
  assert.match(url.pathname,/supplements\/12\/preview$/);
  const calls=[];h.document.getElementById=id=>id==='supplement-publication-preview'?{
    pause(){calls.push('pause');},removeAttribute(name){calls.push(name);},load(){calls.push('load');}
  }:null;
  h.ui.closeSupplementPublication(false);
  assert.deepEqual(calls,['pause','src','load']);
  assert.equal(h.ui.supplementPublicationPreviewUrl(),'');
  assert.equal(h.requests.length,1);
});

test('publication can compare original primary video without an automatic media or write request',async()=>{
  const h=createUI();await open(h);
  const pending=h.ui.loadPrimaryResourcePreview('publication');await flush();
  h.requests.at(-1).resolve(response({success:true,revision:'d'.repeat(64),candidates:[{id:'e'.repeat(64),name:'Original.mp4'}]}));await pending;
  h.ui.openPrimaryResourcePreview('publication',h.ui.primaryResourcePreview.candidates[0]);
  assert.match(h.ui.primaryResourcePreviewUrl('publication'),/primary-resource\/preview\?/);
  assert.equal(h.requests.every(request=>!request.options?.method),true);
  h.ui.closeSupplementPublication(false);
  assert.equal(h.ui.primaryResourcePreview.owner,'');
});

test('review batches and excluded classifications cannot generate a plan',async()=>{
  const h=createUI();await open(h,{...state,supplements:{...state.supplements,batch:{id:8,state:'review'}}});
  assert.equal(h.ui.supplementPublicationCandidates.value.length,0);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
  await h.ui.prepareSupplementPublication();
  assert.equal(h.requests.length,1);
});

test('needs-review history requires fresh explicit confirmation before resuming exact plan',async()=>{
  const h=createUI();await open(h);
  h.ui.supplementPublication.confirmed=true;
  h.ui.viewSupplementPublication({...plan,state:'needs_review',error:'请核查文件'});
  assert.equal(h.ui.supplementPublication.confirmed,false);
  await h.ui.confirmSupplementPublication();assert.equal(h.requests.length,1);
  h.ui.supplementPublication.confirmed=true;
  const pending=h.ui.confirmSupplementPublication();await flush();
  assert.match(h.requests.at(-1).url,/\/resume$/);
  h.requests.at(-1).resolve(response({success:true,queued:true,job_id:43}));await pending;
  assert.equal(h.ui.supplementPublication.show,false);
});

test('queued history without a job receipt requires fresh confirmation and recovers the same queue',async()=>{
  const h=createUI();await open(h);
  h.ui.supplementPublication.confirmed=true;
  h.ui.viewSupplementPublication({...plan,state:'queued',job_id:null});
  assert.equal(h.ui.supplementPublication.confirmed,false);
  assert.equal(h.ui.supplementPublicationCanConfirm(h.ui.supplementPublication.plan),true);
  await h.ui.confirmSupplementPublication();assert.equal(h.requests.length,1);
  h.ui.supplementPublication.confirmed=true;
  const pending=h.ui.confirmSupplementPublication();await flush();
  assert.match(h.requests.at(-1).url,/\/confirm$/);
  h.requests.at(-1).resolve(response({success:true,queued:true,job_id:44}));await pending;
  assert.equal(h.ui.supplementPublication.show,false);
  assert.equal(h.ui.supplementPublicationCanConfirm({...plan,state:'queued',job_id:44}),false);
});

test('deduplicated completed plans display their state without offering confirmation',async()=>{
  const h=createUI();await open(h);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);
  await prepare(h,{...plan,state:'library_confirmed',job_id:45});
  assert.equal(h.ui.supplementPublication.error,'');
  assert.equal(h.ui.supplementPublication.plan.state,'library_confirmed');
  assert.equal(h.ui.supplementPublicationCanConfirm(h.ui.supplementPublication.plan),false);
});

test('history selection restores exact kind, layout, order and batch before fresh confirmation',async()=>{
  const h=createUI();await open(h);
  const oldPlan={...plan,batch_id:6,kind:'replace',layout:'parts',state:'needs_review',manifest:{...plan.manifest,
    selection:[{member_id:12,path:'one.mp4',size:404},{member_id:11,path:'disc/one.mp4',size:101}]}};
  const pending=h.ui.viewSupplementPublication(oldPlan);await flush();
  assert.match(h.requests.at(-1).url,/\?batch_id=6$/);
  h.requests.at(-1).resolve(response({...state,supplements:{...state.supplements,batch:{id:6,state:'reviewed'}}}));
  await pending;
  assert.equal(h.ui.supplementPublication.batch_id,6);
  assert.equal(h.ui.supplementPublication.kind,'replace');
  assert.equal(h.ui.supplementPublication.layout,'parts');
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:12,path:'one.mp4'},{member_id:11,path:'disc/one.mp4'}]);
  assert.equal(h.ui.supplementPublication.plan.id,plan.id);
  assert.equal(h.ui.supplementPublication.confirmed,false);
});

test('later-link video can be CD1 before every verified original in a newly generated merge plan',async()=>{
  const h=createUI();await open(h,withPrimary());
  const candidate=h.ui.supplementPublicationCandidates.value[2];
  h.ui.toggleSupplementPublicationFile(candidate);
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  assert.equal(h.ui.supplementPublication.layout,'parts');
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{primary_id:primary[0].id},{primary_id:primary[1].id},{member_id:12,path:'one.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  h.ui.setSupplementPublicationPart(2,0);
  h.ui.moveSupplementPublicationFile(2,-1);
  const selected=[{member_id:12,path:'one.mp4'},{primary_id:primary[1].id},{primary_id:primary[0].id}];
  assert.deepEqual(plain(h.ui.supplementPublication.selected),selected);
  assert.equal(h.ui.supplementPublicationFileName(selected[1]),'Original B.mp4');
  assert.equal(h.ui.supplementPublicationFileSource(selected[1]),'已发布原主资源');
  assert.notEqual(h.ui.supplementPublicationFileKey(selected[1]),h.ui.supplementPublicationFileKey(selected[2]));
  const preparing=h.ui.prepareSupplementPublication();await flush();
  assert.deepEqual(JSON.parse(h.requests.at(-1).options.body),{batch_id:7,revision:state.supplements.revision,selected,kind:'merge_parts',layout:'parts'});
  h.requests.at(-1).resolve(response({success:true,publication:{...plan,kind:'replace',layout:'parts',manifest:{...plan.manifest,
    operation:'merge_parts',batch_revision:state.supplements.revision,selection:selected}}}));await preparing;
  assert.equal(h.ui.supplementPublicationKind(h.ui.supplementPublication.plan),'merge_parts');
  assert.equal(h.ui.supplementPublicationKindLabel(h.ui.supplementPublication.plan),'原片与补充合并分段');
  assert.equal(h.ui.supplementPublicationKindLabel('merge_parts'),'原片与补充合并分段');
  assert.equal(h.ui.supplementPublication.confirmed,false);
  assert.equal(h.requests.filter(request=>request.options.method==='POST').length,1);
  assert.equal(h.ui.supplementPublicationPreviewUrl(),'');
});

test('global parts require every original exactly once and at least one reviewed supplement',async()=>{
  const h=createUI();await open(h,withPrimary());
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationPrimaryCandidates.value[0]);
  assert.equal(h.ui.supplementPublication.selected.length,2,'originals cannot be deselected');
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);
  const selected=plain(h.ui.supplementPublication.selected);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  for (const invalid of [selected.slice(1),[...selected,selected[0]],selected.map(ref=>ref.primary_id?{...ref,member_id:11,path:'disc/one.mp4'}:ref),
    [...selected,{member_id:11,path:'unreviewed.mp4'}],Array.from({length:51},()=>selected[2])]) {
    h.ui.supplementPublication.selected=invalid;
    assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
    await h.ui.prepareSupplementPublication();
  }
  assert.equal(h.requests.length,1);
  h.ui.supplementPublication.selected=selected;
  h.ui.supplementPublication.primary_files.error='原片目录需重新核查';
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
});

test('mode changes cannot leave primary references in supplement or replacement requests',async()=>{
  const h=createUI();await open(h,withPrimary());
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[2]);
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  h.ui.setSupplementPublicationOption('layout','single');
  assert.equal(h.ui.supplementPublication.layout,'parts');
  h.ui.setSupplementPublicationOption('kind','replace');
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:12,path:'one.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
  h.ui.setSupplementPublicationOption('layout','single');
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  h.ui.setSupplementPublicationOption('kind','supplement');
  assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.primary_id),false);
});

test('invalid reorder indices are no-ops and a direct CD change clears the saved draft and checkbox',async()=>{
  const h=createUI();await open(h,withPrimary());
  h.ui.setSupplementPublicationOption('layout','parts');
  h.ui.supplementPublicationCandidates.value.slice(0,2).forEach(h.ui.toggleSupplementPublicationFile);
  await prepare(h,{...plan,layout:'parts'});
  h.ui.supplementPublication.confirmed=true;
  const before=plain(h.ui.supplementPublication.selected);
  for(const [index,target] of [[-1,0],[0,-1],[2,0],[0,2],[0.5,1],[0,0.5],['0',1],[0,'1'],[NaN,1],[0,Infinity],[null,1],[0,0]]) {
    h.ui.setSupplementPublicationPart(index,target);
  }
  for(const [index,offset] of [[-1,1],['0',1],[0,'1'],[0,2],[0,-2],[0,NaN],[0.1,1]]) h.ui.moveSupplementPublicationFile(index,offset);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),before);
  assert.equal(h.ui.supplementPublication.plan.id,plan.id);
  assert.equal(h.ui.supplementPublication.confirmed,true);
  h.ui.setSupplementPublicationPart(1,0);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),before.reverse());
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.confirmed,false);
});

test('candidate key resolves saved identity rather than trusting a forged candidate payload',async()=>{
  const h=createUI();await open(h);
  const canonical=h.ui.supplementPublicationCandidates.value[0];
  const forged={...canonical,member_id:99,path:'unreviewed.mp4',name:'Forged'};
  h.ui.toggleSupplementPublicationFile(forged);
  h.ui.openSupplementPublicationPreview(forged);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:11,path:'disc/one.mp4'}]);
  assert.equal(h.ui.supplementPublication.preview_member,11);
  assert.equal(h.ui.supplementPublication.preview_path,'disc/one.mp4');
  assert.equal(h.ui.supplementPublication.preview_name,'one.mp4');
  assert.equal(h.requests.length,1);
});

test('historical global plans restore merge mode and cannot silently edit an active or completed plan',async()=>{
  const h=createUI();await open(h,withPrimary());
  const selection=[{member_id:12,path:'one.mp4'},{primary_id:primary[0].id,path:'/cloud/original-a.mp4'},
    {primary_id:primary[1].id,path:'/cloud/original-b.mp4'}];
  for(const status of ['queued','publishing','needs_review','files_published','library_confirmed']) {
    await h.ui.viewSupplementPublication({...plan,kind:'replace',layout:'parts',state:status,
      manifest:{...plan.manifest,operation:'merge_parts',selection,batch_revision:state.supplements.revision}});
    const before=plain(h.ui.supplementPublication.selected);
    assert.equal(h.ui.supplementPublication.kind,'merge_parts');
    assert.deepEqual(before,[{member_id:12,path:'one.mp4'},{primary_id:primary[0].id},{primary_id:primary[1].id}]);
    assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
    h.ui.setSupplementPublicationPart(0,2);
    h.ui.moveSupplementPublicationFile(0,1);
    h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[1]);
    h.ui.setSupplementPublicationOption('kind','supplement');
    await h.ui.prepareSupplementPublication();
    assert.deepEqual(plain(h.ui.supplementPublication.selected),before);
    assert.equal(h.ui.supplementPublication.plan.state,status);
    assert.equal(h.ui.supplementPublicationCanStartNewPlan.value,!['queued','publishing','needs_review'].includes(status));
  }
  assert.equal(h.requests.length,1);
});

test('explicitly starting a new global plan refreshes originals and preserves still-valid supplement order',async()=>{
  const h=createUI();await open(h,withPrimary());
  const selection=[{member_id:12,path:'one.mp4'},{primary_id:primary[1].id},{member_id:11,path:'disc/one.mp4'},{primary_id:primary[0].id}];
  await h.ui.viewSupplementPublication({...plan,kind:'replace',layout:'parts',state:'library_confirmed',
    manifest:{...plan.manifest,operation:'merge_parts',selection}});
  h.ui.supplementPublication.confirmed=true;
  const renewing=h.ui.startNewSupplementPublicationPlan();await flush();
  const request=h.requests.at(-1);
  assert.match(request.url,/\?batch_id=7$/);
  assert.equal(request.options.method,undefined);
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.confirmed,false);
  assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
  const replacement={id:'f'.repeat(64),name:'Current original.mp4',size:111,source_label:'原主资源'};
  request.resolve(response(withPrimary({primary_files:{candidates:[replacement],error:''}})));await renewing;
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{primary_id:replacement.id},{member_id:12,path:'one.mp4'},{member_id:11,path:'disc/one.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.review_seed,null);
  assert.equal(h.requests.length,2,'refreshing never prepares or publishes files');
});

test('stale review or original identifiers prevent editing and confirming the old global plan',async()=>{
  const h=createUI();await open(h,withPrimary());
  const base={...plan,kind:'replace',layout:'parts',manifest:{...plan.manifest,operation:'merge_parts',
    batch_revision:state.supplements.revision,selection:[{primary_id:primary[0].id},{primary_id:primary[1].id},{member_id:12,path:'one.mp4'}]}};
  for(const stale of [{...base,manifest:{...base.manifest,batch_revision:'z'.repeat(64)}},
    {...base,manifest:{...base.manifest,selection:[{primary_id:'f'.repeat(64)},{primary_id:primary[1].id},{member_id:12,path:'one.mp4'}]}}]) {
    await h.ui.viewSupplementPublication(stale);
    assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
    assert.equal(h.ui.supplementPublicationCanConfirm(h.ui.supplementPublication.plan),false);
    h.ui.supplementPublication.confirmed=true;
    await h.ui.confirmSupplementPublication();
    await h.ui.prepareSupplementPublication();
  }
  assert.equal(h.requests.length,1);
});

test('interrupted global publication resumes its immutable plan even when originals are already archived',async()=>{
  const h=createUI();await open(h,withPrimary({primary_files:{candidates:[],error:'原片已移动，需核查原计划'}}));
  const selection=[{member_id:12,path:'one.mp4'},{primary_id:primary[0].id}];
  await h.ui.viewSupplementPublication({...plan,kind:'replace',layout:'parts',state:'needs_review',
    manifest:{...plan.manifest,operation:'merge_parts',selection,batch_revision:'z'.repeat(64)}});
  assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
  assert.equal(h.ui.supplementPublicationCanStartNewPlan.value,false);
  assert.equal(h.ui.supplementPublicationCanConfirm(h.ui.supplementPublication.plan),true);
  h.ui.supplementPublication.confirmed=true;
  const resuming=h.ui.confirmSupplementPublication();await flush();
  const request=h.requests.at(-1);
  assert.match(request.url,/\/resume$/);
  assert.deepEqual(JSON.parse(request.options.body),{revision:plan.revision,confirmed:true});
  request.resolve(response({success:true,queued:true,job_id:46}));await resuming;
  assert.equal(h.ui.supplementPublication.show,false);
});

test('local segment review rejects invalid moves or detached candidates and stays fixed while saving',()=>{
  const h=createUI();
  Object.assign(h.ui.collectionReview,{show:true,loading:false,saving:false,candidates:[{path:'one.mp4'},{path:'two.mp4'}],
    selected_paths:['one.mp4','two.mp4'],mode:'multipart',supplement_readonly:false});
  const before=plain(h.ui.collectionReview.selected_paths);
  for(const offset of ['1',0.5,NaN,Infinity,2,-2]) h.ui.moveCollectionPart('one.mp4',offset);
  h.ui.moveCollectionPart('missing.mp4',1);
  h.ui.toggleCollectionPart('missing.mp4');
  h.ui.setCollectionReviewMode('invalid');
  assert.deepEqual(plain(h.ui.collectionReview.selected_paths),before);
  assert.equal(h.ui.collectionReview.mode,'multipart');
  for(const busy of ['loading','saving']) {
    h.ui.collectionReview[busy]=true;
    h.ui.moveCollectionPart('two.mp4',-1);
    h.ui.toggleCollectionPart('one.mp4');
    h.ui.setCollectionReviewMode('single');
    assert.deepEqual(plain(h.ui.collectionReview.selected_paths),before);
    assert.equal(h.ui.collectionReview.mode,'multipart');
    h.ui.collectionReview[busy]=false;
  }
  h.ui.moveCollectionPart('two.mp4',-1);
  assert.deepEqual(plain(h.ui.collectionReview.selected_paths),before.reverse());
});

test('switching batches discards previous primary tokens and a pinned seed cannot cross batches',async()=>{
  const h=createUI();await open(h,withPrimary());
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  h.ui.supplementPublication.review_seed={batch_id:7,kind:'merge_parts',layout:'parts',selected:[{primary_id:primary[0].id}]};
  const loading=h.ui.loadSupplementPublications(8);await flush();
  assert.equal(h.ui.supplementPublicationPrimaryCandidates.value.length,0);
  h.ui.setSupplementPublicationOption('kind','replace');
  h.ui.toggleSupplementPublicationFile({key:'forged'});
  assert.equal(h.ui.supplementPublication.kind,'merge_parts');
  h.requests.at(-1).resolve(response({...state,supplements:{...state.supplements,batch:{id:8,state:'reviewed'}},
    primary_files:{candidates:[{...primary[0],id:'f'.repeat(64)}],error:''}}));await loading;
  assert.equal(h.ui.supplementPublication.review_seed,null);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{primary_id:'f'.repeat(64)}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
});

test('active history blocks new selection and refresh until its existing plan is resolved',async()=>{
  const h=createUI();await open(h,withPrimary({publications:[{...plan,state:'publishing',job_id:42}]}));
  assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
  assert.equal(h.ui.supplementPublicationCanStartNewPlan.value,false);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);
  await h.ui.startNewSupplementPublicationPlan();
  assert.equal(h.ui.supplementPublication.selected.length,0);
  assert.equal(h.requests.length,1);
});

test('incorporated sources are excluded from addition and merge but may replace the current whole version',async()=>{
  const h=createUI();
  const marked=structuredClone(withPrimary({incorporated_files:[{member_id:12,path:'one.mp4'}]}));
  marked.supplements.resources[0].candidates[0].incorporated=true;
  await open(h,marked);
  assert.deepEqual(plain(h.ui.supplementPublicationIncorporatedFiles.value.map(ref=>({member_id:ref.member_id,path:ref.path}))),
    [{member_id:11,path:'disc/one.mp4'},{member_id:12,path:'one.mp4'}]);
  assert.deepEqual(plain(h.ui.supplementPublicationCandidates.value.map(ref=>ref.path)),['disc/two.mp4']);
  for(const kind of ['merge_parts','supplement']) {
    h.ui.setSupplementPublicationOption('kind',kind);
    for(const candidate of h.ui.supplementPublicationIncorporatedFiles.value) h.ui.toggleSupplementPublicationFile(candidate);
    assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.member_id),false);
  }
  h.ui.supplementPublication.selected=[{member_id:12,path:'one.mp4'}];
  assert.equal(h.ui.supplementPublicationSelectionReady.value,false);
  await h.ui.prepareSupplementPublication();
  assert.equal(h.requests.length,1);
  h.ui.setSupplementPublicationOption('kind','replace');
  assert.equal(h.ui.supplementPublication.notice,'');
  h.ui.setSupplementPublicationOption('layout','single');
  assert.equal(h.ui.supplementPublicationCandidates.value.length,3);
  const candidate=h.ui.supplementPublicationCandidates.value.find(item=>item.member_id===12);
  h.ui.toggleSupplementPublicationFile(candidate);
  h.ui.toggleSupplementPublicationFile(candidate);
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{member_id:12,path:'one.mp4'}]);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  const preparing=h.ui.prepareSupplementPublication();await flush();
  assert.deepEqual(JSON.parse(h.requests.at(-1).options.body).selected,[{member_id:12,path:'one.mp4'}]);
  assert.equal(JSON.parse(h.requests.at(-1).options.body).kind,'replace');
  h.requests.at(-1).resolve(response({success:true,publication:{...plan,kind:'replace'}}));await preparing;
  h.ui.supplementPublication.confirmed=true;
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.member_id),false);
  assert.equal(h.ui.supplementPublication.plan,null);
  assert.equal(h.ui.supplementPublication.confirmed,false);
  assert.match(h.ui.supplementPublication.notice,/已移除 1 个已整合.*替换原版可重新选择/);
  h.ui.setSupplementPublicationOption('kind','replace');
  h.ui.setSupplementPublicationOption('layout','single');
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value.find(item=>item.member_id===12));
  h.ui.setSupplementPublicationOption('kind','supplement');
  assert.equal(h.ui.supplementPublication.selected.length,0);
});

test('an old draft addition cannot confirm a source that has since become part of the active originals',async()=>{
  const h=createUI();await open(h,withPrimary({incorporated_files:[{member_id:12,path:'one.mp4'}]}));
  await h.ui.viewSupplementPublication({...plan,manifest:{...plan.manifest,selection:[{member_id:12,path:'one.mp4'}]}});
  assert.equal(h.ui.supplementPublicationCanConfirm(h.ui.supplementPublication.plan),false);
  assert.equal(h.ui.supplementPublicationCanEditSelection.value,false);
  h.ui.supplementPublication.confirmed=true;
  await h.ui.confirmSupplementPublication();
  assert.equal(h.requests.length,1);
});

test('replacement seeds retain incorporated source and order before candidate filtering',async()=>{
  const h=createUI();
  const selected=[{member_id:12,path:'one.mp4'},{member_id:11,path:'disc/two.mp4'}];
  const seed={batch_id:7,kind:'replace',layout:'parts',selected};
  const opening=h.ui.openSupplementPublication(video,seed);await flush();
  h.requests.at(-1).resolve(response(withPrimary({incorporated_files:[{member_id:12,path:'one.mp4'}]})));await opening;
  assert.equal(h.ui.supplementPublication.kind,'replace');
  assert.deepEqual(plain(h.ui.supplementPublication.selected),selected);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  assert.doesNotMatch(h.ui.supplementPublication.notice,/已移除/);
  await h.ui.viewSupplementPublication({...plan,kind:'replace',layout:'parts',state:'library_confirmed',manifest:{...plan.manifest,selection:selected}});
  const restarting=h.ui.startNewSupplementPublicationPlan();await flush();
  h.requests.at(-1).resolve(response(withPrimary({incorporated_files:[{member_id:12,path:'one.mp4'}]})));await restarting;
  assert.deepEqual(plain(h.ui.supplementPublication.selected),selected);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
});

test('incorporation filters pinned seeds by exact source and does not deduplicate same-named files',async()=>{
  const h=createUI();
  const reviewed=structuredClone(withPrimary({incorporated_files:[{member_id:11,path:'disc/one.mp4'}]}));
  reviewed.supplements.resources[1].candidates[0].name='one.mp4';
  reviewed.supplements.resources[1].candidates[0].size=101;
  const seed={batch_id:7,kind:'merge_parts',layout:'parts',selected:[{member_id:11,path:'disc/one.mp4'},{member_id:12,path:'one.mp4'}]};
  const opening=h.ui.openSupplementPublication(video,seed);await flush();
  h.requests.at(-1).resolve(response(reviewed));await opening;
  assert.deepEqual(plain(h.ui.supplementPublication.selected),[{primary_id:primary[0].id},{primary_id:primary[1].id},{member_id:12,path:'one.mp4'}]);
  assert.match(h.ui.supplementPublication.notice,/已移除 1 个已整合到当前原片/);
  assert.equal(h.ui.supplementPublicationSelectionReady.value,true);
  assert.equal(h.ui.supplementPublicationIncorporatedFiles.value.length,1);
  assert.equal(h.requests.length,1);
});

test('refresh removes newly incorporated selected sources and releases them after a different active replacement',async()=>{
  const h=createUI();await open(h,withPrimary());
  h.ui.setSupplementPublicationOption('kind','merge_parts');
  const candidates=h.ui.supplementPublicationCandidates.value;
  h.ui.toggleSupplementPublicationFile(candidates[0]);h.ui.toggleSupplementPublicationFile(candidates[2]);
  const refreshed=h.ui.startNewSupplementPublicationPlan();await flush();
  h.requests.at(-1).resolve(response(withPrimary({incorporated_files:[{member_id:11,path:'disc/one.mp4'}]})));await refreshed;
  assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.member_id===11),false);
  assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.member_id===12),true);
  assert.equal(h.ui.supplementPublicationIncorporatedFiles.value.length,1);
  const released=h.ui.loadSupplementPublications();await flush();
  assert.equal(h.ui.supplementPublication.incorporated_files.length,0,'previous generation provenance is cleared during load');
  h.requests.at(-1).resolve(response(withPrimary()));await released;
  assert.equal(h.ui.supplementPublicationIncorporatedFiles.value.length,0);
  assert.equal(h.ui.supplementPublicationCandidates.value.length,3);
  h.ui.toggleSupplementPublicationFile(h.ui.supplementPublicationCandidates.value[0]);
  assert.equal(h.ui.supplementPublication.selected.some(ref=>ref.member_id===11&&ref.path==='disc/one.mp4'),true);
});

test('resource dialogs loop keyboard focus through visible controls and closed-details summaries only',()=>{
  const h=createUI(), focused=[];
  const visible = name => ({name,tabIndex:0,parentElement:null,hidden:false,getClientRects:()=>[{}],focus(){focused.push(name);}});
  const dialog={querySelectorAll(){return [first,summary,hiddenControl,last,ariaHidden];}};
  const first=visible('first'),summary=visible('summary'),hiddenControl=visible('closed-details-control'),last=visible('last'),ariaHidden=visible('aria-hidden-control');
  const details={tagName:'DETAILS',open:false,parentElement:dialog,querySelector(){return {contains:node=>node===summary};}};
  first.parentElement=dialog;summary.parentElement=details;hiddenControl.parentElement=details;last.parentElement=dialog;
  ariaHidden.parentElement={hidden:false,parentElement:dialog,getAttribute:()=> 'true'};
  for(const keyHandler of ['supplementPublicationDialogKey','collectionReviewDialogKey','sourceResourceKey','replacementDialogKey']) {
    h.document.activeElement=first;
    let prevented=false;
    h.ui[keyHandler]({key:'Tab',shiftKey:true,currentTarget:dialog,preventDefault(){prevented=true;}});
    assert.equal(prevented,true,keyHandler);
    assert.equal(focused.at(-1),'last',keyHandler);
    h.document.activeElement=last;
    h.ui[keyHandler]({key:'Tab',shiftKey:false,currentTarget:dialog,preventDefault(){}});
    assert.equal(focused.at(-1),'first',keyHandler);
    h.document.activeElement=dialog;
    h.ui[keyHandler]({key:'Tab',shiftKey:true,currentTarget:dialog,preventDefault(){}});
    assert.equal(focused.at(-1),'last',keyHandler);
  }
});

test('collection review Escape works from form fields and cannot close an in-flight save',()=>{
  const h=createUI();let stops=0;
  h.ui.collectionReview.show=true;h.ui.collectionReview.saving=true;
  h.ui.collectionReviewDialogKey({key:'Escape',target:{tagName:'INPUT'},stopPropagation(){stops++;}});
  assert.equal(h.ui.collectionReview.show,true);
  h.ui.collectionReview.saving=false;
  h.ui.collectionReviewDialogKey({key:'Escape',target:{tagName:'INPUT'},stopPropagation(){stops++;}});
  assert.equal(h.ui.collectionReview.show,false);
  assert.equal(stops,2);
});

test('publication sheet exposes exact targets, original preservation, historical states and scoped playback',()=>{
  const html=fs.readFileSync('app/templates/index.html','utf8');
  assert.match(html,/role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="supplement-publication-title"/);
  assert.match(html,/同一作品连续分段（可跨链接选择）/);
  assert.match(html,/supplementPublication\.plan\.manifest\?\.targets/);
  assert.match(html,/supplementPublication\.plan\.manifest\?\.archive_root/);
  assert.match(html,/supplementPublication\.plan\.manifest\?\.prepare_root/);
  assert.match(html,/我已核查发布记录、准备目录及保留目录/);
  assert.match(html,/已完成审核的历史批次/);
  const sheet=html.split('id="supplement-publication-dialog"')[1].split('<!-- Manual link submission')[0];
  assert.doesNotMatch(sheet,/autoplay/);
});
