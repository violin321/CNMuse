const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const {
  ngiStateLabel,
  recommendedActionMeta,
  shouldShowInspector,
  probeSummaryText,
} = require('../app/static/issue-inspector.js');

const root = path.resolve(__dirname, '..');
const indexHtml = fs.readFileSync(path.join(root, 'app/templates/index.html'), 'utf8');
const workbenchJs = fs.readFileSync(path.join(root, 'app/static/workbench.js'), 'utf8');

test('shouldShowInspector reveals evidence for issues, NGi states, and staging probes', () => {
  assert.equal(shouldShowInspector({ stage: 'complete' }, null, null), false);
  assert.equal(shouldShowInspector({ stage: 'ngi_uncertain' }, null, null), true);
  assert.equal(shouldShowInspector({ stage: 'manual_review' }, null, null), true);
  assert.equal(shouldShowInspector({ stage: 'awaiting_file' }, null, { last_probed_at: '2026-12-06T12:00:00' }), true);
  assert.equal(shouldShowInspector({ stage: 'ngi_processing' }, { state: 'queued' }, null), true);
});

test('probeSummaryText formats directory readability, candidate count, and empty streak', () => {
  assert.equal(probeSummaryText(null), '');
  assert.equal(
    probeSummaryText({ last_probed_at: '2026-12-06T12:00:00', dir_readable: 1, candidate_count: 0, consecutive_empty: 4 }),
    '目录可读 · 合格主视频 0 个 · 连续空目录 4 次'
  );
  assert.equal(
    probeSummaryText({ last_probed_at: '2026-12-06T12:00:00', dir_readable: 0, candidate_count: 0, consecutive_empty: 0 }),
    '目录不可读/异常 · 合格主视频 0 个'
  );
});

test('ngiStateLabel and recommendedActionMeta map known values cleanly', () => {
  assert.equal(ngiStateLabel('uncertain'), '提交结果不明（保留占位）');
  assert.equal(ngiStateLabel('blocked'), '已阻断待核查');
  assert.deepEqual(recommendedActionMeta({ recommended_action: 'archive' }), {
    label: '归档合集',
    action: 'archive',
  });
  assert.equal(recommendedActionMeta({ recommended_action: null }), null);
});

test('issue-inspector script is cache-busted in index.html and mounted in workbench detail', () => {
  assert.match(indexHtml, /\/static\/issue-inspector\.js\?v=\{\{ASSET_VERSION\}\}/);
  assert.match(workbenchJs, /<issue-inspector/);
});
