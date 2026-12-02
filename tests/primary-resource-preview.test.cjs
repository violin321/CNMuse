const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');

const video = {code:'sample one/#', title:'测试作品', in_emby:1};
const candidates = [
  {id:'1'.repeat(64), name:'原片.mp4', path:'CD1/原片.mp4', source_label:'已发布主视频', size:1024},
  {id:'2'.repeat(64), name:'原片后半段.mp4', path:'CD2/原片.mp4', source_label:'已发布主视频', size:2048}
];
const snapshot = {success:true, code:video.code, revision:'a'.repeat(64), candidates, warnings:[], message:''};
async function source(h, film=video) {
  const pending=h.ui.openSourceResources({...film}); await flush();
  h.requests.at(-1).resolve(response({success:true, resources:[], resource_count:1, supplements:null}));
  await pending;
}
async function load(h, owner='source', data=snapshot) {
  const pending=h.ui.loadPrimaryResourcePreview(owner); await flush();
  h.requests.at(-1).resolve(response(data)); await pending;
}

test('original video inspection is explicit and opening a source dialog adds no media request', async () => {
  const h=createUI(); await source(h);
  assert.equal(h.requests.length,1);
  assert.equal(h.ui.primaryResourcePreviewUrl('source'),'');
  const pending=h.ui.loadPrimaryResourcePreview('source'); await flush();
  assert.equal(h.requests.length,2);
  assert.match(h.requests[1].url,/\/api\/videos\/sample%20one%2F%23\/primary-resource$/);
  assert.equal(h.requests[1].options.method,undefined);
  assert.ok(h.requests[1].options.signal);
  h.requests[1].resolve(response(snapshot)); await pending;
  assert.equal(h.ui.primaryResourcePreview.candidates.length,2);
  assert.equal(h.ui.primaryResourcePreview.candidate_id,'');
  assert.equal(h.ui.primaryResourcePreviewUrl('source'),'');
});

test('a candidate click creates a revision scoped preview without touching content judgment', async () => {
  const h=createUI(); await source(h); await load(h);
  h.ui.sourceResources.supplementForms={12:{decision:'parts',selected_paths:['new.mp4'],note:'备注'}};
  const before=JSON.stringify(h.ui.sourceResources.supplementForms);
  h.ui.openPrimaryResourcePreview('source',candidates[0]);
  const url=new URL(h.ui.primaryResourcePreviewUrl('source'),'http://localhost');
  assert.equal(url.searchParams.get('candidate_id'),candidates[0].id);
  assert.equal(url.searchParams.get('revision'),snapshot.revision);
  assert.equal(url.searchParams.has('path'),false);
  assert.equal(h.ui.primaryResourcePreviewUrl('replacement'),'');
  assert.equal(h.requests.length,2);
  assert.equal(JSON.stringify(h.ui.sourceResources.supplementForms),before);
  h.ui.openPrimaryResourcePreview('source',{id:'not-a-candidate'});
  assert.equal(h.ui.primaryResourcePreview.candidate_id,candidates[0].id);
});

test('switching, collapsing and closing original playback release the video element', async () => {
  const h=createUI(); await source(h); await load(h);
  const calls=[];
  h.document.getElementById=id=>id==='primary-resource-preview-source'?{
    pause(){calls.push('pause');}, removeAttribute(name){calls.push(name);}, load(){calls.push('load');}
  }:null;
  h.ui.openPrimaryResourcePreview('source',candidates[0]); calls.length=0;
  h.ui.openPrimaryResourcePreview('source',candidates[1]);
  assert.deepEqual(calls,['pause','src','load']);
  assert.equal(h.ui.primaryResourcePreview.candidate_id,candidates[1].id);
  h.ui.openPrimaryResourcePreview('source',candidates[1]);
  assert.equal(h.ui.primaryResourcePreviewUrl('source'),'');
  h.ui.openPrimaryResourcePreview('source',candidates[0]);
  h.ui.closeSourceResources();
  assert.equal(h.ui.primaryResourcePreview.owner,'');
  assert.equal(h.ui.primaryResourcePreview.candidates.length,0);
  assert.equal(h.ui.primaryResourcePreviewUrl('source'),'');
});

test('detached original video errors cannot replace the current candidate error', async () => {
  const h=createUI(); await source(h); await load(h);
  h.ui.openPrimaryResourcePreview('source',candidates[0]);
  h.ui.handlePrimaryResourcePreviewError('source',{currentTarget:{dataset:{previewOwner:'source',previewCandidate:candidates[0].id}}});
  assert.match(h.ui.primaryResourcePreview.preview_error,/CD2/);
  h.ui.openPrimaryResourcePreview('source',candidates[1]);
  h.ui.handlePrimaryResourcePreviewError('source',{currentTarget:{dataset:{previewOwner:'source',previewCandidate:candidates[0].id}}});
  assert.equal(h.ui.primaryResourcePreview.preview_error,'');
  h.ui.handlePrimaryResourcePreviewError('replacement');
  assert.equal(h.ui.primaryResourcePreview.preview_error,'');
});

test('late original inspection is aborted and cannot populate another film', async () => {
  const h=createUI(); await source(h);
  const old=h.ui.loadPrimaryResourcePreview('source'); await flush();
  const first=h.requests[1];
  await source(h,{code:'another',title:'另一部'});
  assert.equal(first.options.signal.aborted,true);
  await load(h,'source',{...snapshot,code:'another',revision:'b'.repeat(64),candidates:[candidates[1]]});
  first.resolve(response(snapshot)); await old;
  assert.equal(h.ui.primaryResourcePreview.code,'another');
  assert.equal(h.ui.primaryResourcePreview.revision,'b'.repeat(64));
  assert.equal(h.ui.primaryResourcePreview.candidates.length,1);
});

test('refresh clears the main player and stale inspection cannot reopen it', async () => {
  const h=createUI(); await source(h);
  const old=h.ui.loadPrimaryResourcePreview('source'); await flush();
  const first=h.requests[1];
  const reload=h.ui.loadSourceResources(); await flush();
  h.requests[2].resolve(response({success:true,resources:[],resource_count:1})); await reload;
  first.resolve(response(snapshot)); await old;
  assert.equal(h.ui.primaryResourcePreview.owner,'');
  assert.equal(h.ui.primaryResourcePreview.loaded,false);
});

test('replacement dialog uses the same read only main preview without submitting new resource', async () => {
  const h=createUI(); const pending=h.ui.openResourceReplacement(video); await flush();
  h.requests[0].resolve(response({success:true,revision:'c'.repeat(64),candidate_count:2})); await pending;
  assert.equal(h.requests.length,1);
  await load(h,'replacement');
  h.ui.openPrimaryResourcePreview('replacement',candidates[0]);
  assert.match(h.ui.primaryResourcePreviewUrl('replacement'),/primary-resource\/preview\?/);
  assert.equal(h.ui.resourceReplacement.confirmed,false);
  assert.equal(h.ui.resourceReplacement.magnet,'');
  assert.equal(h.requests.every(request=>!request.options?.method),true);
  h.ui.closeResourceReplacement();
  assert.equal(h.ui.primaryResourcePreview.candidate_id,'');
});

test('supplement sheet can compare original video and returning clears its player', async () => {
  const h=createUI(); await source(h);
  const supplement={revision:'d'.repeat(64),batch:{state:'review'},resources:[{id:12,decision:'pending',candidates:[{path:'new.mp4'}]}]};
  h.ui.sourceResources.supplements=supplement;
  h.ui.sourceResources.supplementForms[12]={decision:'pending',selected_paths:[],note:''};
  await load(h); h.ui.openPrimaryResourcePreview('source',candidates[0]);
  await h.ui.reviewSourceSupplement(supplement.resources[0]);
  assert.equal(h.ui.primaryResourcePreview.owner,'');
  await load(h,'review'); h.ui.openPrimaryResourcePreview('review',candidates[0]);
  assert.match(h.ui.primaryResourcePreviewUrl('review'),/primary-resource\/preview\?/);
  assert.equal(h.ui.collectionReview.mode,'single');
  h.ui.closeCollectionReview();
  assert.equal(h.ui.sourceResources.show,true);
  assert.equal(h.ui.primaryResourcePreview.owner,'');
  assert.equal(h.ui.sourceResources.supplementForms[12].decision,'pending');
});

test('main inspection failure and empty results stay actionable without a confirmation side effect', async () => {
  const h=createUI(); await source(h);
  const pending=h.ui.loadPrimaryResourcePreview('source'); await flush();
  h.requests.at(-1).resolve(response({detail:'未找到原主目录'}, {},409)); await pending;
  assert.match(h.ui.primaryResourcePreview.error,/未找到原主目录/);
  await load(h,'source',{success:true,revision:'e'.repeat(64),candidates:[],message:'原视频已移动，请在 CD2 核查'});
  assert.equal(h.ui.primaryResourcePreview.error,'');
  assert.match(h.ui.primaryResourcePreview.message,/已移动/);
  assert.equal(h.ui.primaryResourcePreviewUrl('source'),'');
  assert.equal(h.ui.sourceResources.saving,false);
});

test('all resource dialogs reuse the original preview pane and explain episodes vs continuous parts', () => {
  const html=fs.readFileSync('app/templates/index.html','utf8');
  assert.equal((html.match(/<primary-resource-preview\b/g)||[]).length,5);
  for(const owner of ['source','replacement','review','publication','workbench']) assert.ok(html.includes('owner="'+owner+'"'));
  const pane=html.match(/<script type="text\/x-template" id="primary-resource-preview-template">([\s\S]*?)<\/script>/)[1];
  assert.match(pane,/原主资源视频预览/);
  assert.match(pane,/单独打开播放/);
  assert.match(pane,/在 CD2 核查原主资源/);
  assert.doesNotMatch(pane,/autoplay/);
  assert.match(html,/<option value="alternative">同作其他版本 \/ 花絮<\/option>/);
  assert.match(html,/<option value="parts">同一作品连续分段<\/option>/);
  assert.match(html,/按作品归属分类，不按“一期、二期”字样分类/);
  assert.match(html,/不同编号或独立作品：返回“其他内容判断”，选择“其他作品”并备注归属/);
  assert.match(html,/合成一个文件选同作版本，分成两个文件按顺序选连续分段/);
  assert.match(html,/一个资源打包多部独立作品/);
});
