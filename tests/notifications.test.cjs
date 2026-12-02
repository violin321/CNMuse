const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createUI, response, flush} = require('./helpers/ui_harness.cjs');
const snapshot = (extra = {}) => ({success: true, items: [{id: 2,title: '中性消息',read_at: null}],
  unread_count: 2, latest_id: 2, total: 2, total_count: 2, read_count: 0, has_more: false, ...extra});

test('notification requests are deduplicated and stale filtered results cannot overwrite the current view', async () => {
  const h = createUI();
  const initial = h.ui.fetchNotifications();
  h.ui.fetchNotifications();
  assert.equal(h.requests.length, 1);
  h.ui.notifications.level = 'error';
  const filtered = h.ui.filterNotifications();
  assert.match(h.requests[1].url, /level=error/);
  h.requests[1].resolve(response(snapshot({items:[{id: 3,level:'error'}],latest_id:3})));
  await filtered;
  h.requests[0].resolve(response(snapshot())); await initial;
  assert.equal(h.ui.notifications.items[0].id, 3);
});

test('opening the notification center preserves unread state and failed refresh preserves messages', async () => {
  const h = createUI();
  const opened = h.ui.openNotifications(); await flush();
  h.requests[0].resolve(response(snapshot())); await opened;
  assert.equal(h.ui.notifications.unread_count, 2);
  assert.equal(h.document.body.style.overflow, 'hidden');
  const reload = h.ui.fetchNotifications(true);
  h.requests[1].resolve(response({detail:'temporary failure'}, {},503)); await reload;
  assert.equal(h.ui.notifications.items.length, 1);
  assert.equal(h.ui.notifications.unread_count, 2);
  assert.match(h.ui.notifications.error, /重试/);
  h.ui.closeNotifications();
  assert.equal(h.document.body.style.overflow, '');
});

test('read-all uses the last snapshot watermark and cannot mark a concurrently arriving message read', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const marking = h.ui.markNotificationsRead();
  h.ui.markNotificationsRead();
  assert.equal(h.requests.length,2);
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{through_id:2});
  h.requests[1].resolve(response({success:true,marked_read:2})); await flush();
  h.requests[2].resolve(response(snapshot({items:[{id:3}],latest_id:3,unread_count:1}))); await marking;
  assert.equal(h.ui.notifications.unread_count,1);
});

test('explicit single read uses its id and failed save preserves the unread marker', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const marking = h.ui.markNotificationsRead({id:2});
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{ids:[2]});
  h.requests[1].resolve(response({detail:'failed'}, {},500)); await marking;
  assert.equal(h.ui.notifications.unread_count,2);
  assert.match(h.ui.notifications.error,/保存失败/);
});

test('message targets open exact workbench context, preserve browsing filters and reject late disposed results', async () => {
  const h = createUI();
  Object.assign(h.ui.videoFilter,{actor:'other',resource_attention:'missing',emby_status:'in_emby'});
  h.ui.openNotificationTarget({video_code:'qa-notice'});
  assert.equal(h.ui.currentTab.value,'tasks');
  assert.equal(h.ui.workbenchRequest.value.code,'qa-notice');
  assert.equal(h.ui.videoFilter.resource_attention,'missing');
  assert.equal(h.ui.videoFilter.actor,'other');
  await h.settle({videos:[],total:0});
  const pending = h.ui.fetchNotifications(true); const request = h.requests.at(-1);
  await h.unmount(); request.resolve(response(snapshot())); await pending;
  assert.equal(h.ui.notifications.loaded,false);
});

test('notification polling runs while visible and resumes after returning to the page', async () => {
  const h = createUI(); await h.mount();
  assert.equal(h.pending('/api/notifications').length,1);
  await h.settle(r => r.url.startsWith('/api/notifications') ? snapshot() : {});
  await h.visible(false);
  assert.equal([...h.timers.values()].filter(t => t.delay===30000).length,0);
  await h.visible(true);
  await h.settle();
  await h.unmount();
  assert.equal(h.timers.size,0);
});

test('single delete sends its id once and keeps mutations disabled until refreshed counts and items arrive', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const deleting = h.ui.deleteNotifications('single', {id:2});
  h.ui.deleteNotifications('single', {id:2});
  h.ui.markNotificationsRead();
  assert.equal(h.requests.length,2);
  assert.equal(h.requests[1].url,'/api/notifications/delete');
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{scope:'single',id:2});
  assert.equal(h.ui.notifications.saving,true);
  h.requests[1].resolve(response({success:true,deleted_count:1})); await flush();
  assert.equal(h.ui.notifications.saving,true);
  assert.equal(h.ui.notifications.items[0].id,2);
  h.ui.deleteNotifications('single', {id:2});
  h.ui.fetchNotifications(true);
  assert.equal(h.requests.length,3);
  h.requests[2].resolve(response(snapshot({items:[{id:1}],unread_count:1,total:1,total_count:1})));
  await deleting;
  assert.equal(h.ui.notifications.saving,false);
  assert.equal(h.ui.notifications.items[0].id,1);
  assert.equal(h.ui.notifications.total_count,1);
  assert.equal(h.ui.notifications.unread_count,1);
  assert.match(h.ui.notifications.notice,/已删除 1/);
});

test('clear read spans all filters, uses the snapshot watermark, and preserves a concurrent unread notification', async () => {
  const h = createUI(); Object.assign(h.ui.notifications,{level:'error',unread_only:true});
  const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot({total:1,total_count:6,read_count:4}))); await loading;
  const deleting = h.ui.deleteNotifications('read');
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{scope:'read',through_id:2});
  h.requests[1].resolve(response({success:true,deleted_count:4})); await flush();
  assert.match(h.requests[2].url,/level=error/);
  assert.match(h.requests[2].url,/unread_only=true/);
  h.requests[2].resolve(response(snapshot({items:[{id:3}],latest_id:3,total:1,total_count:3,read_count:0,unread_count:3})));
  await deleting;
  assert.equal(h.ui.notifications.latest_id,3);
  assert.equal(h.ui.notifications.unread_count,3);
  assert.equal(h.ui.notifications.read_count,0);
});

test('clear all requires native confirmation and the captured watermark excludes later arrivals', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const confirmations = [];
  h.window.confirm = text => { confirmations.push(text); return false; };
  await h.ui.deleteNotifications('all');
  assert.equal(h.requests.length,1);
  assert.match(confirmations[0],/所有类型/);
  assert.match(confirmations[0],/包括未读/);
  h.window.confirm = () => { h.ui.notifications.latest_id = 9; return true; };
  const deleting = h.ui.deleteNotifications('all');
  assert.deepEqual(JSON.parse(h.requests[1].options.body),{scope:'all',through_id:2});
  h.requests[1].resolve(response({success:true,deleted_count:2})); await flush();
  h.requests[2].resolve(response(snapshot({items:[{id:9}],latest_id:9,total:1,total_count:1,unread_count:1})));
  await deleting;
  assert.equal(h.ui.notifications.items[0].id,9);
  assert.equal(h.ui.notifications.unread_count,1);
});

test('a deletion invalidates and aborts an in-flight poll so its old response cannot restore deleted messages', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const poll = h.ui.fetchNotifications(true);
  const deleting = h.ui.deleteNotifications('single', {id:2});
  assert.equal(h.requests[1].options.signal.aborted,true);
  h.requests[2].resolve(response({success:true,deleted_count:1})); await flush();
  h.requests[3].resolve(response(snapshot({items:[],total:0,total_count:0,unread_count:0})));
  await deleting;
  h.requests[1].resolve(response(snapshot())); await poll;
  assert.equal(h.ui.notifications.items.length,0);
  assert.equal(h.ui.notifications.total_count,0);
  assert.equal(h.ui.notifications.unread_count,0);
});

test('deleting the last item of the last page reloads the nearest valid page instead of leaving an empty page', async () => {
  const h = createUI(); h.ui.notifications.page = 2;
  const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot({items:[{id:1}],total:21,total_count:21}))); await loading;
  const deleting = h.ui.deleteNotifications('single', {id:1});
  h.requests[1].resolve(response({success:true,deleted_count:1})); await flush();
  assert.match(h.requests[2].url,/page=2/);
  h.requests[2].resolve(response(snapshot({items:[],total:20,total_count:20}))); await flush();
  assert.match(h.requests[3].url,/page=1/);
  assert.equal(h.ui.notifications.saving,true);
  h.requests[3].resolve(response(snapshot({items:[{id:20}],total:20,total_count:20})));
  await deleting;
  assert.equal(h.ui.notifications.page,1);
  assert.equal(h.ui.notifications.items[0].id,20);
  assert.equal(h.ui.notifications.saving,false);
});

test('failed delete keeps the list, counts and current page with a clear retry message', async () => {
  const h = createUI(); h.ui.notifications.page = 2;
  const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot({total:21,total_count:21}))); await loading;
  const deleting = h.ui.deleteNotifications('single', {id:2});
  h.requests[1].resolve(response({detail:'temporary failure'}, {},503)); await deleting;
  assert.equal(h.requests.length,2);
  assert.equal(h.ui.notifications.page,2);
  assert.equal(h.ui.notifications.items[0].id,2);
  assert.equal(h.ui.notifications.total_count,21);
  assert.equal(h.ui.notifications.unread_count,2);
  assert.equal(h.ui.notifications.saving,false);
  assert.match(h.ui.notifications.error,/无法确认删除结果.*列表暂时保留.*刷新核对后重试/);
});

test('successful deletion with a failed refresh explains that deletion completed and can refresh later', async () => {
  const h = createUI(); const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot())); await loading;
  const deleting = h.ui.deleteNotifications('single', {id:2});
  h.requests[1].resolve(response({success:true,deleted_count:1})); await flush();
  h.requests[2].resolve(response({detail:'offline'}, {},503)); await deleting;
  assert.equal(h.ui.notifications.saving,false);
  assert.match(h.ui.notifications.error,/删除已完成.*刷新/);
  const retry = h.ui.fetchNotifications(true);
  h.requests[3].resolve(response(snapshot({items:[],total:0,total_count:0,unread_count:0})));
  await retry;
  assert.equal(h.ui.notifications.items.length,0);
  assert.equal(h.ui.notifications.error,'');
});

test('delete guards unloaded and empty scopes and never refreshes a disposed UI after mutation', async () => {
  const h = createUI(); h.window.confirm = () => {throw new Error('must not confirm');};
  await h.ui.deleteNotifications('all');
  await h.ui.deleteNotifications('single', {id:2});
  assert.equal(h.requests.length,0);
  const loading = h.ui.fetchNotifications();
  h.requests[0].resolve(response(snapshot({items:[],total:0,total_count:0,read_count:0,unread_count:0})));
  await loading;
  await h.ui.deleteNotifications('all'); await h.ui.deleteNotifications('read');
  await h.ui.deleteNotifications('unknown'); await h.ui.deleteNotifications('single', {id:'2'});
  assert.equal(h.requests.length,1);
  const deleting = h.ui.deleteNotifications('single', {id:2});
  await h.unmount();
  h.requests[1].resolve(response({success:true,deleted_count:0})); await deleting;
  assert.equal(h.requests.length,2);
  assert.equal(h.ui.notifications.notice,'');
});


test('notification target copy matches film-first workbench routing and preserves other targets',()=>{
 const html=require('node:fs').readFileSync('app/templates/index.html','utf8');
 assert.match(html,/item\.video_code \? '去工作台处理' : item\.job_id \? '查看后台任务' : '查看运行日志'/);
 assert.ok(!html.includes('查看相关影片'));
});
