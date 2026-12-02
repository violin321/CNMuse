const test = require('node:test');
const assert = require('node:assert/strict');
const { key, decisions } = require('../app/static/group-review.js');

test('only explicit eligible assignments use the revision for that target and generation', () => {
  const rows = [0, 7, 8].map(resource_id => ({id: 1, resource_id, source_code:'origin', options:[
    {code:'A', revision:'revA', reason:'已入库'}, {code:'B', revision:'revB', reason:''}]}));
  const picks = {[key(rows[0])]:'A', [key(rows[1])]:'B'};
  assert.deepEqual(decisions(rows, picks), [{source_code:'origin', resource_id:7, candidate_id:1, target_code:'B', revision:'revB'}]);
});
