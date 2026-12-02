const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createUI,response,flush} = require('./helpers/ui_harness.cjs');
const link = 'ed2k://|file|sample.mp4|123456789|'+'a'.repeat(32)+'|/';
const revision = 'a'.repeat(64);
const settleQueued = h => h.settle(request => request.url === '/api/jobs/27'
  ? {id:27,job_type:'push_video',status:'queued',payload:{code:'qa-ed2k'}}
  : {videos:[],total:0});
const openReplacement = async h => {
  const opening=h.ui.openResourceReplacement({code:'qa-ed2k'});await flush();
  h.requests[0].resolve(response({success:true,revision}));await opening;
};
const saveManual = async value => {
  const h=createUI();h.ui.openVideoMagnetEditor({code:'qa-ed2k'});
  h.ui.videoMagnetEditor.magnet=value;
  const saving=h.ui.saveVideoMagnet();
  assert.equal(h.requests.length,1, 'valid link should reach the save endpoint');
  assert.equal(h.requests[0].options.method,'PATCH');
  assert.deepEqual(JSON.parse(h.requests[0].options.body),{magnet:value.trim(),auto_transfer:true});
  h.requests[0].resolve(response({success:true,magnet:value.trim(),queued:true,job_id:27}));
  await flush();await settleQueued(h);await saving;
  assert.equal(h.requests.filter(request=>request.options?.method==='POST').length,0,
    'save and enqueue use one atomic endpoint rather than a second transfer request');
  return h;
};

test('manual ED2K submission saves and tracks its transfer with one request', async () => {
  const h=createUI(); h.ui.openVideoMagnetEditor({code:'qa-ed2k'});
  h.ui.videoMagnetEditor.magnet=link;
  const saving=h.ui.saveVideoMagnet();
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].options.method,'PATCH');
  assert.deepEqual(JSON.parse(h.requests[0].options.body),{magnet:link,auto_transfer:true});
  h.requests[0].resolve(response({success:true,magnet:link,queued:true,job_id:27}));
  await flush(); await settleQueued(h); await saving;
  assert.equal(h.ui.videoMagnetEditor.show,false);
  assert.equal(h.ui.videoMagnetEditor.video.download_status,'pending');
  assert.equal(h.ui.trackedJobs.value[0].id,27);
  assert.equal(h.ui.trackedJobs.value[0].job_type,'push_video');
  assert.equal(h.ui.trackedJobs.value[0].status,'queued');
  assert.match(h.ui.toasts.value[0].message,/已保存并排队转存/);
});

test('manual transfer duplicate receipt reuses a single tracked job', async () => {
  const h=await saveManual(link);
  h.ui.openVideoMagnetEditor(h.ui.videoMagnetEditor.video);
  h.ui.videoMagnetEditor.magnet=link;
  const saving=h.ui.saveVideoMagnet();
  h.pending('/api/videos/qa-ed2k/magnet')[0].resolve(response({success:true,magnet:link,queued:true,job_id:27,duplicate:true}));
  await flush();await settleQueued(h);await saving;
  assert.equal(h.ui.trackedJobs.value.filter(job=>job.id===27).length,1);
  assert.match(h.ui.toasts.value.at(-1).message,/已在队列/);
});

test('manual collection link remains save-only before explicit collection archiving', async () => {
  const h=createUI();h.ui.openVideoMagnetEditor({code:'qa-ed2k',media_type:'collection'});
  h.ui.videoMagnetEditor.magnet=link;
  const saving=h.ui.saveVideoMagnet();
  assert.deepEqual(JSON.parse(h.requests[0].options.body),{magnet:link,auto_transfer:false});
  h.requests[0].resolve(response({success:true,magnet:link}));
  await flush();await h.settle({videos:[],total:0});await saving;
  assert.equal(h.ui.videoMagnetEditor.show,false);
  assert.equal(h.ui.trackedJobs.value.length,0);
  assert.equal(h.ui.videoMagnetEditor.video.download_status,undefined);
  assert.match(h.ui.toasts.value[0].message,/归档合集/);
  assert.equal(h.requests.filter(request=>request.options?.method==='POST').length,0);
});

test('manual submission stays open with input preserved when saving or enqueueing fails', async () => {
  for (const result of [response({detail:'资源已有任务，请使用更换资源'}, {},409),
    response({success:true,magnet:link}),
    response({success:true,magnet:link,queued:true,job_id:'invalid'})]) {
    const h=createUI();h.ui.openVideoMagnetEditor({code:'qa-ed2k'});
    h.ui.videoMagnetEditor.magnet=link;
    const saving=h.ui.saveVideoMagnet();
    h.requests[0].resolve(result);await saving;
    assert.equal(h.ui.videoMagnetEditor.show,true);
    assert.equal(h.ui.videoMagnetEditor.magnet,link);
    assert.ok(h.ui.videoMagnetEditor.error);
    assert.equal(h.ui.trackedJobs.value.length,0);
    assert.equal(h.requests.length,1);
    assert.equal(h.ui.videoMagnetEditor.saving,false);
  }
});

test('confirmed replacement accepts ED2K with the existing revision guard', async () => {
  const h=createUI(); await openReplacement(h);
  Object.assign(h.ui.resourceReplacement,{magnet:link,confirmed:true});
  const saving=h.ui.saveResourceReplacement();
  assert.equal(h.requests.length,2);
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{magnet:link,confirmed:true,revision});
  h.requests[1].resolve(response({success:true,queued:true,job_id:7}));
  await flush();await h.settle({videos:[],tasks:[],total:0});await saving;
  assert.equal(h.ui.resourceReplacement.show,false);
});

test('manual save accepts ED2K Unicode names, uppercase scheme, hints and source suffixes', async () => {
  const variants = [
    link.replace('ed2k://','ED2K://').replace('sample.mp4','测试 影片 + &.mp4'),
    link.replace('|123456789|','|000123456789|').replace('|/','|h=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567|p=abc:def|s=https://example.test/a|/'),
    link+'|sources,127.0.0.1:4662|/',
    link.replace('sample.mp4','测试%20影片.mp4')+'|sources@20261016,127.0.0.1:4662|/',
    '  '+link+'  ',
  ];
  for (const value of variants) await saveManual(value);
});

test('both forms reject malformed, multi-link and encoded-control ED2K input before mutation', async () => {
  const malformed = [
    '',link.replace('a'.repeat(32),'bad'),link.replace('123456789','-1'),
    link.replace('123456789','0'),link.replace('123456789','1.5'),
    link.replace('file|','server|'),link.replace('sample.mp4',' '),link.replace('sample.mp4','%20'),
    link.slice(0,-1),link.replace('|/','|h=|/'),link.replace('|/','|unexpected|/'),
    link+'|sources,127.0.0.1:4662',link+'|sources|/',link+'|unexpected|/',
    link+'\n'+link,link+link,'\n'+link,link+'\t',
    link.replace('sample.mp4','bad\x00.mp4'),link.replace('sample.mp4','bad%0A.mp4'),
    link.replace('sample.mp4','bad%7F.mp4'),link.replace('sample.mp4','bad%C2%85.mp4'),
    link.replace('sample.mp4','ed2k%3A%2F%2Fsecond.mp4'),
    link.replace('sample.mp4','magnet%3Asecond.mp4'),
    link.replace('sample.mp4','x'.repeat(4096)),
  ];
  for (const value of malformed) {
    const h=createUI();h.ui.openVideoMagnetEditor({code:'qa-ed2k'});
    h.ui.videoMagnetEditor.magnet=value;await h.ui.saveVideoMagnet();
    assert.equal(h.requests.length,0,JSON.stringify(value));
    assert.equal(h.ui.videoMagnetEditor.show,true);
    assert.match(h.ui.videoMagnetEditor.error,/Magnet.*ed2k/);
    await openReplacement(h);
    Object.assign(h.ui.resourceReplacement,{magnet:value,confirmed:true});
    await h.ui.saveResourceReplacement();
    assert.equal(h.requests.length,1,JSON.stringify(value));
    assert.equal(h.ui.resourceReplacement.context.revision,revision);
    assert.match(h.ui.resourceReplacement.error,/Magnet.*ed2k/);
  }
});

test('ED2K replacement still requires explicit confirmation and preserves conflict state', async () => {
  const h=createUI();await openReplacement(h);
  h.ui.resourceReplacement.magnet=link;
  await h.ui.saveResourceReplacement();assert.equal(h.requests.length,1);
  h.ui.resourceReplacement.confirmed=true;
  const saving=h.ui.saveResourceReplacement();
  h.requests[1].resolve(response({detail:'资源已变化，请重新打开'}, {},409));await saving;
  assert.equal(h.requests.length,2);
  assert.equal(h.ui.resourceReplacement.magnet,link);
  assert.equal(h.ui.resourceReplacement.confirmed,true);
  assert.equal(h.ui.resourceReplacement.show,true);
  assert.match(h.ui.resourceReplacement.error,/资源已变化/);
});

test('Magnet BTIH variants remain saveable while malformed and multiple magnets are rejected', async () => {
  const magnet='magnet:?xt=urn:btih:'+'B'.repeat(40);
  for (const value of [magnet,'MAGNET:?dn=sample&XT=urn:btih:'+'a'.repeat(32)]) await saveManual(value);
  for (const value of ['magnet:?xt=urn:btih:bad',magnet+magnet,magnet+'%0A']) {
    const h=createUI();h.ui.openVideoMagnetEditor({code:'qa-ed2k'});
    h.ui.videoMagnetEditor.magnet=value;await h.ui.saveVideoMagnet();
    assert.equal(h.requests.length,0);
  }
});

test('resource dialogs explain automatic manual transfer and retain replacement confirmation guidance', () => {
  const html=fs.readFileSync('app/templates/index.html','utf8');
  for (const id of ['video-manual-magnet','resource-replacement-magnet']) {
    assert.match(html,new RegExp('<label[^>]*for="'+id+'"[^>]*>[^<]*Magnet / ed2k'));
    assert.match(html,new RegExp('<textarea[^>]*id="'+id+'"[^>]*placeholder="[^"]*ed2k://\\|file\\|'));
  }
  assert.match(html,/<p id="video-manual-magnet-help"[^>]*>[^<]*保存后自动排队转存/);
  assert.match(html,/正在排队…' : '保存并转存/);
  assert.doesNotMatch(html,/仅保存资源链接/);
  assert.match(html,/<p id="resource-replacement-help"[^>]*>[^<]*每次填写一条 Magnet（BTIH）或 ed2k/);
  assert.match(html,/确认原资源链接有误，保留旧文件，并将新资源排队转存/);
});
