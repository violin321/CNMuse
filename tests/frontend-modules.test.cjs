/* Phase 5 frontend modularity tests: module registry, script order, cache-busting, and pure helpers. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const { MODULE_FILES, loadModulesCode } = require('./helpers/load_modules.cjs');

const rootDir = path.join(__dirname, '..');
const indexHtml = fs.readFileSync(path.join(rootDir, 'app/templates/index.html'), 'utf8');
const appJs = fs.readFileSync(path.join(rootDir, 'app/static/app.js'), 'utf8');

test('all frontend modules exist, are cache-busted, and load before app.js in index.html', () => {
  const appScriptPos = indexHtml.indexOf('/static/app.js?v={{ASSET_VERSION}}');
  assert.ok(appScriptPos > 0, 'index.html must include app.js with ASSET_VERSION');
  let lastPos = -1;
  for (const name of MODULE_FILES) {
    const filePath = path.join(rootDir, 'app/static/modules', name);
    assert.ok(fs.existsSync(filePath), `missing module ${name}`);
    const tag = `/static/modules/${name}?v={{ASSET_VERSION}}`;
    const pos = indexHtml.indexOf(tag);
    assert.ok(pos > 0, `index.html missing cache-busted script tag for ${name}`);
    assert.ok(pos < appScriptPos, `${name} must load before app.js`);
    assert.ok(pos > lastPos, `${name} must load in deterministic order`);
    lastPos = pos;
  }
});

test('all frontend modules register cleanly on globalThis.CNMuseModules', () => {
  const sandbox = { URLSearchParams };
  vm.runInNewContext(loadModulesCode(), sandbox);
  const mods = sandbox.CNMuseModules;
  assert.ok(mods && typeof mods === 'object');
  assert.equal(typeof mods.helpers, 'object');
  for (const factory of [
    'createNotificationsModule',
    'createLogsModule',
    'createTasksModule',
    'createSettingsModule',
    'createActorIdentityModule',
    'createSourceResourcesModule',
    'createSupplementPublicationModule',
    'createSharedResourcesModule',
    'createSourceSearchModule',
  ]) {
    assert.equal(typeof mods[factory], 'function', `expected factory ${factory}`);
  }
});

test('helpers module validates links, maps outcomes, and formats sizes/labels cleanly', () => {
  const sandbox = { URLSearchParams };
  vm.runInNewContext(loadModulesCode(), sandbox);
  const h = sandbox.CNMuseModules.helpers;

  assert.equal(h.isSupportedResourceLink('magnet:?xt=urn:btih:' + 'a'.repeat(40)), true);
  assert.equal(h.isSupportedResourceLink('magnet:?xt=urn:btih:bad'), false);
  assert.equal(h.isSupportedResourceLink('ed2k://|file|movie.mp4|1024|' + 'b'.repeat(32) + '|/'), true);
  assert.equal(h.isSupportedResourceLink('http://example.test/video.mp4'), false);

  assert.equal(h.formatFileSize(2 * 1024 ** 3), '2.00 GiB');
  assert.equal(h.formatFileSize(50 * 1024 ** 2), '50.0 MiB');
  assert.equal(h.formatFileSize(512), '512 B');

  assert.equal(h.transferOutcome({ transfer_outcome: 'submitted' }).type, 'success');
  assert.equal(h.transferOutcome({ transfer_outcome: 'local_protected' }).type, 'warning');
  assert.equal(h.transferOutcome({ transfer_outcome: 'remote_existing_conflict' }).type, 'error');

  assert.equal(h.jobTypeLabel('publish_supplement'), '补充内容正式发布');
  assert.equal(h.jobStatusLabel('queued', { available_at: '2026-12-06T12:00:00' }), '等待 MDC 串行发布锁');
  assert.equal(h.taskStatusLabel('superseded'), '已更换资源（旧文件保留）');
});

test('app.js size remains cleanly bounded after modular extraction', () => {
  const lineCount = appJs.split('\n').length;
  assert.ok(lineCount < 3100, `expected app.js < 3100 lines, got ${lineCount}`);
});
