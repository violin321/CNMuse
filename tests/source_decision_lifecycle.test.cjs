const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');

const initial = {success:true,resource_count:2,resources:[],batch:null,supplements:null,
  source_check:{state:'magnet_conflict'},
  source_review:{source_revision:'a'.repeat(64),source_generation:3,source_decision_pending:true,
    source_decision:null,can_keep_primary:true,primary_in_current:false}};
async function open(h, code='test1') {
  const opening = h.ui.openSourceResources({code,title:'测试作品'});
  await flush();
  h.requests.at(-1).resolve(response(initial));
  await opening;
}

test('keeping the primary saves the exact reviewed source once and closes its pending state', async()=>{
  const h=createUI();await open(h);
  const saving=h.ui.keepSourcePrimary();h.ui.keepSourcePrimary();
  const requests=h.requests.filter(r=>r.options?.method==='POST');
  assert.equal(requests.length,1);
  assert.equal(requests[0].url,'/api/videos/test1/source-resources/source-decision');
  assert.deepEqual(JSON.parse(requests[0].options.body),{source_revision:'a'.repeat(64),decision:'keep_primary'});
  requests[0].resolve(response({...initial,source_review:{...initial.source_review,source_decision_pending:false,
    can_keep_primary:false,source_decision:{decision:'keep_primary'}}}));await saving;
  assert.equal(h.ui.sourceResources.source_review.source_decision_pending,false);
  assert.equal(h.ui.sourceResources.saving,false);
  assert.match(h.ui.sourceResources.notice,/本次来源核对/);
});

test('stale source conflict keeps the resource dialog open and reports the actual conflict', async()=>{
  const h=createUI();await open(h);
  const saving=h.ui.keepSourcePrimary();
  h.requests[1].resolve(response({detail:'源页或原资源已变化'}, {},409));await saving;
  assert.equal(h.ui.sourceResources.show,true);
  assert.equal(h.ui.sourceResources.source_review.source_decision_pending,true);
  assert.match(h.ui.sourceResources.error,/已变化/);
});

test('late source decision response cannot replace another film dialog', async()=>{
  const h=createUI();await open(h);
  const saving=h.ui.keepSourcePrimary();const old=h.requests[1];
  const other=h.ui.openSourceResources({code:'test2',title:'另一个作品'});await flush();
  h.requests[2].resolve(response({...initial,source_review:{...initial.source_review,source_generation:8}}));await other;
  old.resolve(response({...initial,source_review:{...initial.source_review,source_decision_pending:false}}));await saving;
  assert.equal(h.ui.sourceResources.video.code,'test2');
  assert.equal(h.ui.sourceResources.source_review.source_generation,8);
  assert.equal(h.ui.sourceResources.source_review.source_decision_pending,true);
});

test('the resource overview exposes a pending source decision and an explicit preserve action',()=>{
  const html=fs.readFileSync('app/templates/index.html','utf8');
  assert.ok(html.includes('sourceResources.source_review?.source_decision_pending'));
  assert.ok(html.includes('@click="keepSourcePrimary"'));
  assert.ok(html.includes('保留原资源，完成本次核对'));
  assert.ok(html.includes('历史核对说明：{{ sourceResources.check.review_note }}'));
  assert.ok(html.includes('本次来源已核对 ·'));
});
