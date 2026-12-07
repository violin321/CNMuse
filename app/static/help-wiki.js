/* In-app CNMuse Help Center & Visual Wiki (v1.22.3).
 *
 * Self-contained read-only guidance modal with lazy-loaded animated GIF demos,
 * instant keyword search, and context-aware topic routing (e.g. metadata_conflict).
 */
(function (root) {
  'use strict';

  const WIKI_TOPICS = [
    {
      id: 'quickstart',
      label: '快速上手',
      icon: 'ph-rocket-launch',
      summary: '了解自动入库流水线、日常 3 分钟清待办节奏与 6 条安全红线。',
      gif: {
        src: '/static/wiki/workbench-quick-flow.gif',
        caption: '动态演示：顶部待办胶囊筛选 → 行尾「审核归属」一步直达 → 封面放大核对与连续审核',
      },
      cards: [
        {
          title: '端到端自动入库流水线',
          tag: '核心原理',
          steps: [
            '1. 源站采集：定时扫描已关注艺人的新作，按订阅起始日期与黑名单过滤。',
            '2. CD2 离线暂存：先提交到独立的暂存目录（Staging），不直接污染刮削监控目录。',
            '3. 自动判定或人工审核：唯一主视频自动放行；多视频 / 共享磁链 / 合集自动转入工作台。',
            '4. 串行刮削与 NFO 核验：通过 NGi / MDC-NG 刮削，并核对输出 NFO 番号身份。',
            '5. Emby 定时对账：核验实际入库状态，闭环进入「已完成 · 已入库」。',
          ],
        },
        {
          title: '日常 3 分钟清待办',
          tag: '推荐习惯',
          steps: [
            '先看「入库工作台」顶部的胶囊待办提醒（资源待确认 / 补充审核 / 异常需处理）。',
            '直接点列表行尾动作按钮（审核归属 / 集中审核归属 / 核对来源 / 补链接）一步处理，不必绕详情抽屉。',
            '审核弹窗底部默认开启「审完自动切下一部」，可像流水线一样一口气清完当前队列。',
          ],
        },
        {
          title: '六条绝对安全红线',
          tag: '红线',
          tone: 'warn',
          steps: [
            '不要对「转存结果待核查」或「NGi 提交待核查」盲目解除保护重推，先核对远端实际状态。',
            '不要把「元数据冲突」当成已完成——即使 Emby 已有条目，也说明刮削身份不匹配。',
            '不要把同一份物理视频重复刮削给两个番号；一片双号请用「标记为重复条目」。',
            'CD2 暂存目录必须在 MDC-NG 监控目录之外，避免未审核多视频直接被刮走。',
            '人工校正状态只修改本地数据库记录，不会移动 CD2 文件也不会触发 Emby 扫描。',
            '生产环境保持单 Web Worker，CLI 任务已内置文件锁防并发写库。',
          ],
        },
      ],
    },
    {
      id: 'attribution',
      label: '审核与归属',
      icon: 'ph-files',
      summary: '多视频定稿、CD1/CD2 分段排序、合集归档、剩余候选清理与补充资源发布。',
      gif: {
        src: '/static/wiki/workbench-quick-flow.gif',
        caption: '动态演示：统一归属审核弹窗看封面大图、按体积选最大主视频并自动切换下一部',
      },
      cards: [
        {
          title: '多视频定稿（正片 / 分段 / 合集）',
          tag: '高频',
          steps: [
            '弹窗左上角展示影片封面、艺人名和发布日期，点击封面可放大查看原图。',
            '候选视频已按体积从大到小排序，最大的非疑似广告文件自动绿色标出「最大文件」。',
            '单片正片选「正片（单片）」单选 1 个文件；多集连续片段选「分段（CD1, CD2…）」并用上移/下移排好顺序。',
            '整包为多部作品大合集时选「合集归档」，会移入独立合集目录，不走普通单片刮削。',
          ],
        },
        {
          title: '剩余候选批量标记不要',
          tag: '清杂项',
          steps: [
            '主片入库后暂存区残留的预告片、试看、片头小文件会进入「剩余候选」。',
            '在统一审核弹窗切到「共享与剩余候选 → 批量标记不要」，点「勾选疑似无关」一键预选后确认。',
            '标记不要只会清掉工作台待办提醒，绝不删除 CD2 网盘原文件。',
          ],
        },
        {
          title: '补充资源审核与正式发布',
          tag: '高清/替换',
          steps: [
            '源站新增高清版或补全分段时，在「来源待核对」确认独立转存补充资源（原片不动）。',
            '落盘后进入「补充资源与发布」为文件选定角色（同作其他版本 / 分段 / 不要 / 暂缓）并完成审核。',
            '审核后直接在同一弹窗选择「保留原版追加」「替换原版（旧片归档保留）」或「与原片合并分段」，核对精确目标路径后排队发布。',
          ],
        },
      ],
    },
    {
      id: 'shared',
      label: '共享与重复条目',
      icon: 'ph-git-merge',
      summary: '多部作品共用同一磁链时如何跨作品分配，以及一片双号如何一键标记跳过。',
      gif: {
        src: '/static/wiki/group-review-duplicate.gif',
        caption: '动态演示：集中审核归属封面卡片 + 艺人名选项，以及同磁链已收录一键「标记为重复条目」',
      },
      cards: [
        {
          title: '情况 A：一个磁链打包多部不同作品（跨作品分配）',
          tag: '合集包',
          steps: [
            '点击行尾「集中审核归属」（或统一审核弹窗的「跨作品分配」）。',
            '顶部卡片并排展示同磁链所有关联作品的封面、艺人名与收录状态，点击封面可放大对照。',
            '每个视频文件下方直接给出带艺人名的归属胶囊（如 DEMO-201 · 苏晚），可先点右上角「预览」确认画面再点选。',
            '已入库的作品会自动紧凑标灰防止误覆盖；保存归属后再分别确认发布。',
          ],
        },
        {
          title: '情况 B：一片双号重复建档（一键标记为重复条目）',
          tag: 'v1.17.4 新能力',
          steps: [
            'CNMuse 刻意禁止把同一个物理视频重复刮削给两部不同番号（发布为移动操作且防止 Emby 出现重复电影）。',
            '当同磁链的另一部作品已在 Emby 收录时，详情抽屉与审核弹窗会自动出现绿色卡片「同磁链作品已收录」。',
            '确认两者为同一部片后，点击「标记为重复（已由 xxx 收录）」，立即移出待办且定时同步不再重复推送，绝不删网盘文件。',
            '如后续发现不是同一部片，展开底部「校正与维护」点击「取消重复标记」即可一键撤销。',
          ],
        },
      ],
    },
    {
      id: 'conflicts',
      label: '元数据冲突与排障',
      icon: 'ph-warning-circle',
      summary: '元数据冲突处理步骤、短番号详情页映射、NGi 证据面板、CD2 空目录退避与 520 排障。',
      gif: {
        src: '/static/wiki/metadata-conflict-troubleshoot.gif',
        caption: '动态演示：查看核查证据面板（NGi 错误码 / 失败任务 / CD2 退避）与展开「校正与维护」',
      },
      cards: [
        {
          title: '元数据冲突（metadata_conflict）标准 4 步处理',
          tag: '重点',
          tone: 'warn',
          steps: [
            '原因：MDC-NG / NGi 刮削输出的 NFO 番号或身份与本地影片不一致，系统主动阻断完成（即使 Emby 已有错刮条目也不算完成）。',
            '第 1 步：打开详情抽屉看「核查证据面板」，读懂 NGi 错误码（如 nfo_code_mismatch）与失败任务原因。',
            '第 2 步：若为短番号或非标准番号被刮错，展开底部「校正与维护」→ 点击「短番号按详情页处理」，绑定准确映射后重新刮削核验。',
            '第 3 步：若确认是磁链本身挂错了片，在「校正与维护」点「更换资源」换上正确链接。',
            '第 4 步：若已在 Emby / MDC-NG 手动修好 NFO 且核实 100% 正确，先执行一次 Emby 对账，必要时再使用「人工校正状态」。',
          ],
        },
        {
          title: 'NGi 原生处理中 vs NGi 提交待核查',
          tag: 'NGi 管道',
          steps: [
            '「NGi 原生处理中」（queued / verifying 等）：正在排队或核验输出，耐心等待即可，不要重复提交。',
            '「NGi 提交待核查」（ngi_uncertain）：提交请求超时或返回不明，系统已保留永久占位，绝不自动重放。点「查看后台任务与日志」并核对 NGi 队列后再决定下一步。',
          ],
        },
        {
          title: '待落盘核验（CD2 空目录退避）与转存结果待核查',
          tag: 'CD2 排障',
          steps: [
            '空目录连续探测 3 次后自动按 5m → 30m → 6h → 24h 阶梯退避，防止死种占满轮询；核查证据面板会直接显示空探次数与下次复查时间。',
            '如果确认死种，点「校正与维护 → 编辑资源链接 / 更换资源」；如果刚下完，点「核查已落盘文件」立即探测一次。',
            '「转存结果待核查」红线：必须先点「查看转存记录」对照 CD2 离线列表确认远端是否已接收，切勿直接解除保护重推。',
          ],
        },
        {
          title: '来源测试报错（HTTP 520 / 超时 / 代理）',
          tag: '网络',
          steps: [
            'v1.17.3 起连接测试已对齐采集器完整浏览器请求头，不再因缺 Accept 头误报 520。',
            '若仍报超时或 403/520：先检查「系统设置 → 来源地址」域名是否变化、代理是否可达，必要时配置可选的 FlareSolverr 地址。',
          ],
        },
      ],
    },
    {
      id: 'modules',
      label: '艺人·片库·任务',
      icon: 'ph-squares-four',
      summary: '艺人关注与身份合并、影视片库浏览、转存保护历史与后台任务日志。',
      gif: {
        src: '/static/wiki/settings-and-modules.gif',
        caption: '动态演示：艺人名录、影视片库双视图与系统设置各板块导览',
      },
      cards: [
        {
          title: '艺人名录：订阅起始日期与跨源身份合并',
          tag: '订阅策略',
          steps: [
            '关注新艺人时建议设置「订阅起始日期」（例如今天或某年开始），避免一次性把几百部老片全推给 CD2。',
            '本地搜不到的新艺人可直接点搜索框右侧「搜原站」实时检索标签库，带封面预览、近期 3 部代表作与原站链接，一键「关注(今日起)」「近30天」或「仅收录」。',
            '同一艺人在源站有多个别名时，点进艺人详情 →「艺人身份管理」可安全合并（带 revision 校验，作品数不重复叠加），误合并可随时拆分。',
          ],
        },
        {
          title: '影视片库：专注浏览与筛选',
          tag: '海报 / 列表',
          steps: [
            '支持「海报」与「列表」双模式切换，内置「合集」快捷筛选与多维度状态筛选。',
            '在搜索框输入番号（如 TX-4165）或片名后点「搜原站」，带封面预览实时查原站并一键「采集并转存 CD2」或「仅采集入库」。',
            '需要处理任何影片时点击卡片「入库处理」即可精准定位到工作台，返回片库时自动保留原筛选条件。',
          ],
        },
        {
          title: '转存记录、后台任务与消息通知',
          tag: '运维可观测',
          steps: [
            '「转存记录」记录每次 CD2 提交的目标/暂存目录与防重复保护状态；确认远端无任务后才可单独解除保护。',
            '「任务与日志」实时追踪后台任务排队、执行耗时与失败原因，日志已自动脱敏隐藏 Token 与密码。',
            '顶部铃铛图标打开消息通知中心，集中查看入库完成与异常提醒。',
          ],
        },
      ],
    },
    {
      id: 'settings',
      label: '系统设置指南',
      icon: 'ph-sliders-horizontal',
      summary: '来源代理、CD2 目录模板、MDC-NG / NGi 联动、Emby 对账、定时调度与通知配置详解。',
      gif: {
        src: '/static/wiki/settings-and-modules.gif',
        caption: '动态演示：系统设置核心板块（来源测试、CD2 暂存/监控目录、MDC-NG 与 Emby）',
      },
      cards: [
        {
          title: '1. 来源站点、代理与 FlareSolverr',
          tag: '采集',
          steps: [
            '来源地址（base_url）与历史别名用于采集与 URL 归一化；网络代理仅作用于源站、封面缓存与 Telegram，不影响内网 CD2 / MDC / Emby。',
            'FlareSolverr 地址为可选项，仅在源站开启 Cloudflare 挑战且无法直连时填写；留空不影响正常运行。',
            '「旧源页滚动复查」会定期回访已入库影片的源站页面，自动发现新增高清版本或补充链接。',
          ],
        },
        {
          title: '2. CD2 转存与目录模板（最关键配置）',
          tag: '必看',
          tone: 'warn',
          steps: [
            '支持内网服务地址（后端通信）与浏览器访问地址（前端跳转）分开填写。',
            '目标发布目录（cd2_dest_folder）指向刮削监控目录；暂存目录（cd2_staging_folder）必须设在监控目录外部，用于多视频与安全核验隔离。',
            '分集后缀模板默认 -cd{part}，必须与 MDC-NG「设置 → 命名 → 分集后缀模板」完全一致。',
          ],
        },
        {
          title: '3. MDC-NG / NGi 联动与 Emby 对账',
          tag: '刮削入库',
          steps: [
            '强烈建议开启「严格 NFO 身份核验」并正确挂载本地 NFO 根目录，杜绝错刮混入已完成。',
            'Emby 开启自动对账（默认 10 分钟）后，系统通过全量分页核验真实入库状态，绝不靠猜。',
          ],
        },
        {
          title: '4. 定时调度、黑名单与消息通知',
          tag: '自动化',
          steps: [
            '「总调度开关」可一键暂停/恢复全部定时任务；「自动推送下载」开启时仅自动推送单链接无冲突新作。',
            '订阅护栏支持标题关键词黑名单（默认：预告,花絮,解说）、单部作品最大关联艺人数与单轮最大自动推送数，命中的影片仍会建档但不自动推送。',
            '通知支持 Telegram / Bark / 企业微信 / 飞书 / 钉钉 / Server 酱 / 通用 Webhook 7 种渠道同时启用，各渠道可独立勾选 4 档事件并单独测试；失败自动退避重试 3 次，可在通知中心一键重发。',
            'Telegram 支持封面防社死（Spoiler）、外部深链按钮，以及可选开启的「发消息交互（长轮询）」：白名单私聊直接发艺人名或番号即可收到带封面与代表作的确认卡片（支持 /sub、/search、/status）。',
          ],
        },
      ],
    },
  ];

  function filterWikiTopics(query) {
    const q = String(query || '').trim().toLocaleLowerCase();
    if (!q) return WIKI_TOPICS;
    return WIKI_TOPICS.map(topic => {
      const topicMatch = topic.label.toLocaleLowerCase().includes(q) || topic.summary.toLocaleLowerCase().includes(q);
      const matchedCards = topic.cards.filter(card =>
        card.title.toLocaleLowerCase().includes(q)
        || (card.tag || '').toLocaleLowerCase().includes(q)
        || card.steps.some(s => s.toLocaleLowerCase().includes(q))
      );
      if (!topicMatch && !matchedCards.length) return null;
      return { ...topic, cards: matchedCards.length ? matchedCards : topic.cards };
    }).filter(Boolean);
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { WIKI_TOPICS, filterWikiTopics };
  }
  if (!root.Vue) return;

  const { ref, computed, watch, onMounted, onBeforeUnmount } = root.Vue;

  root.CNMuseHelpWiki = {
    props: {
      show: Boolean,
      initialTopic: { type: String, default: 'quickstart' },
    },
    emits: ['close'],
    setup(props, { emit }) {
      const query = ref('');
      const activeTopicId = ref(props.initialTopic || 'quickstart');
      const zoomGif = ref(null);

      const filteredTopics = computed(() => filterWikiTopics(query.value));
      const activeTopic = computed(() => {
        const list = filteredTopics.value;
        return list.find(t => t.id === activeTopicId.value) || list[0] || null;
      });

      watch(() => [props.show, props.initialTopic], ([open, topic]) => {
        if (open) {
          query.value = '';
          zoomGif.value = null;
          if (topic && WIKI_TOPICS.some(t => t.id === topic)) {
            activeTopicId.value = topic;
          }
        }
      }, { immediate: true });

      const close = () => {
        zoomGif.value = null;
        emit('close');
      };

      const onKeydown = e => {
        if (!props.show || e.key !== 'Escape') return;
        e.preventDefault();
        if (zoomGif.value) {
          zoomGif.value = null;
          return;
        }
        close();
      };

      onMounted(() => typeof window !== 'undefined' && window.addEventListener('keydown', onKeydown));
      onBeforeUnmount(() => typeof window !== 'undefined' && window.removeEventListener('keydown', onKeydown));

      return { query, activeTopicId, filteredTopics, activeTopic, zoomGif, close };
    },
    template: `
<div v-if="show" class="fixed inset-0 z-[109] bg-black/60 backdrop-blur-sm flex items-end sm:items-center justify-center sm:p-4" @click.self="close">
  <section id="help-wiki-dialog" class="apple-grouped-card wiki-dialog" role="dialog" aria-modal="true" aria-labelledby="help-wiki-title">
    <header class="wiki-header">
      <div class="min-w-0">
        <div class="wiki-title-row">
          <i class="ph ph-book-open-text" aria-hidden="true"></i>
          <h2 id="help-wiki-title">CNMuse 使用指南</h2>
          <span class="attribution-queue-pill">含动图演示</span>
        </div>
        <p class="wiki-subtitle">按卡点查表操作 · 覆盖工作台、归属审核、元数据冲突排障与全部系统设置</p>
      </div>
      <button type="button" class="cn-control intake-button intake-icon-button" aria-label="关闭使用指南" @click="close"><i class="ph ph-x" aria-hidden="true"></i></button>
    </header>

    <div class="wiki-search-bar">
      <div class="video-library-search wiki-search-box">
        <i class="video-library-search-icon ph ph-magnifying-glass" aria-hidden="true"></i>
        <input class="apple-field mobile-text-input" v-model="query" type="search" placeholder="搜索问题或设置：元数据冲突、重复条目、短番号、CD2、520、NGi…" aria-label="搜索使用指南" autocomplete="off">
        <button v-if="query" type="button" class="video-library-search-clear" aria-label="清除搜索" @click="query = ''"><i class="ph ph-x-circle" aria-hidden="true"></i></button>
      </div>
    </div>

    <div class="wiki-shell">
      <nav class="wiki-nav" role="tablist" aria-label="使用指南专题">
        <button v-for="t in filteredTopics" :key="t.id" type="button" role="tab"
          :aria-selected="activeTopic?.id === t.id"
          class="wiki-nav-btn" :class="{ active: activeTopic?.id === t.id }"
          @click="activeTopicId = t.id">
          <i :class="'ph ' + t.icon" aria-hidden="true"></i>
          <span>{{ t.label }}</span>
        </button>
      </nav>

      <div class="wiki-content">
        <p v-if="!activeTopic" class="attribution-muted">没有匹配的指南条目，请换个关键字试试。</p>
        <template v-else>
          <p class="wiki-topic-summary">{{ activeTopic.summary }}</p>

          <figure v-if="activeTopic.gif && !query.trim()" class="wiki-gif-card">
            <button type="button" class="wiki-gif-trigger" @click="zoomGif = activeTopic.gif" title="点击放大查看动图演示" aria-label="放大查看操作动图演示">
              <img :src="activeTopic.gif.src" :alt="activeTopic.gif.caption" loading="lazy">
              <span class="wiki-gif-zoom-hint"><i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>点击放大</span>
            </button>
            <figcaption>{{ activeTopic.gif.caption }}</figcaption>
          </figure>

          <div class="wiki-cards">
            <article v-for="(card, idx) in activeTopic.cards" :key="idx" class="wiki-card" :class="{ 'is-warn': card.tone === 'warn' }">
              <header class="wiki-card-head">
                <h3>{{ card.title }}</h3>
                <span v-if="card.tag" class="wiki-card-tag" :class="{ warn: card.tone === 'warn' }">{{ card.tag }}</span>
              </header>
              <ul class="wiki-steps">
                <li v-for="(step, sIdx) in card.steps" :key="sIdx">{{ step }}</li>
              </ul>
            </article>
          </div>
        </template>
      </div>
    </div>

    <div v-if="zoomGif" class="attribution-cover-lightbox" role="dialog" aria-label="放大查看操作演示" @click="zoomGif = null">
      <img :src="zoomGif.src" :alt="zoomGif.caption" @click.stop>
      <p class="wiki-lightbox-caption">{{ zoomGif.caption }}</p>
      <button type="button" class="cn-control intake-button attribution-cover-close" @click="zoomGif = null">关闭放大</button>
    </div>
  </section>
</div>`
  };
})(typeof window !== 'undefined' ? window : globalThis);
