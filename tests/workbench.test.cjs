const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {eligible, queryKey, filterMenuPlacement, resolvePrimaryAction, rowQuickAction} = require('../app/static/workbench.js');
const js = fs.readFileSync('app/static/workbench.js','utf8');
const vueContext = {console:{...console,warn(){}}};
vm.runInNewContext(fs.readFileSync('app/static/vue.global.prod.js','utf8'),vueContext);
const V=vueContext.Vue;
const response = value => ({ok:true, json: async()=>value});
const film = (code, extra={})=>({code,stage:'awaiting_transfer',media_type:'movie',has_magnet:1,resource_count:1,...extra});
const listing = (...items)=>({items,total:items.length,page:1,limit:20,counts:{},summary:{},stages:[],actors:[]});
function harness() {
  const requests=[], timers=new Map(), mounts=[], disposal=[];
  const props=V.reactive({active:true,request:null,revision:0});
  const context={window:{Vue:{...V,onMounted:fn=>mounts.push(fn),onBeforeUnmount:fn=>disposal.push(fn)}},
    console,AbortController,URLSearchParams,confirm:()=>true,
    document:{body:{style:{}},hidden:false,activeElement:null,documentElement:{clientWidth:393},addEventListener(){},removeEventListener(){}},
    setTimeout(fn){const id=timers.size+1;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);},
    setInterval(){return 1;},clearInterval(){},
    fetch(url,options){return new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}));}
  };
  vm.runInNewContext(js,context);
  const scope=V.effectScope();
  const ui=scope.run(()=>context.window.CNMuseWorkbench.setup(props,{emit(){}}));
  return {ui,props,requests,timers,cleanup(){disposal.forEach(fn=>fn());scope.stop();}};
}
async function flush(){await Promise.resolve();await Promise.resolve();await V.nextTick();}

test('bulk actions never include shared resources, conflicts, collections or active jobs',()=>{
  assert.equal(eligible(film('one'),'submit'),true);
  for(const item of [film('c',{stage:'metadata_conflict'}),film('c',{stage:'leftovers',leftover_candidate_count:5,in_emby:1}),film('c',{resource_count:2}),film('c',{media_type:'collection'}),film('c',{active_job:{id:1}}),film('c',{has_magnet:0})])assert.equal(Boolean(eligible(item,'submit')),false);
  assert.equal(eligible(film('land',{stage:'awaiting_file'}),'inspect'),true);
  assert.equal(eligible(film('fail',{stage:'mdc_failed'}),'inspect'),false);
});
test('remaining candidates hand off to existing shared review without submitting a task',async()=>{
 const h=harness(), source=film('source',{stage:'leftovers',leftover_candidate_count:5,in_emby:1});
 h.requests[0].resolve(response(listing(source)));await flush();
 const actions=[];h.props.action=(action,video)=>{actions.push({action,code:video.code});h.props.overlayOpen=true;};
 await h.ui.openDetail(source);h.requests[1].resolve(response({video:source}));await flush();
 await h.ui.act('shared');
 assert.deepEqual(actions,[{action:'shared',code:'source'}]);
 assert.equal(h.ui.selectedCode.value,'source');assert.equal(h.props.overlayOpen,true);assert.equal(h.requests.length,2);
 // Candidate review remains available when a conflict/failure takes priority.
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template,{decodeEntities:value=>value});
 for(const stage of ['leftovers','metadata_conflict','mdc_failed']){
  const detail=film('source',{stage,leftover_candidate_count:5,in_emby:1});
  h.ui.detail.value={video:detail,jobs:[],actors:[],attempts:[],candidates:[]};
  h.ui.selectedCode.value='source';
  const state=Object.fromEntries(Object.entries(h.ui).map(([key,value])=>[key,V.unref(value)]));
  const tree=render({...state,overlayOpen:false,action(){}},[]);
  const texts=[];const walk=node=>{if(!node)return;if(Array.isArray(node)){node.forEach(walk);return;}if(typeof node==='string'){texts.push(node);return;}walk(node.children);};walk(tree);
  assert.ok(texts.some(text=>text.includes('审核剩余候选（5）')),stage);
 }
 h.cleanup();
});
test('query identity includes every scope filter and ignores padding',()=>{
 const base={scope:'subscription',stage:'pending',q:' film ',actor:'A',page:1,sort_by:'priority'};
 assert.equal(queryKey(base),queryKey({...base,q:'film'}));
 for(const key of Object.keys(base))assert.notEqual(queryKey(base),queryKey({...base,[key]:'different'}));
});
test('independent shared and unknown-transfer actions remain reachable beneath another primary stage',async()=>{
 const h=harness();h.requests[0].resolve(response(listing()));await flush();
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template,{decodeEntities:value=>value});
 h.ui.selectedCode.value='source';
 for(const stage of ['source_change','review','background_processing']){
  h.ui.detail.value={video:film('source',{stage,shared_review_pending_count:1,unconfirmed_transfer_count:1,active_transfer_job_count:0}),jobs:[],actors:[],attempts:[],candidates:[]};
  const state=Object.fromEntries(Object.entries(h.ui).map(([key,value])=>[key,V.unref(value)]));
  const tree=render({...state,overlayOpen:false,action(){}},[]);
  const texts=[];const walk=node=>{if(!node)return;if(Array.isArray(node)){node.forEach(walk);return;}if(typeof node==='string'){texts.push(node);return;}walk(node.children);};walk(tree);
  assert.ok(texts.includes('审核共享资源'),stage);
  assert.ok(texts.includes('查看转存记录'),stage);
 }
 h.cleanup();
});
test('shared review takes the label and default action before remaining candidates on the same film',async()=>{
 const h=harness();
 const dual=film('source',{stage:'shared',label:'共享资源待确认',group:'attention',shared_review_pending_count:1,leftover_candidate_count:5,in_emby:1});
 h.requests[0].resolve(response(listing(dual)));await flush();
 h.ui.selectedCode.value='source';
 const actions=[];h.props.action=(action,video)=>{actions.push({action,code:video.code});h.props.overlayOpen=true;};
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template,{decodeEntities:value=>value});
 const text=node=>typeof node==='string'?node:Array.isArray(node)?node.map(text).join(''):typeof node?.children==='string'?node.children:Array.isArray(node?.children)?node.children.map(text).join(''):'';
 for(const stage of ['shared','metadata_conflict','review']){
  h.ui.detail.value={video:{...dual,stage},jobs:[],actors:[],attempts:[],candidates:[]};
  const state=Object.fromEntries(Object.entries(h.ui).map(([key,value])=>[key,V.unref(value)]));
  const tree=render({...state,overlayOpen:false,action(){}},[]);
  const buttons=[],rowNotes=[];
  const walk=(node,inRow=false)=>{if(!node)return;if(Array.isArray(node)){node.forEach(child=>walk(child,inRow));return;}if(typeof node!=='object')return;
   const row=inRow || String(node.props?.class||'').split(' ').includes('intake-row-state');
   if(node.type==='button')buttons.push(node);
   if(row && node.type==='small')rowNotes.push(text(node));
   walk(node.children,row);
  };walk(tree);
  assert.deepEqual(rowNotes,['共享资源待确认'],stage);
  const shared=buttons.find(button=>text(button)==='审核共享资源');
  assert.ok(shared,stage+' must offer shared review before leftover review');
  assert.ok(!buttons.some(button=>text(button).startsWith('审核剩余候选')),stage);
  await shared.props.onClick();
 }
 assert.deepEqual(actions,Array.from({length:3},()=>({action:'shared',code:'source'})));
 assert.equal(h.requests.length,1,'Choosing the handoff must not queue or refresh a candidate');
 h.cleanup();
});
test('changing sort resets pagination and selection, reloads, and rejects the previous order',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'),film('b'))));await flush();
 h.ui.toggle('a');h.ui.goPage(3);const previous=h.requests[1];
 h.ui.filterMenu.value='sort_by';h.ui.pickFilter('publish_time_asc');
 assert.equal(h.ui.filter.page,1);assert.equal(h.ui.selected.value.length,0);
 assert.equal(h.ui.filterMenu.value,'');assert.equal(previous.options.signal.aborted,true);
 previous.resolve(response({...listing(film('old-order')),page:3}));await flush();
 assert.equal(h.ui.data.items[0].code,'a');assert.equal(h.ui.filter.page,1);
 const timer=[...h.timers.values()][0];timer();const latest=h.requests[2];
 const params=new URL(latest.url,'https://example.test').searchParams;
 assert.equal(params.get('sort_by'),'publish_time_asc');assert.equal(params.get('page'),'1');
 latest.resolve(response(listing(film('oldest'))));await flush();
 assert.equal(h.ui.data.items[0].code,'oldest');assert.equal(h.ui.activeSort.value.label,'发布日期：旧到新');
 h.ui.refresh();assert.equal(new URL(h.requests[3].url,'https://example.test').searchParams.get('sort_by'),'publish_time_asc');
 h.cleanup();
});
test('sorting uses the shared menu and reset restores the default priority',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'))));await flush();
 assert.equal(h.ui.filter.sort_by,'priority');assert.equal(h.ui.activeSort.value.label,'卡点优先');
 h.ui.filterMenu.value='sort_by';
 assert.equal(h.ui.filterMenuTitle.value,'排序方式');
 assert.deepEqual(Array.from(h.ui.filterOptions.value,o=>o.value),['priority','publish_time_desc','publish_time_asc','created_at_desc','code_asc']);
 h.ui.pickFilter('created_at_desc');assert.equal(h.ui.hasFilters.value,true);
 assert.equal(h.ui.activeSort.value.hint,'按加入片库的时间从新到旧');
 h.ui.resetFilters();assert.equal(h.ui.filter.sort_by,'priority');assert.equal(h.ui.hasFilters.value,false);
 h.cleanup();
});
test('typing invalidates prior response before debounce and cannot restore old search',async()=>{
 const h=harness(); const old=h.requests[0];
 h.ui.filter.q='latest'; assert.equal(old.options.signal.aborted,true);
 old.resolve(response(listing(film('old'))));await flush();assert.equal(h.ui.data.items.length,0);
 const timer=[...h.timers.values()][0];timer();
 const latest=h.requests[1];latest.resolve(response(listing(film('latest'))));await flush();
 assert.equal(h.ui.data.items[0].code,'latest');assert.equal(h.ui.filter.q,'latest');h.cleanup();
});
test('quiet refresh preserves current selection, filter and prunes absent rows',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'),film('b'))));await flush();
 h.ui.toggle('a');h.ui.refresh();h.requests[1].resolve(response(listing(film('a'),film('c'))));await flush();
 assert.deepEqual([...h.ui.selected.value],['a']);
 h.ui.refresh();h.requests[2].resolve(response(listing(film('c'))));await flush();assert.equal(h.ui.selected.value.length,0);h.cleanup();
});
test('select all includes only actionable films and drops a selection that enters review',async()=>{
 const h=harness();
 const conflict=film('review',{stage:'metadata_conflict'}), waiting=film('waiting',{stage:'awaiting_file'});
 h.requests[0].resolve(response(listing(film('new'),conflict,waiting)));await flush();
 h.ui.toggleAll();assert.deepEqual([...h.ui.selected.value],['new','waiting']);assert.equal(h.ui.allSelected.value,true);
 h.ui.refresh();h.requests[1].resolve(response(listing(film('new',{stage:'shared'}),conflict,waiting)));await flush();
 assert.deepEqual([...h.ui.selected.value],['waiting']);assert.equal(h.ui.allSelected.value,true);
 h.ui.toggleAll();assert.deepEqual([...h.ui.selected.value],[]);h.cleanup();
});
test('late detail responses cannot replace the newly selected film',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'),film('b'))));await flush();
 await h.ui.openDetail(film('a'));const a=h.requests[1];
 await h.ui.openDetail(film('b'));const b=h.requests[2];
 b.resolve(response({video:film('b')}));await flush();
 a.resolve(response({video:film('a')}));await flush();
 assert.equal(h.ui.detail.value.video.code,'b');h.cleanup();
});
test('inactive tab aborts and rejects the in-flight response',async()=>{
 const h=harness();h.props.active=false;await flush();
 assert.equal(h.requests[0].options.signal.aborted,true);
 h.requests[0].resolve(response(listing(film('stale'))));await flush();assert.equal(h.ui.data.items.length,0);h.cleanup();
});
test('queue hands safe actions to guarded backend and shows actual job identifiers',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'),film('b',{stage:'metadata_conflict'}))));await flush();
 h.ui.toggle('a');h.ui.toggle('b'); const pending=h.ui.queue('submit');
 const req=h.requests[1];assert.equal(req.url,'/api/workbench/queue');
 assert.deepEqual(JSON.parse(req.options.body),{action:'submit',codes:['a']});
 req.resolve(response({success:true,queued:[{code:'a',job_id:45}],skipped:[],queued_count:1,message:'已排队1部'}));await pending;
 assert.equal(h.ui.outcome.value.queued[0].job_id,45);h.cleanup();
});
test('component compiles and contains accessible mobile controls',()=>{
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template, {decodeEntities: value=>value});
 assert.equal(typeof render,'function');
 assert.match(ctx.window.CNMuseWorkbench.template,/aria-label="关闭入库详情"/);
 assert.match(ctx.window.CNMuseWorkbench.template,/aria-label="工作台排序方式"/);
 assert.match(ctx.window.CNMuseWorkbench.template,/\{\{activeSort.hint\}\}/);
 assert.match(fs.readFileSync('app/static/workbench.css','utf8'),/\.intake-search > input \{ font-size: var\(--ui-font-body\);/);
});

test('workbench shares the existing page heading and console surfaces',()=>{
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const template=ctx.window.CNMuseWorkbench.template;
 const shell=fs.readFileSync('app/templates/index.html','utf8');
 assert.match(shell,/class="cn-page-heading"/);
 assert.match(shell,/class="cn-page-title"/);
 assert.doesNotMatch(shell, /v-show="currentTab !== 'tasks' \|\| taskHistoryVisible"/);
 assert.doesNotMatch(template,/<h1|LIBRARY OPERATIONS|WORKFLOW DETAIL|intake-eyebrow/);
 for(const name of ['intake-overview','intake-filters','intake-list','intake-detail']) {
   assert.ok(template.includes('class="apple-grouped-card cn-panel '+name+'"'),name);
 }
 assert.match(template,/class="video-library-search intake-search"/);
 assert.match(template,/class="apple-field mobile-text-input"/);
 assert.match(template,/class="cn-control intake-button/);
});

test('workbench typography uses shared scale rather than tiny one-off text',()=>{
 const css=fs.readFileSync('app/static/workbench.css','utf8');
 const shared=fs.readFileSync('app/static/custom.css','utf8');
 for(const token of ['--ui-font-body','--ui-font-control','--ui-font-meta','--ui-radius-control']) {
   assert.ok(css.includes('var('+token+')'),token);
   assert.ok(shared.includes(token+':'),token+' definition');
 }
 assert.doesNotMatch(css,/font-size:\s*(8|9|10)px/);
 assert.doesNotMatch(css,/!important/);
 assert.match(css,/prefers-reduced-motion/);
});


test('workbench uses shared search and popover pills, not mobile native select rows',()=>{
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const template=ctx.window.CNMuseWorkbench.template;
 assert.doesNotMatch(template,/<select|intake-mobile-stage/);
 assert.match(template,/apple-interactive-btn intake-filter-pill/);
 assert.match(template,/aria-haspopup="dialog"/);
 assert.match(template,/role="dialog" :aria-label="filterMenuTitle"/);
 assert.match(template,/<details class="intake-scope-note">/);
 assert.match(template,/video-library-search-clear/);
});

test('popover remains inside narrow and keyboard-shrunken visual viewports',()=>{
 for(const viewport of [{width:320,height:568},{width:393,height:852},{width:393,height:270,top:170},{width:1280,height:900}]) {
  for(const anchor of [{left:280,top:430,bottom:470},{left:30,top:90,bottom:130}]) {
   const s=filterMenuPlacement(anchor,viewport), n=k=>parseFloat(s[k]);
   assert.ok(n('left')>=12);assert.ok(n('left')+n('width')<=viewport.width-12);
   assert.ok(n('top')>=(viewport.top||0)+12);
   assert.ok(n('top')+n('maxHeight')<=(viewport.top||0)+viewport.height-12);
  }
 }
});

test('actor menu keeps current selection visible while search and polling update options',async()=>{
 const h=harness();h.requests[0].resolve(response({...listing(film('a')),actors:[{name:'梓怡学妹'},{name:'白虎喵'}]}));await flush();
 h.ui.filter.actor='已选但不在当前结果里的艺人';h.ui.filterMenu.value='actor';h.ui.filterMenuQuery.value='梓怡';
 assert.deepEqual(Array.from(h.ui.filterOptions.value,o=>o.label),['全部艺人','梓怡学妹']);
 assert.equal(h.ui.filter.actor,'已选但不在当前结果里的艺人');
 h.ui.filterMenuQuery.value='';assert.ok(h.ui.filterOptions.value.some(o=>o.value===h.ui.filter.actor));
 h.ui.pickFilter('梓怡学妹');assert.equal(h.ui.filter.actor,'梓怡学妹');assert.equal(h.ui.filterMenu.value,'');
 assert.equal(h.ui.filter.page,1);h.cleanup();
});

test('dismissal and navigation do not silently change filters; reset restores all defaults',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('a'))));await flush();
 h.ui.filter.actor='测试';h.ui.filter.stage='review';h.ui.filter.scope='all';h.ui.filter.q='片名';
 h.ui.filterMenu.value='stage';h.ui.closeFilterMenu();assert.equal(h.ui.filter.stage,'review');
 h.ui.filterMenu.value='actor';h.props.active=false;await flush();assert.equal(h.ui.filterMenu.value,'');
 assert.equal(h.ui.filter.actor,'测试');assert.equal(h.ui.hasFilters.value,true);
 h.ui.resetFilters();assert.equal(h.ui.hasFilters.value,false);assert.equal(h.ui.filter.stage,'pending');assert.equal(h.ui.filter.scope,'subscription');h.cleanup();
});


test('exact workbench requests find films outside subscription and keep late results isolated',async()=>{
 const h=harness();const prior=h.requests[0];
 h.props.request={code:'outside',nonce:1};await flush();
 assert.equal(h.ui.filter.scope,'all');assert.equal(h.ui.filter.stage,'all');assert.equal(h.ui.filter.q,'outside');
 assert.equal(h.ui.selectedCode.value,'outside');assert.ok(h.requests.some(r=>r.url==='/api/workbench/outside'));
 const detail=h.requests.find(r=>r.url==='/api/workbench/outside');
 detail.resolve(response({video:film('outside',{subscription_expected:0})}));await flush();
 prior.resolve(response(listing(film('stale'))));await flush();
 assert.equal(h.ui.detail.value.video.code,'outside');assert.equal(h.ui.data.items.length,0);
 assert.ok(h.requests.every(r=>!r.options?.method || r.options.method==='GET'));h.cleanup();
});

test('closing a shared workflow dialog resumes the same film and filter without a media mutation',async()=>{
 const h=harness();h.requests[0].resolve(response(listing(film('one'))));await flush();
 await h.ui.openDetail(film('one'));h.requests[1].resolve(response({video:film('one')}));await flush();
 h.ui.filter.actor='kept actor';h.ui.filter.sort_by='code_asc';
 h.props.action=()=>{h.props.overlayOpen=true;};
 await h.ui.act('resources');assert.equal(h.ui.selectedCode.value,'one');assert.equal(h.props.overlayOpen,true);
 const before=h.requests.length;h.props.overlayOpen=false;await flush();
 assert.equal(h.ui.selectedCode.value,'one');assert.equal(h.ui.filter.actor,'kept actor');assert.equal(h.ui.filter.sort_by,'code_asc');
 assert.ok(h.requests.slice(before).some(r=>r.url==='/api/workbench/one'));
 assert.ok(h.requests.every(r=>!r.options?.method || r.options.method==='GET'));h.cleanup();
});

test('detail exposes resource, preview, pending publication and guarded maintenance in one place',()=>{
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);const template=ctx.window.CNMuseWorkbench.template;
 for(const action of ['resources','preview','publication','status','short-code','organize','archive','delete']) assert.ok(template.includes("act('"+action+"')"),action);
 assert.match(template,/v-if="selectedCode && !overlayOpen"/);
 assert.match(template,/source_review_pending_count/);
 assert.match(template,/Emby 已有本片/);
});

test('reminder filtering reaches independent work and preserves the chosen scope',async()=>{
 const h=harness();h.requests[0].resolve(response({...listing(film('a')),snapshot_at:'2026-10-19',reminders:[
  {id:'resources',label:'资源待确认',hint:'多视频、多链接与剩余候选',icon:'icon-layers',count:3},
  {id:'supplement_review',label:'补充资源待审核',hint:'内容与归属',icon:'icon-files',count:1}
 ]}));await flush();
 h.ui.filter.scope='all';h.ui.filter.actor='测试';h.ui.filter.stage='done';h.ui.toggle('a');h.ui.goPage(4);
 h.ui.chooseReminder('supplement_review');
 assert.equal(h.ui.filter.reminder,'supplement_review');assert.equal(h.ui.filter.stage,'all');
 assert.equal(h.ui.filter.page,1);assert.equal(h.ui.selected.value.length,0);
 assert.equal(h.ui.filter.scope,'all');assert.equal(h.ui.filter.actor,'测试');
 assert.equal(h.ui.activeLabel.value,'补充资源待审核');
 const timer=[...h.timers.values()][0];timer();const req=h.requests.at(-1);
 assert.equal(new URL(req.url,'https://example.test').searchParams.get('reminder'),'supplement_review');
 h.ui.choose('pending');assert.equal(h.ui.filter.reminder,'');
 h.ui.chooseReminder('resources');h.ui.resetFilters();assert.equal(h.ui.filter.reminder,'');
 h.cleanup();
});

test('reminders render counts and scope independently of unread notifications',async()=>{
 const h=harness();h.requests[0].resolve(response({...listing(),snapshot_at:'2026-10-19',reminders:[
  {id:'resources',label:'资源待确认',hint:'多视频、多链接与剩余候选',icon:'icon-layers',count:3}
 ]}));await flush();
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template,{decodeEntities:value=>value});
 const state=Object.fromEntries(Object.entries(h.ui).map(([key,value])=>[key,V.unref(value)]));
 const tree=render({...state,overlayOpen:false,active:true,action(){}},[]);
 const texts=[];const walk=node=>{if(!node)return;if(Array.isArray(node)){node.forEach(walk);return;}if(typeof node==='string'){texts.push(node);return;}walk(node.children);};walk(tree);
 for(const text of ['待办提醒','资源待确认','3 部','订阅范围'])assert.ok(texts.some(t=>t.includes(text)),text);
 h.ui.chooseReminder('resources');h.props.request={code:'different',nonce:2};await flush();
 assert.equal(h.ui.filter.reminder,'');h.cleanup();
});

test('detail panel enforces a single primary CTA and folds legacy split entries under disclosure',async()=>{
 const h=harness();h.requests[0].resolve(response(listing()));await flush();
 const ctx={window:{Vue:V}};vm.runInNewContext(js,ctx);
 const render=V.compile(ctx.window.CNMuseWorkbench.template,{decodeEntities:value=>value});
 h.ui.selectedCode.value='multi';
 const compoundScenarios=[
  {name:'all-attribution-flags',video:film('multi',{stage:'review',shared_review_pending_count:1,leftover_candidate_count:4,supplement_pending_count:2,supplement_publishable_count:1,source_change_pending_count:1,unconfirmed_transfer_count:1,active_transfer_job_count:0}),expected:'attribution'},
  {name:'awaiting-transfer',video:film('multi',{stage:'awaiting_transfer',has_magnet:1,resource_count:1}),expected:'submit'},
  {name:'awaiting-file',video:film('multi',{stage:'awaiting_file',has_magnet:1}),expected:'inspect'},
  {name:'no-magnet',video:film('multi',{stage:'no_magnet',has_magnet:0}),expected:'magnet'},
  {name:'source-change',video:film('multi',{stage:'source_change',source_change_pending_count:1}),expected:'resources'},
  {name:'manual-archive',video:film('multi',{stage:'manual_review',media_type:'collection',recommended_action:'archive'}),expected:'archive'},
  {name:'manual-status',video:film('multi',{stage:'manual_review',recommended_action:'status'}),expected:'status'},
  {name:'ngi-uncertain',video:film('multi',{stage:'ngi_uncertain',recommended_action:'jobs'}),expected:'jobs'},
  {name:'complete',video:film('multi',{stage:'complete',in_emby:1}),expected:''}
 ];
 const hasPrimaryClass=node=>{
  const cls=node?.props?.class;
  if(!cls)return false;
  if(typeof cls==='string')return cls.split(/\s+/).includes('intake-primary');
  if(Array.isArray(cls))return cls.some(c=>hasPrimaryClass({props:{class:c}}));
  if(typeof cls==='object')return Boolean(cls['intake-primary']);
  return false;
 };
 for(const sc of compoundScenarios){
  assert.equal(resolvePrimaryAction(sc.video,[]),sc.expected,sc.name);
  h.ui.detail.value={video:sc.video,jobs:[],actors:[],attempts:[],candidates:[]};
  const state=Object.fromEntries(Object.entries(h.ui).map(([key,value])=>[key,V.unref(value)]));
  const tree=render({...state,overlayOpen:false,active:true,action(){}},[]);
  const primaries=[];
  let inspectorSuppress=null;
  const walk=node=>{
   if(!node)return;
   if(Array.isArray(node)){node.forEach(walk);return;}
   if(typeof node!=='object')return;
   if(node.type==='button'&&hasPrimaryClass(node))primaries.push(node);
   if(node.type==='issue-inspector')inspectorSuppress=node.props?.suppressAction ?? node.props?.['suppress-action'];
   walk(node.children);
  };
  walk(tree);
  assert.equal(primaries.length,sc.expected?1:0,sc.name+' primary button count');
  if(sc.expected)assert.equal(inspectorSuppress,true,sc.name+' must suppress duplicate inspector CTA');
 }
 h.cleanup();
});

test('sidebar folds sub-stages on overview and reveals them when selecting a group or toggling',async()=>{
 const h=harness();
 h.requests[0].resolve(response({
  ...listing(film('a')),
  counts:{review:2,awaiting_transfer:3,ngi_processing:1},
  summary:{pending:6,attention:2,waiting:3,processing:1,done:0,all:6},
  stages:[
   {id:'review',label:'多视频待确认',group:'attention'},
   {id:'awaiting_transfer',label:'等待提交转存',group:'waiting'},
   {id:'ngi_processing',label:'NGi 刮削处理中',group:'processing'}
  ]
 }));await flush();
 assert.equal(h.ui.filter.stage,'pending');
 assert.equal(h.ui.visibleSubStages.value.length,3);
 assert.equal(h.ui.showSubStages.value,false);
 h.ui.subnavOpen.value=true;
 assert.equal(h.ui.showSubStages.value,true);
 h.ui.subnavOpen.value=false;
 h.ui.choose('attention');
 assert.equal(h.ui.showSubStages.value,true);
 assert.deepEqual(h.ui.visibleSubStages.value.map(s=>s.id),['review']);
 h.cleanup();
});

test('workbench row quick action provides one-click entry and forwards attribution queue codes',async()=>{
 assert.deepEqual(rowQuickAction(film('a',{stage:'review'})),{action:'attribution',kind:'act',label:'审核归属'});
 assert.deepEqual(rowQuickAction(film('b',{stage:'source_change',source_change_pending_count:1})),{action:'resources',kind:'act',label:'核对来源'});
 assert.deepEqual(rowQuickAction(film('c',{stage:'no_magnet',has_magnet:0})),{action:'magnet',kind:'act',label:'补链接'});
 assert.equal(rowQuickAction(film('d',{stage:'shared',group_review_available:true})),null);
 assert.equal(rowQuickAction(film('e',{stage:'complete',in_emby:1})),null);
 const h=harness();
 const a=film('A-1',{stage:'review'}), b=film('B-2',{stage:'leftovers',leftover_candidate_count:2}), c=film('C-3',{stage:'complete',in_emby:1});
 h.requests[0].resolve(response(listing(a,b,c)));await flush();
 const calls=[];
 h.props.action=(action,video,meta)=>{calls.push({action,code:video.code,queue:meta?.queueCodes});};
 await h.ui.runRowAction(a);
 assert.deepEqual(calls,[{action:'attribution',code:'A-1',queue:['A-1','B-2']}]);
 h.cleanup();
});
