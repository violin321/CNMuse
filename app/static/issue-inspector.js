/* Unified Issue & Probe Evidence Inspector for Workbench detail panel (Phase 3). */
(function (root) {
  'use strict';

  const ISSUE_STAGES = new Set([
    'metadata_conflict',
    'mdc_failed',
    'manual_review',
    'transfer_failed',
    'job_failed',
    'publication_review',
    'transfer_uncertain',
    'ngi_uncertain',
  ]);

  const NGI_STATE_LABELS = {
    reserved: '已占位准备',
    planned: '已生成计划',
    submitting: '提交中',
    queued: 'NGi 队列排队中',
    verifying: '核验输出中',
    uncertain: '提交结果不明（保留占位）',
    blocked: '已阻断待核查',
    verified: '已核验完成',
  };

  const ACTION_META = {
    resources: { label: '核查历史补充批次', action: 'resources' },
    archive: { label: '归档合集', action: 'archive' },
    attribution: { label: '打开统一归属审核', action: 'attribution' },
    jobs: { label: '查看后台任务与日志', action: 'jobs' },
    status: { label: '核对后人工校正状态', action: 'status' },
    preview: { label: '预览原资源信息', action: 'preview' },
  };

  function ngiStateLabel(state) {
    return NGI_STATE_LABELS[state] || state || '未知';
  }

  function recommendedActionMeta(video) {
    if (!video?.recommended_action) return null;
    return ACTION_META[video.recommended_action] || null;
  }

  function shouldShowInspector(video, ngiPublication, stagingProbe) {
    if (!video) return false;
    return ISSUE_STAGES.has(video.stage) || Boolean(ngiPublication) || Boolean(stagingProbe);
  }

  function probeSummaryText(probe) {
    if (!probe || !probe.last_probed_at) return '';
    const readable = probe.dir_readable ? '目录可读' : '目录不可读/异常';
    const count = Number(probe.candidate_count || 0);
    const empty = Number(probe.consecutive_empty || 0);
    let text = `${readable} · 合格主视频 ${count} 个`;
    if (empty > 0) text += ` · 连续空目录 ${empty} 次`;
    return text;
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      ISSUE_STAGES,
      ngiStateLabel,
      recommendedActionMeta,
      shouldShowInspector,
      probeSummaryText,
    };
  }
  if (!root.Vue) return;

  const { computed } = root.Vue;

  root.CNMuseIssueInspector = {
    props: {
      video: Object,
      ngiPublication: Object,
      stagingProbe: Object,
      jobs: { type: Array, default: () => [] },
      suppressAction: { type: Boolean, default: false },
    },
    emits: ['action'],
    setup(props) {
      const visible = computed(() =>
        shouldShowInspector(props.video, props.ngiPublication, props.stagingProbe)
      );
      const recAction = computed(() => recommendedActionMeta(props.video));
      const latestFailedJob = computed(() =>
        (props.jobs || []).find(j => j && j.status === 'failed') || null
      );
      const formatTime = value => (value ? String(value).replace('T', ' ').slice(0, 16) : '尚无记录');
      return {
        visible,
        recAction,
        latestFailedJob,
        ngiStateLabel,
        probeSummaryText,
        formatTime,
      };
    },
    template: `
<section v-if="visible" class="intake-inspector" aria-label="异常与探测证据">
  <header class="intake-inspector-head">
    <h4>核查证据面板</h4>
    <span v-if="video.manual_reason_label" class="intake-inspector-tag">{{ video.manual_reason_label }}</span>
  </header>

  <div v-if="ngiPublication" class="intake-inspector-card">
    <div class="intake-inspector-row">
      <strong>NGi 原生发布</strong>
      <span class="intake-inspector-state" :class="{ warn: ['uncertain', 'blocked'].includes(ngiPublication.state) }">
        {{ ngiStateLabel(ngiPublication.state) }}
      </span>
    </div>
    <p v-if="ngiPublication.job_id" class="intake-inspector-meta">任务 ID：<code>{{ ngiPublication.job_id }}</code></p>
    <p v-if="ngiPublication.error" class="intake-error-text">错误码：{{ ngiPublication.error }}</p>
    <p class="intake-inspector-meta">更新时间：{{ formatTime(ngiPublication.updated_at) }}</p>
  </div>

  <div v-if="stagingProbe" class="intake-inspector-card">
    <div class="intake-inspector-row">
      <strong>CD2 落盘探测</strong>
      <span class="intake-inspector-state">{{ stagingProbe.probe_status }}</span>
    </div>
    <p class="intake-inspector-meta">{{ probeSummaryText(stagingProbe) }}</p>
    <p class="intake-inspector-meta">最近探测：{{ formatTime(stagingProbe.last_probed_at) }}<template v-if="stagingProbe.next_probe_at"> · 下次复查：{{ formatTime(stagingProbe.next_probe_at) }}</template></p>
    <p v-if="stagingProbe.probe_error" class="intake-error-text">{{ stagingProbe.probe_error }}</p>
  </div>

  <div v-if="latestFailedJob" class="intake-inspector-card">
    <div class="intake-inspector-row">
      <strong>最近失败任务 #{{ latestFailedJob.id }}</strong>
      <code>{{ latestFailedJob.job_type }}</code>
    </div>
    <p v-if="latestFailedJob.error_message" class="intake-error-text">{{ latestFailedJob.error_message }}</p>
  </div>

  <div v-if="recAction && !suppressAction" class="intake-inspector-actions">
    <button type="button" class="cn-control intake-button intake-primary" @click="$emit('action', recAction.action)">
      建议下一步：{{ recAction.label }}
    </button>
  </div>
</section>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
