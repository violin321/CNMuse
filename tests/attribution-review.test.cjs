const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const {
  candidateKey,
  suggestedIgnoreKeys,
  buildGroupDecisions,
  formatSize,
  activeTabs,
  coverProxyUrl,
  sortCandidatesBySize,
  largestMainKey,
  nextQueueCode,
} = require('../app/static/attribution-review.js');

const root = path.resolve(__dirname, '..');
const indexHtml = fs.readFileSync(path.join(root, 'app/templates/index.html'), 'utf8');
const workbenchJs = fs.readFileSync(path.join(root, 'app/static/workbench.js'), 'utf8');

test('suggestedIgnoreKeys only picks explicitly suggested candidates', () => {
  const rows = [
    { source_code: 'TX-1', resource_id: 0, id: 1, suggested_ignore: true },
    { source_code: 'TX-1', resource_id: 0, id: 2, suggested_ignore: false },
    { source_code: 'TX-1', resource_id: 3, id: 9, suggested_ignore: true },
  ];
  assert.deepEqual(suggestedIgnoreKeys(rows), [
    candidateKey(rows[0]),
    candidateKey(rows[2]),
  ]);
});

test('buildGroupDecisions ignores blocked options and preserves exact revisions', () => {
  const rows = [
    {
      source_code: 'TX-1', resource_id: 0, id: 10,
      target_options: [
        { code: 'TX-1', revision: 'a'.repeat(64), reason: '' },
        { code: 'TX-2', revision: 'b'.repeat(64), reason: '目标已入库' },
      ],
    },
    {
      source_code: 'TX-1', resource_id: 0, id: 11,
      target_options: [{ code: 'TX-2', revision: 'c'.repeat(64), reason: '' }],
    },
  ];
  const choices = {
    [candidateKey(rows[0])]: 'TX-2', // blocked option must be excluded
    [candidateKey(rows[1])]: 'TX-2', // valid option included
  };
  assert.deepEqual(buildGroupDecisions(rows, choices), [{
    source_code: 'TX-1',
    resource_id: 0,
    candidate_id: 11,
    target_code: 'TX-2',
    revision: 'c'.repeat(64),
  }]);
});

test('activeTabs reflects only active attribution sections with accurate counts', () => {
  const ws = {
    counts: { supplement_review: 1, supplement_publish: 2, publication_review: 0 },
    sections: {
      collection_review: { active: false, candidates: [] },
      shared_and_leftovers: { active: true, candidates: [{ id: 1 }, { id: 2 }] },
      supplement: { active: true },
    },
  };
  assert.deepEqual(activeTabs(ws), [
    { id: 'shared_and_leftovers', label: '共享与剩余候选', count: 2 },
    { id: 'supplement', label: '补充资源与发布', count: 3 },
  ]);
});

test('formatSize formats bytes into readable GB/MB/KB labels', () => {
  assert.equal(formatSize(0), '');
  assert.equal(formatSize(2 * 1024 ** 3), '2.00 GB');
  assert.equal(formatSize(250 * 1024 ** 2), '250 MB');
});

test('attribution-review component is cache-busted in index.html and surfaced in workbench', () => {
  assert.match(indexHtml, /\/static\/attribution-review\.js\?v=\{\{ASSET_VERSION\}\}/);
  assert.match(indexHtml, /<attribution-review/);
  assert.match(workbenchJs, /统一审核文件归属/);
});

test('sortCandidatesBySize orders largest first and largestMainKey skips suggested ignores', () => {
  const rows = [
    { path: 'trailer.mp4', size: 2_500_000_000, suggested_ignore: true },
    { path: 'small.mp4', size: 120_000_000, suggested_ignore: false },
    { path: 'main.mp4', size: 1_800_000_000, suggested_ignore: false },
  ];
  const sorted = sortCandidatesBySize(rows);
  assert.deepEqual(sorted.map(r => r.path), ['trailer.mp4', 'main.mp4', 'small.mp4']);
  assert.equal(largestMainKey(sorted, r => r.path), 'main.mp4');
  assert.equal(largestMainKey([rows[2]], r => r.path), '');
});

test('coverProxyUrl and nextQueueCode support cover preview and continuous review queue', () => {
  assert.equal(coverProxyUrl(''), '');
  assert.equal(coverProxyUrl('https://img.example/a.jpg', 'card'), '/api/image-proxy?url=https%3A%2F%2Fimg.example%2Fa.jpg&size=card');
  assert.equal(nextQueueCode(['A', 'B', 'C'], 'A'), 'B');
  assert.equal(nextQueueCode(['A', 'B', 'C'], 'C'), 'B');
  assert.equal(nextQueueCode(['A'], 'A'), '');
});
