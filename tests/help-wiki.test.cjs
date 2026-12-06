const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { WIKI_TOPICS, filterWikiTopics } = require('../app/static/help-wiki.js');

const root = path.resolve(__dirname, '..');
const indexHtml = fs.readFileSync(path.join(root, 'app/templates/index.html'), 'utf8');
const workbenchJs = fs.readFileSync(path.join(root, 'app/static/workbench.js'), 'utf8');

test('help wiki covers all 6 core topics and every referenced GIF asset exists', () => {
  assert.deepEqual(
    WIKI_TOPICS.map(t => t.id),
    ['quickstart', 'attribution', 'shared', 'conflicts', 'modules', 'settings']
  );
  for (const topic of WIKI_TOPICS) {
    assert.ok(topic.cards.length >= 2, topic.id);
    if (topic.gif) {
      assert.ok(topic.gif.src.startsWith('/static/wiki/'), topic.gif.src);
      const diskPath = path.join(root, 'app', topic.gif.src.slice(1));
      assert.ok(fs.existsSync(diskPath), `missing gif asset: ${diskPath}`);
      assert.ok(fs.statSync(diskPath).size > 10_000, `gif too small: ${diskPath}`);
    }
  }
});

test('filterWikiTopics matches metadata conflicts, duplicate entries, and settings keywords', () => {
  const conflicts = filterWikiTopics('元数据冲突');
  assert.ok(conflicts.some(t => t.id === 'conflicts'));
  const dup = filterWikiTopics('一片双号');
  assert.ok(dup.some(t => t.id === 'shared'));
  const cd2 = filterWikiTopics('cd2_staging_folder');
  assert.ok(cd2.some(t => t.id === 'settings'));
  assert.equal(filterWikiTopics('肯定不存在的随机关键字xyz999').length, 0);
});

test('help-wiki script and docs/wiki handbook are wired and cache-busted', () => {
  assert.match(indexHtml, /\/static\/help-wiki\.js\?v=\{\{ASSET_VERSION\}\}/);
  assert.match(indexHtml, /<help-wiki/);
  assert.match(indexHtml, /openHelpWiki\(\)/);
  assert.match(workbenchJs, /topic:\s*'conflicts'/);
  for (const doc of [
    'docs/wiki/README.md',
    'docs/wiki/01-overview-and-architecture.md',
    'docs/wiki/02-workbench-and-review.md',
    'docs/wiki/03-metadata-conflict-and-troubleshooting.md',
    'docs/wiki/04-actors-library-and-tasks.md',
    'docs/wiki/05-settings-reference.md',
  ]) {
    assert.ok(fs.existsSync(path.join(root, doc)), `missing doc: ${doc}`);
  }
});
