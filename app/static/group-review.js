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
  function formatSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(0) + ' MB';
    return (n / 1024).toFixed(0) + ' KB';
  }
  function parentDirLabel(path, name) {
    const p = String(path || '').trim();
    const n = String(name || '').trim();
    if (!p || p === n) return '';
    const idx = p.lastIndexOf('/');
    if (idx <= 0) return '';
    return p.slice(0, idx);
  }
  function shortBlockTag(reason) {
    const text = String(reason || '').trim();
    if (!text) return '';
    if (text.includes('Emby') || text.includes('入库')) return '已入库';
    if (text.includes('已分配') || text.includes('归属')) return '已分配';
    if (text.includes('冲突')) return '有冲突';
    if (text.includes('排队') || text.includes('处理中') || text.includes('发布')) return '处理中';
    if (text.includes('合集')) return '合集';
    return '不可选';
  }
  function coverUrl(url, size = 'card') {
    if (!url) return '';
    return '/api/image-proxy?url=' + encodeURIComponent(String(url)) + '&size=' + encodeURIComponent(size);
  }
  function sortBySizeDesc(rows) {
    if (!Array.isArray(rows)) return [];
    return rows
      .map((row, idx) => ({row, idx, size: Number(row?.size || 0)}))
      .sort((a, b) => (b.size - a.size) || (a.idx - b.idx))
      .map(entry => entry.row);
  }
  if (typeof module !== 'undefined') module.exports = {key, decisions, formatSize, parentDirLabel, shortBlockTag, sortBySizeDesc};
  if (!root.Vue) return;
  const {ref, reactive, computed, onMounted, watch} = root.Vue;
  root.CNMuseGroupReview = {
    props: {code: String, sourceReads: Object}, emits: ['saving', 'selected'],
    setup(props, {emit}) {
      const data = ref({works: [], candidates: []}), choices = ref({});
      const loading = ref(false), saving = ref(false), error = ref(''), results = ref([]), preview = ref('');
      const failedCovers = reactive({}), zoomCover = ref('');
      const markCoverFailed = url => { if (url) failedCovers[url] = true; };
      const missing = row => {
        const paths = props.sourceReads?.[JSON.stringify([row.source_code, row.resource_id || 0])]?.scanned_candidate_paths;
        return Array.isArray(paths) && !paths.includes(row.candidate_path);
      };
      const sortedCandidates = computed(() => sortBySizeDesc(data.value.candidates || []));
      const worksByCode = computed(() => Object.fromEntries((data.value.works || []).map(w => [w.code, w])));
      const workActor = code => worksByCode.value[code]?.actor_name || '';
      const pending = computed(() => decisions((data.value.candidates || []).filter(row => !missing(row)), choices.value));
      watch(() => results.value.length ? 0 : pending.value.length, count => emit('selected', count));
      const endpoint = '/api/videos/' + encodeURIComponent(props.code) + '/shared-resource/group';
      let request;
      async function load() {
        loading.value = true; error.value = ''; choices.value = {}; results.value = []; preview.value = ''; zoomCover.value = ''; request = null;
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
      return {data, sortedCandidates, choices, loading, saving, error, results, preview, pending,
        failedCovers, zoomCover, markCoverFailed, workActor,
        key, resultFor, previewUrl, missing, formatSize, parentDirLabel, shortBlockTag, coverUrl, load, save};
    },
    template: `<section class="intake-group-review" aria-label="集中审核归属">
      <section class="group-review-scroll">
        <p v-if="loading" class="gr-status" role="status">正在读取审核记录…</p>
        <p v-if="data.warning" class="attribution-alert" role="status">{{data.warning}}</p>

        <div v-if="data.works.length" class="gr-works-block">
          <div class="gr-section-label"><span>同磁链关联作品</span><b>{{data.works.length}} 部</b></div>
          <div class="gr-works-grid">
            <div v-for="work in data.works" :key="work.code" class="gr-work-card" :class="{'is-emby': work.in_emby}">
              <button v-if="work.cover_url && !failedCovers[work.cover_url]" type="button" class="gr-work-cover" @click="zoomCover = coverUrl(work.cover_url, 'original')" :aria-label="'放大查看 ' + work.code + ' 封面'" title="点击放大封面">
                <img :src="coverUrl(work.cover_url, 'avatar')" alt="" loading="lazy" @error="markCoverFailed(work.cover_url)">
              </button>
              <span v-else class="gr-work-cover-empty" aria-hidden="true"><i class="ph ph-film-strip"></i></span>
              <div class="gr-work-info">
                <div class="gr-work-top">
                  <b class="gr-work-code">{{work.code}}</b>
                  <span v-if="work.in_emby" class="gr-work-tag emby">已入库</span>
                  <span v-else class="gr-work-tag pending">待分配</span>
                </div>
                <span v-if="work.actor_name" class="gr-work-actor">{{work.actor_name}}</span>
                <span class="gr-work-title" :title="work.title">{{work.title}}</span>
              </div>
            </div>
          </div>
        </div>

        <p v-if="!loading && !error && !sortedCandidates.length" class="gr-status">暂无已记录的暂存候选</p>

        <div v-if="sortedCandidates.length" class="gr-candidates-block">
          <div class="gr-section-label"><span>暂存候选文件</span><b>{{sortedCandidates.length}} 个 · 按体积排序</b></div>
          <article v-for="row in sortedCandidates" :key="key(row)" class="gr-card" :class="{'is-assigned': !!choices[key(row)], 'is-missing': missing(row)}">
            <div class="gr-card-head">
              <div class="gr-card-title-wrap">
                <strong class="gr-card-title">{{row.name || row.candidate_path}}</strong>
                <div class="gr-card-meta">
                  <span v-if="row.size" class="attribution-size-pill">{{formatSize(row.size)}}</span>
                  <span class="gr-meta-text">来源 {{row.source_code}}</span>
                  <span v-if="parentDirLabel(row.candidate_path, row.name)" class="gr-meta-path" :title="row.candidate_path">{{parentDirLabel(row.candidate_path, row.name)}}</span>
                  <span v-if="row.assigned_code" class="gr-assigned-badge">已分配 → {{row.assigned_code}}</span>
                </div>
              </div>
              <button type="button" class="cn-control intake-button gr-preview-btn" @click="preview=preview===key(row)?'':key(row)">
                <i :class="preview===key(row) ? 'ph ph-eye-slash' : 'ph ph-play-circle'" aria-hidden="true"></i>
                <span>{{preview===key(row)?'收起预览':'预览'}}</span>
              </button>
            </div>

            <p v-if="missing(row)" class="attribution-alert" role="status">本次暂存目录未读到该文件，无法分配。</p>

            <fieldset class="group-review-choice" :disabled="saving || results.length>0 || missing(row)">
              <legend class="sr-only">{{row.name || row.candidate_path}} 归属</legend>
              <label class="gr-chip" :class="{'is-selected': !choices[key(row)]}">
                <input type="radio" :name="key(row)" :checked="!choices[key(row)]" @change="delete choices[key(row)]">
                <span>保留待审</span>
              </label>
              <label v-for="o in row.options" :key="o.code" class="gr-chip" :class="{'is-selected': choices[key(row)] === o.code, 'is-disabled': !!o.reason}" :title="o.reason || (o.code + (workActor(o.code) ? ' · ' + workActor(o.code) : ''))">
                <input type="radio" :name="key(row)" v-model="choices[key(row)]" :value="o.code" :disabled="!!o.reason">
                <span class="gr-chip-code">{{o.code}}</span>
                <span v-if="workActor(o.code)" class="gr-chip-actor">{{workActor(o.code)}}</span>
                <span v-if="o.reason" class="gr-chip-reason">{{shortBlockTag(o.reason)}}</span>
              </label>
            </fieldset>

            <div v-if="preview===key(row)" class="gr-video-wrap">
              <video :src="previewUrl(row)" controls playsinline preload="metadata"></video>
            </div>

            <p v-if="resultFor(row)" class="gr-result" :class="{'is-ok': resultFor(row).saved}" role="status">
              <b>{{resultFor(row).target_code}}</b> · {{resultFor(row).saved?'已保存归属':resultFor(row).reason}}
            </p>
          </article>
        </div>
      </section>

      <div v-if="zoomCover" class="attribution-cover-lightbox" role="dialog" aria-label="作品封面大图" @click="zoomCover = ''">
        <img :src="zoomCover" alt="" @click.stop>
        <button type="button" class="cn-control intake-button attribution-cover-close" @click="zoomCover = ''">关闭大图</button>
      </div>

      <footer class="gr-footer">
        <div class="gr-footer-status">
          <p v-if="error" class="attribution-alert" role="alert">{{error}}</p>
          <p v-else-if="results.length" aria-live="polite">已保存 <b>{{results.filter(r=>r.saved).length}}</b> 项，失败 <b>{{results.filter(r=>!r.saved).length}}</b> 项</p>
          <p v-else role="status">已选 <b>{{pending.length}}</b> 项 · 未选 {{sortedCandidates.length - pending.length}} 项保留待审</p>
        </div>
        <div class="gr-footer-actions">
          <button v-if="results.length || error" class="intake-button cn-control" :disabled="saving || loading" @click="load">刷新后重选</button>
          <button v-if="!results.length" class="intake-button intake-primary cn-control" :disabled="saving || loading || !pending.length" @click="save">{{saving?'正在保存…':'确认保存归属'}}</button>
        </div>
      </footer>
    </section>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
