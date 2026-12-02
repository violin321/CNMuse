const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');
const v = {code:'test1',title:'测试影片',mdc_status:'collection_review',download_status:'success'};
const context = {success:true,revision:'a'.repeat(64),candidate_count:2};

test('replacement fetches a local snapshot, requires confirmation, and never submits on open', async () => {
  const h=createUI(); const opening=h.ui.openResourceReplacement(v); await flush();
  assert.equal(h.requests.length,1); assert.match(h.requests[0].url,/resource-replacement$/);
  assert.equal(h.requests[0].options,undefined);
  h.requests[0].resolve(response(context)); await opening;
  assert.equal(h.ui.resourceReplacement.confirmed,false);
  await h.ui.saveResourceReplacement(); assert.equal(h.requests.length,1);
  h.ui.closeResourceReplacement(); assert.equal(h.ui.resourceReplacement.show,false);
});

test('confirmed save is a single durable POST with the snapshot revision', async () => {
  const h=createUI(); const opening=h.ui.openResourceReplacement(v); await flush();
  h.requests[0].resolve(response(context)); await opening;
  Object.assign(h.ui.resourceReplacement,{magnet:'magnet:?xt=urn:btih:'+'B'.repeat(40),confirmed:true});
  const saving=h.ui.saveResourceReplacement(); const repeated=h.ui.saveResourceReplacement();
  assert.equal(h.requests.length,2); assert.equal(h.requests[1].options.method,'POST');
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{magnet:'magnet:?xt=urn:btih:'+'B'.repeat(40),confirmed:true,revision:context.revision});
  h.requests[1].resolve(response({success:true,queued:true,job_id:7}));
  await flush(); await h.settle({videos:[],tasks:[],total:0}); await saving; await repeated;
  assert.equal(h.ui.resourceReplacement.show,false);
});

test('conflict keeps input and confirmation visible; no silent overwrite or retry', async () => {
  const h=createUI();const opening=h.ui.openResourceReplacement(v); await flush();
  h.requests[0].resolve(response(context)); await opening;
  Object.assign(h.ui.resourceReplacement,{magnet:'magnet:?xt=urn:btih:'+'B'.repeat(40),confirmed:true});
  const saving=h.ui.saveResourceReplacement();h.requests[1].resolve(response({detail:'候选已变化，请重新打开'}, {},409));await saving;
  assert.match(h.ui.resourceReplacement.error,/候选已变化/);assert.equal(h.ui.resourceReplacement.show,true);
  assert.equal(h.requests.length,2);
});

test('late context responses cannot reopen a closed dialog or replace a newer snapshot', async () => {
  const h=createUI();const first=h.ui.openResourceReplacement(v);await flush();
  h.ui.closeResourceReplacement();const second=h.ui.openResourceReplacement({...v,code:'other'});await flush();
  h.requests[1].resolve(response({...context,revision:'b'.repeat(64)}));await second;
  h.requests[0].resolve(response(context));await first;
  assert.equal(h.ui.resourceReplacement.video.code,'other');assert.equal(h.ui.resourceReplacement.context.revision,'b'.repeat(64));
});

test('resource replacement is centralized in the workbench and retains its protected dialog', () => {
  const html=fs.readFileSync('app/templates/index.html','utf8');
  assert.equal((html.match(/@click="openResourceReplacement\(v\)"/g)||[]).length,0);
  assert.match(html,/role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="resource-replacement-title"/);
  assert.match(html,/@keydown="replacementDialogKey"/);assert.match(html,/旧网盘文件不会删除/);
  assert.match(fs.readFileSync('app/static/workbench.js','utf8'),/act\('replace-resource'\)/);
});
