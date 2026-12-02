const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8');
function createUI(fetch) {
  let ui;
  const ctx = {
    Vue: {
      ref: value => ({value}), reactive: value => value,
      computed: fn => ({get value() { return fn(); }}),
      watch() {}, onMounted() {},
      createApp: options => ({mount() {ui=options.setup();}}),
    },
    localStorage: {getItem() {}, setItem() {}},
    sessionStorage: {getItem() {}, setItem() {}},
    console: {log() {},error() {}}, fetch, AbortController, URLSearchParams,
    setTimeout() {}, clearTimeout() {},
  };
  vm.runInNewContext(source,ctx);
  ui.actorProfile.id=1;
  ui.actorProfile.data={actor:{name:'测试艺人',cover_url:''}};
  return ui;
}
const response = data => ({ok:true,json:async()=>data});
test('old actor responses cannot overwrite the current external panel', async()=>{
  let resolveFirst;
  const ui=createUI(url=>url.includes('/1/') ? new Promise(resolve=>resolveFirst=resolve) : Promise.resolve(response({marker:'second'})));
  const first=ui.fetchActorExternal();
  ui.actorProfile.id=2;
  await ui.fetchActorExternal();
  resolveFirst(response({marker:'first'}));
  await first;
  assert.equal(ui.actorExternal.data.marker,'second');
});
test('scan progress cannot be confused with page-one job completion', ()=>{
  const ui=createUI();
  ui.actorExternal.data={scan:{status:'running',pages_scanned:1,total_pages:21},profile:{avatar_url:'/avatar',avatar_selected:false}};
  assert.equal(ui.externalScanBusy.value,true);
  assert.match(ui.externalScanLabel.value,/1 \/ 21/);
  assert.equal(ui.actorUsesExternalAvatar.value,false);
  ui.actorExternal.data.scan.status='incomplete';
  assert.equal(ui.externalScanLabel.value,'核查未完成');
  assert.equal(ui.externalScanBusy.value,false);
});
test('scan submission is immediate, deduplicated locally, and does not track page one as full scan',async()=>{
  let release, calls=[];
  const ui=createUI((url,options)=>{
    calls.push({url,options});
    if(options?.method==='POST') return new Promise(resolve=>release=resolve);
    return Promise.resolve(response({scan:{status:'queued'},profile:null}));
  });
  const first=ui.queueActorExternal('scan');
  assert.equal(ui.actorExternal.busy,'scan');
  await ui.queueActorExternal('scan');
  assert.equal(calls.length,1);
  release(response({success:true,job_id:7,duplicate:false}));
  await first;
  assert.equal(ui.actorExternal.busy,'');
  assert.equal(ui.trackedJobs.value.length,0);
});

test('external avatar selection updates directory, followed list and profile together', async () => {
  const avatar = '/api/actors/1/external-avatar?v=abc';
  let selected = false;
  const ui = createUI(async (url, options) => {
    if (options?.method === 'PATCH') {
      selected = JSON.parse(options.body).selected;
      return response({success:true, avatar_selected:selected, avatar_url:avatar});
    }
    return response({profile:{avatar_selected:selected, avatar_url:avatar}});
  });
  ui.actorProfile.data.actor = {id:1, name:'测试艺人', cover_url:'https://example.test/cover.jpg'};
  ui.actors.value = [{...ui.actorProfile.data.actor}];
  ui.allSubscribedActors.value = [{...ui.actorProfile.data.actor}];
  await ui.fetchActorExternal();
  await ui.selectExternalAvatar(true);
  for (const actor of [ui.actorProfile.data.actor, ui.actors.value[0], ui.allSubscribedActors.value[0]]) {
    assert.equal(ui.getActorPortraitUrl(actor), avatar);
    assert.equal(actor.cover_url, 'https://example.test/cover.jpg');
  }
  assert.equal(ui.actorUsesExternalAvatar.value, true);
  await ui.selectExternalAvatar(false);
  assert.match(ui.actorPortraitUrl.value, /^\/api\/image-proxy/);
  assert.equal(ui.actors.value[0].avatar_selected, false);
});

test('failed or missing avatar falls back to cover then initials; local avatars never use image proxy', () => {
  const ui = createUI();
  const actor = {id:1, avatar_selected:true, external_avatar_url:'/api/actors/1/external-avatar?v=abc', cover_url:'https://example.test/cover.jpg'};
  const fail = url => ui.actorImageError({target:{getAttribute:()=>url}});
  assert.equal(ui.getActorPortraitUrl(actor), actor.external_avatar_url);
  fail(actor.external_avatar_url);
  const cover = ui.getActorPortraitUrl(actor);
  assert.match(cover, /^\/api\/image-proxy/);
  fail(cover);
  assert.equal(ui.getActorPortraitUrl(actor), '');
  actor.external_avatar_url = '/api/actors/1/external-avatar?v=new-cache';
  assert.equal(ui.getActorPortraitUrl(actor), actor.external_avatar_url);
});

test('invalid, missing and repeated image choices cannot submit extra writes', async () => {
  let calls = 0;
  const ui = createUI(() => { calls++; });
  await ui.selectExternalAvatar(true);
  await ui.selectExternalAvatar(false);
  await ui.selectExternalAvatar({type:'click'});
  assert.equal(calls, 0);
});

test('avatar save cannot be undone by an older poll', async () => {
  let resolvePoll;
  let calls = 0;
  const avatar = '/api/actors/1/external-avatar?v=abc';
  const ui = createUI((url, options) => {
    if (options?.method === 'PATCH') return Promise.resolve(response({success:true, avatar_selected:true, avatar_url:avatar}));
    if (!calls++) return new Promise(resolve => {resolvePoll=resolve;});
    return Promise.resolve(response({profile:{avatar_selected:true, avatar_url:avatar}}));
  });
  ui.actorProfile.data.actor = {id:1, name:'测试艺人', avatar_selected:false};
  ui.actorExternal.data = {profile:{avatar_url:avatar, avatar_selected:false}};
  const poll = ui.fetchActorExternal();
  await ui.selectExternalAvatar(true);
  resolvePoll(response({profile:{avatar_url:avatar, avatar_selected:false}}));
  await poll;
  assert.equal(ui.actorUsesExternalAvatar.value, true);
});

test('external workspace uses one portaled dialog and does not cancel queued jobs on close', () => {
  const template = fs.readFileSync(path.join(__dirname, '../app/templates/index.html'), 'utf8');
  const ui = createUI();
  ui.actorExternal.data = {scan:{status:'queued', job_id:7}};
  ui.actorExternalDialog.show = true;
  ui.closeActorExternalDialog();
  assert.equal(ui.actorExternalDialog.show, false);
  assert.equal(ui.actorExternal.data.scan.job_id, 7);
  assert.match(template, /<teleport to="body">/);
  assert.match(template, /aria-labelledby="actor-external-title"/);
  assert.doesNotMatch(template, /actorReferenceEditor\.show/);
});

test('unlink in the shared dialog clears the old portrait without closing or nesting dialogs', async () => {
  const ui = createUI(async (url, options) => options?.method === 'PATCH'
    ? response({success:true,xchina_url:'',xchina_aliases:[]})
    : response({linked:false,profile:null,scan:null}));
  const actor = {id:1,name:'测试艺人',xchina_url:'https://xchina.co/model/id-test.html',avatar_selected:true,external_avatar_url:'/api/actors/1/external-avatar?v=abc'};
  ui.actorProfile.data.actor = actor;
  ui.actors.value = [{...actor}];
  ui.actorExternalDialog.show = true;
  ui.actorExternalDialog.tab = 'link';
  await ui.saveActorReference();
  assert.equal(ui.actorExternalDialog.show, true);
  assert.equal(ui.actorExternalDialog.tab, 'profile');
  assert.equal(ui.actors.value[0].avatar_selected, false);
  assert.equal(ui.actorProfile.data.actor.external_avatar_url, null);
});

test('a newly refreshed profile retries an image that failed earlier, even if bytes are unchanged', async () => {
  const avatar = '/api/actors/1/external-avatar?v=same-cache';
  const ui = createUI(async () => response({profile:{avatar_url:avatar,avatar_selected:true,updated_at:'new'}}));
  ui.actorProfile.data.actor = {id:1,name:'测试艺人',avatar_selected:true,external_avatar_url:avatar};
  ui.actorExternal.data = {profile:{avatar_url:avatar,avatar_selected:true,updated_at:'old'}};
  ui.actorImageError({target:{getAttribute:()=>avatar}});
  assert.equal(ui.actorPortraitUrl.value, '');
  await ui.fetchActorExternal();
  assert.equal(ui.actorPortraitUrl.value, avatar);
});

test('name lookup prefills actor name and selection only changes the draft URL', async () => {
  const calls = [];
  const candidate = {name:'测试艺人',url:'https://xchina.co/model/id-ab12.html',match:'exact'};
  const ui = createUI(async (url, options) => {
    calls.push({url, options});
    return response(url.endsWith('external-search') ? {candidates:[candidate],cached:false,has_more:false} : {});
  });
  ui.openActorExternalDialog('link');
  assert.equal(ui.actorNameSearch.query, '测试艺人');
  await ui.searchActorReference();
  assert.equal(ui.actorNameSearch.searched, true);
  ui.chooseActorSearchCandidate(ui.actorNameSearch.candidates[0]);
  assert.equal(ui.actorReferenceEditor.url, candidate.url);
  assert.equal(ui.actorNameSearch.selectedName, candidate.name);
  assert.equal(ui.actorProfile.data.actor.xchina_url, undefined);
  assert.equal(ui.actorProfile.data.actor.avatar_selected, undefined);
  assert.equal(calls.filter(call => call.options?.method === 'POST').length, 1);
  assert.ok(calls.every(call => call.options?.method !== 'PATCH'));
});

test('name lookup responds immediately and ignores duplicate submits', async () => {
  let release, count = 0;
  const ui = createUI(() => { count++; return new Promise(resolve => { release = resolve; }); });
  ui.actorExternalDialog.show = true; ui.actorNameSearch.query = '测试艺人';
  const first = ui.searchActorReference();
  assert.equal(ui.actorNameSearch.loading, true);
  await ui.searchActorReference();
  assert.equal(count, 1);
  release(response({candidates:[]})); await first;
  assert.equal(ui.actorNameSearch.loading, false);
  assert.equal(ui.actorNameSearch.searched, true);
});

test('editing a name invalidates old responses and cannot clear a newer loading state', async () => {
  const pending = [];
  const ui = createUI((_url, options) => new Promise(resolve => pending.push({resolve, options})));
  ui.actorExternalDialog.show = true; ui.actorNameSearch.query = '旧名称';
  const old = ui.searchActorReference();
  ui.useActorSearchName('新名称');
  assert.equal(pending[0].options.signal.aborted, true);
  const latest = ui.searchActorReference();
  pending[0].resolve(response({candidates:[{name:'旧名称',url:'https://xchina.co/model/id-old.html'}]}));
  await old;
  assert.equal(ui.actorNameSearch.loading, true);
  assert.equal(ui.actorNameSearch.candidates.length, 0);
  pending[1].resolve(response({candidates:[{name:'新名称',url:'https://xchina.co/model/id-new.html'}]}));
  await latest;
  assert.equal(ui.actorNameSearch.candidates[0].name, '新名称');
});

test('closing and reopening cannot receive stale search data', async () => {
  let resolveSearch, searchSignal;
  const ui = createUI((url, options) => url.endsWith('external-search') ? new Promise(resolve => {resolveSearch=resolve; searchSignal=options.signal;}) : Promise.resolve(response({})));
  ui.openActorExternalDialog('link');
  const pending = ui.searchActorReference();
  ui.closeActorExternalDialog();
  assert.equal(searchSignal.aborted, true);
  ui.openActorExternalDialog('link');
  resolveSearch(response({candidates:[{name:'旧名称',url:'https://xchina.co/model/id-old.html'}]}));
  await pending;
  assert.equal(ui.actorNameSearch.searched, false);
  assert.equal(ui.actorNameSearch.candidates.length, 0);
});

test('changed actor cannot receive search result or error', async () => {
  let reject;
  const ui = createUI(() => new Promise((_resolve, fail) => {reject=fail;}));
  ui.actorExternalDialog.show=true; ui.actorNameSearch.query='测试';
  const pending=ui.searchActorReference();
  ui.actorProfile.id=2;
  reject(new Error('旧艺人报错')); await pending;
  assert.equal(ui.actorNameSearch.error,'');
  assert.equal(ui.actorNameSearch.searched,false);
});

test('errors are not empty success and invalid input does not fetch', async () => {
  let calls=0;
  const ui=createUI(async () => { calls++; return {ok:false,json:async()=>({detail:'已有资料搜索进行中，请稍后重试'})}; });
  ui.actorExternalDialog.show=true; ui.actorNameSearch.query='a';
  await ui.searchActorReference(); assert.equal(calls,0);
  ui.actorNameSearch.query='测试'; await ui.searchActorReference();
  assert.equal(ui.actorNameSearch.loading,false);
  assert.equal(ui.actorNameSearch.searched,false);
  assert.match(ui.actorNameSearch.error,/搜索进行中/);
});

test('candidate links are limited to profiles and detached selection cannot change draft', async () => {
  const ui=createUI(async()=>response({candidates:[{name:'非法',url:'javascript:alert(1)'},{name:'影片',url:'https://xchina.co/video/id-test.html'},{name:'艺人',url:'https://xchina.co/model/id-test.html'}]}));
  ui.actorExternalDialog.show=true; ui.actorNameSearch.query='测试';
  await ui.searchActorReference();
  assert.equal(ui.actorNameSearch.candidates.length,1);
  ui.chooseActorSearchCandidate({name:'旧艺人',url:'https://xchina.co/model/id-old.html'});
  assert.equal(ui.actorReferenceEditor.url,'');
  ui.actorReferenceEditor.saving=true;
  ui.chooseActorSearchCandidate(ui.actorNameSearch.candidates[0]);
  assert.equal(ui.actorReferenceEditor.url,'');
});

test('search thumbnails use only internal image endpoints and failures do not remove selectable names', async () => {
  const avatar = '/api/xchina/search-avatar/' + 'a'.repeat(64) + '.jpg';
  const candidates = [
    {name:'测试甲',url:'https://xchina.co/model/id-ab12.html',avatar_url:avatar},
    {name:'测试乙',url:'https://xchina.co/model/id-ab13.html',avatar_url:'https://evil.test/image.jpg'},
    {name:'测试丙',url:'https://xchina.co/model/id-ab14.html',avatar_url:avatar+'?url=evil'},
    null,
  ];
  const ui = createUI(async () => response({candidates}));
  ui.actorExternalDialog.show=true; ui.actorNameSearch.query='测试';
  await ui.searchActorReference();
  assert.equal(ui.actorNameSearch.candidates.length, 3);
  const candidate = ui.actorNameSearch.candidates[0];
  assert.equal(candidate.avatar_url, avatar);
  assert.equal(candidate.avatarFailed, false);
  assert.equal(ui.actorNameSearch.candidates[1].avatar_url, '');
  assert.equal(ui.actorNameSearch.candidates[2].avatar_url, '');
  ui.actorSearchAvatarError(candidate);
  assert.equal(candidate.avatarFailed, true);
  ui.chooseActorSearchCandidate(candidate);
  assert.equal(ui.actorReferenceEditor.url, candidate.url);
  assert.equal(ui.actorProfile.data.actor.avatar_selected, undefined);
  await ui.searchActorReference();
  assert.equal(ui.actorNameSearch.candidates[0].avatarFailed, false);
  ui.actorSearchAvatarError(candidate); // An old image event must not poison a fresh result.
  assert.equal(ui.actorNameSearch.candidates[0].avatarFailed, false);
});

test('biography is optional and belongs only to the current confirmed association', () => {
  const ui = createUI();
  const url = 'https://xchina.co/model/id-ab12.html';
  ui.actorExternal.data = {profile:{source_url:url,description:'独立保存的外部简介'}};
  assert.equal(ui.actorBiography.value, '');
  ui.actorProfile.data.actor.xchina_url = url;
  assert.equal(ui.actorBiography.value, '独立保存的外部简介');
  assert.equal(ui.actorBiographyLong.value, false);
  for (const description of [undefined, null, {}, '', '  ', '这个人很懒，什么都没留下。', '这个人很懒, 什么都没留下']) {
    ui.actorExternal.data.profile.description = description;
    assert.equal(ui.actorBiography.value, '');
  }
  ui.actorExternal.data.profile.description = '简介';
  ui.actorProfile.data.actor.xchina_url = 'https://xchina.co/model/id-new.html';
  assert.equal(ui.actorBiography.value, '');
});

test('long biography expands as plain text and resets for a different actor, link or text', () => {
  const ui = createUI();
  const url = 'https://xchina.co/model/id-ab12.html';
  const description = '🎨'.repeat(110) + '<script>not markup</script>';
  ui.actorProfile.data.actor.xchina_url = url;
  ui.actorExternal.data = {profile:{source_url:url,description}};
  assert.equal(ui.actorBiographyLong.value, true);
  assert.equal(ui.actorBiographyText.value, '🎨'.repeat(96)+'…');
  ui.toggleActorBiography();
  assert.equal(ui.actorBiographyExpanded.value, true);
  assert.equal(ui.actorBiographyText.value, description);
  ui.toggleActorBiography();
  assert.equal(ui.actorBiographyExpanded.value, false);
  ui.toggleActorBiography();
  ui.actorProfile.id=2;
  assert.equal(ui.actorBiographyExpanded.value, false);
  ui.toggleActorBiography();
  ui.actorExternal.data.profile.description += ' 新资料';
  assert.equal(ui.actorBiographyExpanded.value, false);
  ui.toggleActorBiography();
  ui.actorProfile.data.actor.xchina_url='https://xchina.co/model/id-new.html';
  assert.equal(ui.actorBiographyExpanded.value, false);
  assert.equal(ui.actorBiographyText.value, '');
  const template = fs.readFileSync(path.join(__dirname, '../app/templates/index.html'), 'utf8');
  assert.match(template, /<p id="actor-profile-biography-text">{{ actorBiographyText }}<\/p>/);
  assert.match(template, /:aria-expanded="actorBiographyExpanded"/);
  assert.doesNotMatch(template, /v-html="actorBiography/);
});

test('save and refresh uses one atomic write and updates biography and default avatar on all surfaces', async () => {
  const url = 'https://xchina.co/model/id-test.html';
  const calls = []; let finishSave, jobStatus = 'queued';
  const job = () => ({id:9,job_type:'xchina_profile',status:jobStatus,payload:{actor_id:1,name:'测试艺人'}});
  const ui = createUI(async (path, options) => {
    calls.push({path,options});
    if (options?.method === 'PATCH') return new Promise(resolve => {finishSave=resolve;});
    if (path === '/api/jobs/9') return response(job());
    if (path.startsWith('/api/jobs?')) return response({jobs:[job()],summary:{}});
    if (path.includes('/external-data')) return response({linked:true,profile:{source_url:url,
      description:jobStatus==='success'?'自动更新的简介':'旧简介',avatar_selected:jobStatus==='success',
      avatar_url:jobStatus==='success'?'/api/actors/1/external-avatar?v=new':null,job_status:jobStatus}});
    return response({});
  });
  ui.actorProfile.data.actor.id=1;
  ui.actorProfile.data.actor.xchina_url=url;
  ui.actors.value=[{...ui.actorProfile.data.actor}];
  ui.allSubscribedActors.value=[{...ui.actorProfile.data.actor}];
  ui.actorReferenceEditor.url=url;
  ui.actorReferenceEditor.aliases='别名一、别名二';
  ui.actorExternalDialog.show=true; ui.actorExternalDialog.tab='link';
  const saving = ui.saveActorReference();
  assert.equal(ui.actorReferenceEditor.saving,true);
  await ui.saveActorReference();
  assert.equal(calls.filter(c=>c.options?.method==='PATCH').length,1);
  const payload=JSON.parse(calls[0].options.body);
  assert.equal(payload.refresh_profile,true);
  assert.deepEqual(payload.aliases,['别名一','别名二']);
  finishSave(response({success:true,xchina_url:url,xchina_aliases:['别名一','别名二'],profile_refresh:{job_id:9,duplicate:false}}));
  await saving;
  assert.equal(ui.actorReferenceEditor.saving,false);
  assert.equal(ui.actorExternalDialog.tab,'profile');
  assert.equal(ui.externalProfileBusy.value,true);
  assert.equal(ui.actorBiography.value,'旧简介');
  assert.equal(ui.actorProfile.data.actor.avatar_selected,false);
  assert.equal(ui.trackedJobs.value[0].id,9);
  assert.ok(ui.toasts.value.some(t=>t.message.includes('排队')));
  jobStatus='success';
  await ui.fetchJobs(); await new Promise(setImmediate);
  assert.equal(ui.actorBiography.value,'自动更新的简介');
  for (const actor of [ui.actorProfile.data.actor,ui.actors.value[0],ui.allSubscribedActors.value[0]]) {
    assert.equal(actor.avatar_selected,true);
    assert.equal(ui.getActorPortraitUrl(actor),'/api/actors/1/external-avatar?v=new');
  }
  assert.equal(ui.externalProfileBusy.value,false);
  assert.ok(calls.every(c=>!c.options?.method || c.options.method==='PATCH'));
});

test('failed save keeps candidate draft and does not pretend a refresh is queued', async () => {
  const calls=[];
  const ui=createUI(async(path,options)=>{calls.push({path,options});return {ok:false,json:async()=>({detail:'保存与排队失败，请重试'})};});
  ui.actorProfile.data.actor.xchina_url='https://xchina.co/model/id-old.html';
  ui.actorReferenceEditor.url='https://xchina.co/model/id-new.html';
  ui.actorNameSearch.selectedName='新候选';
  ui.actorExternalDialog.tab='link';
  await ui.saveActorReference();
  assert.equal(calls.length,1);
  assert.equal(ui.actorReferenceEditor.saving,false);
  assert.equal(ui.actorReferenceEditor.url,'https://xchina.co/model/id-new.html');
  assert.equal(ui.actorNameSearch.selectedName,'新候选');
  assert.equal(ui.actorProfile.data.actor.xchina_url,'https://xchina.co/model/id-old.html');
  assert.equal(ui.actorExternalDialog.tab,'link');
  assert.match(ui.actorReferenceEditor.error,/保存与排队失败/);
  assert.equal(ui.trackedJobs.value.length,0);
});

test('unlink sends no refresh request and a changed actor cannot receive an old save result', async () => {
  const calls=[];
  const ui=createUI(async(path,options)=>{
    calls.push({path,options});
    return response(options?.method==='PATCH'?{success:true,xchina_url:'',xchina_aliases:[],profile_refresh:null}:{linked:false,profile:null});
  });
  await ui.saveActorReference();
  assert.equal(JSON.parse(calls[0].options.body).refresh_profile,false);
  assert.equal(ui.trackedJobs.value.length,0);
  let finish;
  const switched=createUI((path,options)=> options?.method==='PATCH'?new Promise(resolve=>{finish=resolve;}):Promise.resolve(response({jobs:[],summary:{}})));
  switched.actorReferenceEditor.url='https://xchina.co/model/id-old.html';
  switched.actorExternalDialog.tab='link';
  const pending=switched.saveActorReference();
  switched.actorProfile.id=2;
  switched.actorProfile.data={actor:{id:2,name:'另一个艺人'}};
  finish(response({success:true,xchina_url:'https://xchina.co/model/id-old.html',xchina_aliases:[],profile_refresh:{job_id:8,duplicate:false}}));
  await pending;
  assert.equal(switched.actorProfile.data.actor.xchina_url,undefined);
  assert.equal(switched.actorExternal.data,null);
  assert.equal(switched.actorExternalDialog.tab,'link');
});

test('terminal profile failure refreshes the warning without misreporting a failed save', async () => {
  const url='https://xchina.co/model/id-test.html';
  let state='queued';
  const job=()=>({id:10,job_type:'xchina_profile',status:state,payload:{actor_id:1}});
  const ui=createUI(async(path,options)=> {
    if(options?.method==='PATCH') return response({success:true,xchina_url:url,xchina_aliases:[],profile_refresh:{job_id:10,duplicate:false}});
    if(path==='/api/jobs/10') return response(job());
    if(path.startsWith('/api/jobs?')) return response({jobs:[job()]});
    if(path.includes('/external-data')) return response({linked:true,profile:{source_url:url,description:'保留旧简介',job_status:state,error:state==='failed'?'源站暂不可用':null}});
    return response({});
  });
  ui.actorReferenceEditor.url=url;
  await ui.saveActorReference();
  state='failed'; await ui.fetchJobs(); await new Promise(setImmediate);
  assert.equal(ui.actorProfile.data.actor.xchina_url,url);
  assert.equal(ui.actorReferenceEditor.error,'');
  assert.equal(ui.actorExternal.data.profile.error,'源站暂不可用');
  assert.equal(ui.actorBiography.value,'保留旧简介');
  assert.equal(ui.externalProfileBusy.value,false);
});


test('choosing the current cover cancels a pending automatic avatar selection', async () => {
  const calls=[];
  const ui=createUI(async(url,options)=>{
    calls.push({url,options});
    if(options?.method==='PATCH') return response({success:true,avatar_selected:false,avatar_auto_select:false});
    return response({profile:{avatar_selected:false,avatar_auto_select:false,job_status:'running'}});
  });
  ui.actorProfile.data.actor={id:1,name:'测试艺人',avatar_selected:false};
  ui.actorExternal.data={profile:{avatar_selected:false,avatar_auto_select:true,job_status:'running'}};
  await ui.selectExternalAvatar(false);
  assert.equal(calls.filter(c=>c.options?.method==='PATCH').length,1);
  assert.deepEqual(JSON.parse(calls[0].options.body),{selected:false});
  assert.equal(ui.actorExternal.data.profile.avatar_auto_select,false);
  await ui.selectExternalAvatar(false);
  assert.equal(calls.filter(c=>c.options?.method==='PATCH').length,1);
});

test('missing pagination displays partial results, never an active or complete scan', () => {
  const ui = createUI();
  ui.actorExternal.data = {scan:{status:'unverified',pages_scanned:1,total_pages:null}};
  assert.equal(ui.externalScanBusy.value,false);
  assert.match(ui.externalScanLabel.value,/完整性未确认.*1 页/);
});

const reviewWork = {url:'https://xchina.co/video/id-test.html',title:'城市图书馆之旅',candidates:[]};
const reviewCandidate = {id:12,code:'tx1001',title:'城市图书馆之旅',review_token:'a'.repeat(64)};
function prepareReview(ui) {
  ui.actorExternal.data={scan:{id:'scan-1',status:'unverified'},works:[reviewWork],page:2,profile:null};
  ui.actorExternal.page=2;
}

test('match submission locks immediately, sends a scoped token, and reclamps the last page',async () => {
  const calls=[]; let release;
  const ui=createUI((url,options)=>{
    calls.push({url,options});
    if(options?.method==='PATCH') return new Promise(resolve=>release=resolve);
    return Promise.resolve(response({scan:{id:'scan-1'},works:[],page:1,profile:null}));
  });
  prepareReview(ui);
  const pending=ui.reviewActorExternal(reviewWork,reviewCandidate,'confirm');
  assert.match(ui.actorExternal.busy,/match:/);
  await ui.reviewActorExternal(reviewWork,reviewCandidate,'confirm');
  assert.equal(calls.length,1);
  assert.deepEqual(JSON.parse(calls[0].options.body),{scan_id:'scan-1',work_url:reviewWork.url,video_id:12,action:'confirm',review_token:'a'.repeat(64)});
  release(response({success:true})); await pending;
  assert.equal(ui.actorExternal.busy,'');
  assert.equal(ui.actorExternal.page,1);
  assert.equal(ui.actorExternal.reviewJump,'confirmed');
  assert.match(ui.actorExternal.reviewNotice,/入库状态未改变/);
  assert.equal(ui.trackedJobs.value.length,0);
});

test('a stale match error preserves the candidate and does not show success',async () => {
  const ui=createUI(async()=>({ok:false,json:async()=>({detail:'快照已更新，请刷新结果'})}));
  prepareReview(ui);
  await ui.reviewActorExternal(reviewWork,reviewCandidate,'reject');
  assert.equal(ui.actorExternal.busy,'');
  assert.equal(ui.actorExternal.data.works[0],reviewWork);
  assert.match(ui.actorExternal.error,/快照已更新/);
  assert.equal(ui.actorExternal.reviewNotice,'');
});

test('a completed match request cannot overwrite another actor panel', async () => {
  let release; const calls=[];
  const ui=createUI((url)=>{calls.push(url);return new Promise(resolve=>release=resolve);});
  prepareReview(ui);
  const pending=ui.reviewActorExternal(reviewWork,reviewCandidate,'confirm');
  ui.actorProfile.id=2;
  Object.assign(ui.actorExternal,{data:{marker:'other-actor'},busy:'other-action',reviewNotice:'other-notice'});
  release(response({success:true})); await pending;
  assert.equal(ui.actorExternal.data.marker,'other-actor');
  assert.equal(ui.actorExternal.busy,'other-action');
  assert.equal(ui.actorExternal.reviewNotice,'other-notice');
  assert.equal(calls.length,1);
});

test('external screenshot link and local cover stay visible for manual confirmations', () => {
  const template = fs.readFileSync(path.join(__dirname, '../app/templates/index.html'), 'utf8');
  assert.match(template, /站内预览[\s\S]*?原站作品[\s\S]*?actor-external-source-title/);
  assert.match(template, /work\.match_status === 'title_candidate' \|\| work\.match_status === 'confirmed'/);
  assert.match(template, /work\.local_video\.cover_url/);
  assert.match(template, /candidate\.cover_url/);
  assert.match(template, /rel="noopener noreferrer" class="actor-profile-link actor-external-source-link"/);
  assert.match(template, /v-if="v.external_screenshots && v.external_screenshots.length"/);
  assert.match(template, /:src="currentScreenshot.image_url"/);
});

test('nested screenshot dialog traps focus and Escape does not close the outer dialog', () => {
  assert.match(source, /screenshotViewer\.show && event\.key === 'Escape'|if \(event\.key === 'Escape'\)[\s\S]*?event\.stopImmediatePropagation\(\)/);
  assert.match(source, /if \(screenshotViewer\.show\) return;\s*if \(actorExternalDialog\.show\)/);
  assert.match(source, /const controls = \[\.\.\.panel\.querySelectorAll\('button:not\(:disabled\), a\[href\]'\)\]/);
});

test('screenshot preview fetches only after opening and can switch confirmed references', () => {
  const calls=[];
  const ui=createUI(url => {calls.push(url); return Promise.resolve(response({}));});
  const sources=[{title:'A',image_url:'/api/actors/1/external-screenshot/a.jpg'},
                 {title:'B',image_url:'/api/actors/1/external-screenshot/b.jpg'}];
  assert.equal(ui.screenshotViewer.show,false);
  assert.equal(calls.length,0);
  ui.openScreenshotViewer(sources,'/cover.jpg');
  assert.equal(ui.currentScreenshot.value.title,'A');
  assert.equal(ui.screenshotViewer.loading,true);
  ui.screenshotViewer.loading=false;
  ui.stepScreenshot(1);
  assert.equal(ui.screenshotViewer.loading,true);
  assert.equal(ui.currentScreenshot.value.title,'B');
  ui.closeScreenshotViewer();
  assert.equal(ui.screenshotViewer.show,false);
  assert.equal(calls.length,0); // <img> owns the lazy request, never a background fetch.
});

test('review requires displayed scan and token and supports undo without transfer calls',async () => {
  const calls=[];
  const ui=createUI(async(url,options)=>{calls.push({url,options});return response(options?{success:true}:{scan:{id:'scan-1'},page:1,profile:null});});
  await ui.reviewActorExternal(reviewWork,reviewCandidate,'confirm');
  assert.equal(calls.length,0);
  prepareReview(ui);
  await ui.reviewActorExternal(reviewWork,{id:12},'confirm');
  await ui.reviewActorExternal(reviewWork,reviewCandidate,'transfer');
  assert.equal(calls.length,0);
  await ui.reviewActorExternal(reviewWork,reviewCandidate,'undo');
  assert.match(ui.actorExternal.reviewNotice,/已撤销/);
  assert.equal(ui.actorExternal.reviewJump,'review');
  assert.equal(calls.filter(c=>c.options).length,1);
  assert.match(calls[0].url,/external-match$/);
  assert.equal(JSON.parse(calls[0].options.body).action,'undo');
});

test('source health epoch times use viewer timezone, not truncated UTC text', () => {
  const ui=createUI();
  const seconds=1791974997;
  assert.equal(ui.xchinaSourceTime(seconds),new Date(seconds*1000).toLocaleString('zh-CN',{hour12:false}));
  assert.equal(ui.xchinaSourceTime(null),'暂无');
});
