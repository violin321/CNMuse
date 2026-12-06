const test = require('node:test');
const assert = require('node:assert/strict');
const { key, decisions, formatSize, parentDirLabel, shortBlockTag, sortBySizeDesc } = require('../app/static/group-review.js');

test('only explicit eligible assignments use the revision for that target and generation', () => {
  const rows = [0, 7, 8].map(resource_id => ({id: 1, resource_id, source_code:'origin', options:[
    {code:'A', revision:'revA', reason:'已入库'}, {code:'B', revision:'revB', reason:''}]}));
  const picks = {[key(rows[0])]:'A', [key(rows[1])]:'B'};
  assert.deepEqual(decisions(rows, picks), [{source_code:'origin', resource_id:7, candidate_id:1, target_code:'B', revision:'revB'}]);
});

test('group review helpers format size, dedupe parent dir, compact block tags, and sort largest first', () => {
  assert.equal(formatSize(1536 * 1024 * 1024), '1.50 GB');
  assert.equal(parentDirLabel('圣诞特辑/movie.mp4', 'movie.mp4'), '圣诞特辑');
  assert.equal(parentDirLabel('movie.mp4', 'movie.mp4'), '');
  assert.equal(shortBlockTag('目标影片已经入库 Emby，不能覆盖已有媒体'), '已入库');
  assert.equal(shortBlockTag(''), '');
  assert.deepEqual(
    sortBySizeDesc([{id: 1, size: 100}, {id: 2, size: 500}, {id: 3, size: 300}]).map(r => r.id),
    [2, 3, 1]
  );
});
