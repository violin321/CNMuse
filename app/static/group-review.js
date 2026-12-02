/* Attribution only. Publication continues through the existing guarded flow. */
(function (root) {
  'use strict';
  const key = row => JSON.stringify([row.source_code, row.resource_id || 0, row.id]);
  function decisions(rows, choices) {
    return rows.flatMap(row => {
      const target = row.options.find(option => option.code === choices[key(row)] && !option.reason);
      return target ? [{source_code: row.source_code, resource_id: row.resource_id || 0,
        candidate_id: row.id, target_code: target.code, revision: target.revision}] : [];
    });
  }
  if (typeof module !== 'undefined') module.exports = {key, decisions};
  if (!root.Vue) return;
  const {ref, computed, onMounted, watch} = root.Vue;
  root.CNMuseGroupReview = {
    props: {code: String, sourceReads: Object}, emits: ['saving', 'selected'],
    setup(props, {emit}) {
      const data = ref({works: [], candidates: []}), choices = ref({});
      const loading = ref(false), saving = ref(false), error = ref(''), results = ref([]), preview = ref('');
      const missing = row => {
        const paths = props.sourceReads?.[JSON.stringify([row.source_code, row.resource_id || 0])]?.scanned_candidate_paths;
        return Array.isArray(paths) && !paths.includes(row.candidate_path);
      };
      const pending = computed(() => decisions(data.value.candidates.filter(row => !missing(row)), choices.value));
      watch(() => results.value.length ? 0 : pending.value.length, count => emit('selected', count));
      const endpoint = '/api/videos/' + encodeURIComponent(props.code) + '/shared-resource/group';
      let request;
      async function load() {
        loading.value = true; error.value = ''; choices.value = {}; results.value = []; preview.value = ''; request = null;
        data.value = {works: [], candidates: []};
        try {
          const response = await fetch(endpoint, {cache:'no-store'}), body = await response.json();
          if (!response.ok) throw new Error(body.detail || '读取失败');
          data.value = body;
        } catch (e) { error.value = e.message; }
        finally { loading.value = false; }
      }
      async function save() {
        if (saving.value || !pending.value.length || results.value.length) return;
        saving.value = true; emit('saving', true); error.value = '';
        const selected = JSON.stringify(pending.value);
        if (!request || request.selected !== selected) request = {selected,
          id: Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2,'0')).join('')};
        try {
          const response = await fetch(endpoint, {method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({request_id:request.id, decisions:pending.value})});
          const body = await response.json();
          if (!Array.isArray(body.results)) throw new Error(typeof body.detail==='string' ? body.detail : '无法确认提交结果，请重试');
          results.value = body.results;
        } catch (e) { error.value = e.message; }
        finally { saving.value = false; emit('saving', false); }
      }
      const resultFor = row => results.value.find(r => r.source_code===row.source_code && r.resource_id===(row.resource_id || 0) && r.candidate_id===row.id);
      const previewUrl = row => '/api/videos/' + encodeURIComponent(row.source_code) + '/collection-leftovers/preview?'
        + new URLSearchParams({path:row.candidate_path, resource_id:row.resource_id || 0});
      onMounted(load);
      return {data, choices, loading, saving, error, results, preview, pending, key, resultFor, previewUrl, missing, load, save};
    },
    template: `<section class="intake-group-review" aria-label="集中审核归属">
      <section class="group-review-scroll">
        <p v-if="loading" role="status">正在读取审核记录…</p><p v-if="data.warning">{{data.warning}}</p>
        <p v-for="work in data.works" :key="work.code"><b>{{work.code}}</b> · {{work.title}} <small>{{work.actor_name}}</small></p>
        <p v-if="!loading && !error && !data.candidates.length">暂无已记录的暂存候选</p>
        <article v-for="row in data.candidates" :key="key(row)">
          <strong>{{row.name || row.candidate_path}}</strong><small>来源 {{row.source_code}} · {{row.candidate_path}}</small>
          <small v-if="row.assigned_code">已分配给 {{row.assigned_code}}</small>
          <small v-if="missing(row)" role="status">本次暂存目录未读到该文件，无法分配。</small>
          <fieldset class="group-review-choice" :disabled="saving || results.length>0 || missing(row)">
            <legend>{{row.name || row.candidate_path}} 归属</legend>
            <label><input type="radio" :name="key(row)" :checked="!choices[key(row)]" @change="delete choices[key(row)]">保留待审</label>
            <label v-for="o in row.options" :key="o.code"><input type="radio" :name="key(row)" v-model="choices[key(row)]" :value="o.code" :disabled="!!o.reason"><span>{{o.code}}{{o.reason ? ' · '+o.reason : ''}}</span></label>
          </fieldset>
          <button class="intake-button" @click="preview=preview===key(row)?'':key(row)">{{preview===key(row)?'收起预览':'预览'}}</button>
          <video v-if="preview===key(row)" :src="previewUrl(row)" controls playsinline preload="metadata"></video>
          <p v-if="resultFor(row)" role="status"><b>{{resultFor(row).target_code}}</b> · {{resultFor(row).saved?'已保存归属':resultFor(row).reason}}</p>
        </article>
      </section>
      <footer><p v-if="error" role="alert">{{error}}</p><p aria-live="polite" v-if="results.length">已保存 {{results.filter(r=>r.saved).length}} 项，失败 {{results.filter(r=>!r.saved).length}} 项</p>
        <p v-else role="status">已选 {{pending.length}} 项 · 未选 {{data.candidates.length-pending.length}} 项保留待审</p>
        <button v-if="results.length || error" class="intake-button cn-control" :disabled="saving || loading" @click="load">刷新后重选</button>
        <button v-if="!results.length" class="intake-button intake-primary cn-control" :disabled="saving || loading || !pending.length" @click="save">{{saving?'正在保存…':'确认保存归属'}}</button></footer>
    </section>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
