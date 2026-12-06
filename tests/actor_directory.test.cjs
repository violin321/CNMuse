const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const { withModules } = require('./helpers/load_modules.cjs');
const source = withModules(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'));
const result = (name, total = 1) => ({ok:true, json:async()=>({actors:[{id:1,name}],total,facets:{active:total}})});
function createUI() {
  let ui, timerId = 0;
  const requests = [], timers = new Map();
  vm.runInNewContext(source, {
    Vue: {ref:value=>({value}),reactive:value=>value,computed:fn=>({get value(){return fn();}}),watch(){},onMounted(){},createApp:options=>({mount(){ui=options.setup();}})},
    localStorage:{getItem(){},setItem(){}},sessionStorage:{getItem(){},setItem(){}},console:{log(){},error(){}},URLSearchParams,AbortController,
    fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject})),
    setTimeout:(fn,delay)=>{timers.set(++timerId,{fn,delay});return timerId;},clearTimeout:id=>timers.delete(id),
  });
  return {ui,requests,timers,runDebounce(){for(const [id,t] of timers){if(t.delay===250){timers.delete(id);return t.fn();}}}};
}
test('a late unfiltered response cannot replace search results, totals, or facets', async()=>{
  const {ui,requests}=createUI();
  const old=ui.fetchActors();
  ui.actorFilter.q='梓怡';
  const search=ui.fetchActors(1);
  assert.equal(requests[0].options.signal.aborted,true);
  requests[1].resolve(result('梓怡学妹',2));await search;
  requests[0].resolve(result('旧的完整名录',2338));await old;
  assert.equal(ui.actors.value[0].name,'梓怡学妹');
  assert.equal(ui.actorTotal.value,2);
  assert.equal(ui.actorFacets.value.active,2);
  assert.equal(ui.actorFilter.q,'梓怡');
  assert.equal(ui.actorLoading.value,false);
});
test('typing invalidates old results immediately, before the debounce fires',async()=>{
  const {ui,requests,runDebounce}=createUI();
  ui.actors.value=[{name:'保留的当前内容'}];
  const old=ui.fetchActors(3);
  ui.actorFilter.q='梓怡';ui.debounceFetchActors();
  assert.equal(ui.actorFilter.page,1);
  requests[0].resolve(result('过期结果'));await old;
  assert.equal(ui.actors.value[0].name,'保留的当前内容');
  assert.equal(ui.actorLoading.value,true);
  const next=runDebounce();requests[1].resolve(result('新结果'));await next;
  assert.equal(ui.actors.value[0].name,'新结果');
});
test('job-completion refresh deduplicates an identical in-flight query',async()=>{
  const {ui,requests}=createUI();
  ui.actorFilter.q='梓怡';ui.actorFilter.subscribed_only=true;
  const first=ui.fetchActors(2);await ui.fetchActors(ui.actorFilter.page);
  assert.equal(requests.length,1);
  const query=new URLSearchParams(requests[0].url.split('?')[1]);
  assert.equal(query.get('q'),'梓怡');assert.equal(query.get('page'),'2');assert.equal(query.get('subscribed_only'),'true');
  assert.equal(requests[0].options.signal.aborted,false);
  requests[0].resolve(result('当前结果'));await first;
});
test('clearing search cancels a scheduled search and uses the current filters',async()=>{
  const {ui,requests,timers}=createUI();
  ui.actorFilter.q='梓怡';ui.actorFilter.subscribed_only=true;ui.debounceFetchActors();
  const clear=ui.clearActorSearch();
  assert.equal([...timers.values()].filter(t=>t.delay===250).length,0);
  assert.equal(new URLSearchParams(requests[0].url.split('?')[1]).get('q'),'');
  requests[0].resolve(result('已关注列表'));await clear;
  assert.equal(ui.actorFilter.subscribed_only,true);assert.equal(ui.actorLoading.value,false);
});
test('old failures do not show errors or stop a newer loading state',async()=>{
  const {ui,requests}=createUI();
  const old=ui.fetchActors(1);const next=ui.fetchActors(2);
  requests[0].reject(new Error('old failure'));await old;
  assert.equal(ui.actorError.value,'');assert.equal(ui.toasts.value.length,0);assert.equal(ui.actorLoading.value,true);
  requests[1].resolve(result('第二页'));await next;
  assert.equal(ui.actorFilter.page,2);assert.equal(ui.actors.value[0].name,'第二页');
});
test('HTTP errors keep the previous results and expose a retry state',async()=>{
  const {ui,requests}=createUI();ui.actors.value=[{name:'已有结果'}];
  const pending=ui.fetchActors();requests[0].resolve({ok:false,status:500,json:async()=>({})});await pending;
  assert.equal(ui.actors.value[0].name,'已有结果');assert.match(ui.actorError.value,/重试/);assert.equal(ui.actorLoading.value,false);
});
test('response filter identity is checked even without an input event',async()=>{
  const {ui,requests}=createUI();const pending=ui.fetchActors();ui.actorFilter.segment='empty';
  requests[0].resolve(result('错误分类'));await pending;assert.equal(ui.actors.value.length,0);
});

test('clearing search returns keyboard focus to the search input',async()=>{
  const {ui,requests}=createUI();let focused=0;
  ui.actorSearchInput.value={focus(){focused++;}};ui.actorFilter.q='梓怡';
  const clear=ui.clearActorSearch();assert.equal(focused,1);
  requests[0].resolve(result('目录'));await clear;
});
