# 阶段 1：CNMuse 通知交付体系升级设计规范

- **日期**：2026-12-06
- **目标版本**：`v1.19.0`
- **所属路线**：3 阶段演进之阶段 1（阶段 1 通知交付升级 → 阶段 2 艺人订阅防爆仓护栏 → 阶段 3 原站实时搜索与单部采集）
- **状态**：待评审确认

---

## 1. 目标与范围

### 1.1 背景与痛点
当前 CNMuse（`v1.18.0`）已具备完整的站内消息表 `app_notifications`（[notifications.py](file:///Users/violin/Developer/CNMuse/app/notifications.py)）和外部推送模块 [notifier.py](file:///Users/violin/Developer/CNMuse/app/notifier.py)，但对照 MoviePilot v3 与 ByteMuse v1.34 的实际交付体验，存在 6 处核心短板：
1. **外部渠道单选互斥**：`webhook_type` 只能选 1 个渠道，无法同时启用 Telegram 与 Bark 等多通道。
2. **缺少事件路由与静音**：只有一个全局 `webhook_enabled` 开关，无法区分“需人工拍板的高优告警”、“Emby 真实入库终态”与“中间过程事件”；且 `emby_imported` 目前只写站内，从未推送到外部渠道。
3. **批量同步易刷屏**：`fetch_actor_videos` / `backfill_actor` / `sync_all_subscribed_actors` 期间每推一部就发 1 条外部消息；大批量 Emby 首次/全量对账也可能瞬间产生大量单条入库通知。
4. **Telegram 封面无防社死保护**：`sendPhoto` 明图直发，缺少原生 `has_spoiler` 遮罩开关。
5. **外部通知缺少直达深链**：收到待审核、元数据冲突或入库卡片后，需手动打开 CNMuse 并搜索对应番号。
6. **无外发重试与送达追踪**：单次网络/代理抖动直接丢弃外部推送，仅记一条 `delivery_failed` 站内消息，无法自动退避重试或在站内重发。

### 1.2 成功标准
- 7 个内置外部渠道（`telegram` / `bark` / `wecom` / `feishu` / `dingtalk` / `serverchan` / `generic`）可独立启用、独立勾选事件档位、独立测试；旧线上配置零迁移中断。
- 所有站内/外部通知统一走 `app_notifications` 落库 + `notification_deliveries` 轻量外发表异步投递，失败按 `30s → 120s → 600s` 自动重试最多 3 次，且可在站内查看送达徽标并手动重发失败项。
- 批量同步与历史补录期间不逐部发送 `download_push`，轮次结束时仅在有实际变更或异常时发送 1 条 `sync_summary` 摘要卡；空跑静默。
- `emby_imported` 正式接入外部推送；单次 Emby 对账新增入库 **≥ 5 部** 时自动折叠为 1 条 `sync_summary` 汇总卡。
- Telegram 支持 `telegram_spoiler`（`has_spoiler: true`）以及基于 `cnmuse_public_url` 的 `InlineKeyboardButton` 深链直达（前端解析 URL 查询参数自动定位到对应 Tab 与番号）。
- 严格遵循安全底线：任何明文凭据、Token、Webhook URL 绝不进入 `app_notifications`、`notification_deliveries` 或 `system_logs`。

### 1.3 明确不做（Out of Scope）
- 不实现双向 Telegram/企微聊天机器人指令或对话式 Agent（CNMuse 人工审核高度依赖多候选视觉对比，仅提供 URL 深链按钮跳回 Web UI）。
- 不引入多用户/多角色权限体系（保持单管理员模型）。
- 不在本阶段改动艺人订阅过滤规则或原站实时搜索（归入阶段 2 与阶段 3）。

---

## 2. 事件分档与路由模型

将 CNMuse 全部业务事件归纳为 **4 个可勾选档位（Event Groups）**，每个外部渠道独立勾选订阅哪些档位：

| 档位 Key | 界面名称 | 包含的 `event_type` | 默认启用策略（旧配置迁移 & 新启用渠道默认） |
| --- | --- | --- | --- |
| `review_alerts` | **需人工处理与异常** | `collection_review`、`mdc_metadata_conflict`、`mdc_failed`、`mdc_fallback`、`source_error`、`resource_update`、`job_failed`、`job_review`、`error`、`warning` | **默认勾选** |
| `emby_ready` | **Emby 真实入库终态** | `emby_imported` | **默认勾选** |
| `sync_digest` | **订阅变更与轮次汇总** | `subscription`、`sync_summary` | **默认勾选** |
| `transfer_process` | **单部转存与过程** | `download_push`、`collection_archive`、`clean_organize`、`mdc_success` | **新启用渠道默认不勾选**（旧单通道升级迁移默认保留勾选，确保 100% 向后兼容） |

特殊事件说明：
- `test`：通道测试事件，绕过档位过滤，仅发送给指定测试渠道，不写入 `notification_deliveries` 重试队列（同步返回通道真实回执，保持现有测试体验）。
- `delivery_failed`：仅写入站内 `app_notifications` 作为最终送达失败告警，**永不再次进入外部推送路由**，防止死循环。
- 未列出的低频 `info`/`success` 兜底归入 `transfer_process`。

---

## 3. 多渠道配置与向下兼容

### 3.1 新增与调整的 `system_settings` 键

| 设置键 | 类型 / 校验规则 | 敏感 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `notification_channels_json` | JSON 对象（严格白名单校验） | 否 | `""` | 结构：`{"telegram": {"enabled": true, "events": ["review_alerts", "emby_ready", "sync_digest"]}, ...}` |
| `telegram_spoiler` | 布尔（`true`/`false`） | 否 | `"false"` | 开启后 Telegram `sendPhoto` 携带 `has_spoiler: true` |
| `cnmuse_public_url` | 可选 HTTP/HTTPS URL（复用 `OPTIONAL_URL_KEYS`） | 否 | `""` | CNMuse 外部访问基地址（如 `https://cnmuse.violinai.qzz.io`），用于生成通知卡片深链按钮 |
| `wecom_webhook_url` | 可选 HTTP/HTTPS URL（加入 `SECRET_SETTINGS`） | **是** | `""` | 企业微信独立 Webhook，避免多渠道并行时与通用 `webhook_url` 冲突 |
| `telegram_template_emby_imported` | 模板文本（≤ 4096） | 否 | `""` | Emby 真实入库卡片的自定义 Telegram HTML 模板（空则走内置默认模板） |
| `telegram_template_sync_summary` | 模板文本（≤ 4096） | 否 | `""` | 轮次汇总卡片的自定义 Telegram HTML 模板（空则走内置默认模板） |

### 3.2 旧配置平滑兼容规则（零中断升级）
- `resolve_notification_channels(settings)` 统一读取渠道路由：
  1. 若 `notification_channels_json` 非空且合法，直接按其中的 7 个渠道配置返回（缺失的渠道补默认 `{enabled: false, events: DEFAULT_CHANNEL_EVENTS}`）。
  2. 若 `notification_channels_json` 为空（升级前存量实例）：
     - 若旧 `webhook_enabled == "true"` 且 `webhook_type` 合法，则自动将该单个渠道置为 `enabled: true, events: ["review_alerts", "emby_ready", "sync_digest", "transfer_process"]`（保证所有存量行为与既有单测 100% 向后兼容；在设置页新开启任意渠道时，UI 默认勾选推荐的 3 个低噪档位 `review_alerts` + `emby_ready` + `sync_digest`），其余渠道 `enabled: false`。
     - 若旧 `webhook_enabled != "true"`，全部渠道 `enabled: false`。
- 企业微信凭据兼容：发送 `wecom` 时优先读 `wecom_webhook_url`；若为空且旧 `webhook_type == "wecom"`，回退读 `webhook_url`，保证已有企微用户无需重填。
- 保存设置时，后端根据 `notification_channels_json` 是否有任意已启用渠道，自动同步更新 `webhook_enabled`（`true`/`false`）以保持依赖旧字段的接口或监控兼容。
- 通道单测接口兼容：
  - `POST /api/settings/test-notification` 与旧别名 `POST /api/services/test-notification` 接受可选 JSON Body `{"channel": "telegram"}`（或 Query `?channel=telegram`）。
  - 传入 `channel` 时仅测试该指定渠道（不要求总开关已开，只要凭据已配置即可实测）；不传时回退测试第一个已启用渠道（若全未启用则测试 `webhook_type`）。

---

## 4. 轻量外发队列与退避重试（`notification_deliveries`）

### 4.1 数据库表结构
在 [schema.py](file:///Users/violin/Developer/CNMuse/app/schema.py) 的 `init_notification_schema(conn)` 中幂等创建：

```sql
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL REFERENCES app_notifications(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    cover_url TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending', -- pending | sent | failed
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_retry_at TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE(notification_id, channel)
);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_due
    ON notification_deliveries(status, next_retry_at, id);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_nid
    ON notification_deliveries(notification_id);
```

### 4.2 入队与投递生命周期
1. **统一入口 `dispatch_event(...)`**：
   - 任何需要同时落站内 + 路由外发的事件（包括 `Notifier.send_notification` 封装层、`EmbyClient` 入库事件、`notifications.record` 中由显式参数 `deliver=True` 触发的事件）先在 `app_notifications` 写 1 条脱敏记录，拿到 `notification_id`（若因 `dedupe_key` 命中去重而未新插，则不重复入队外发）。
   - 查询 `resolve_notification_channels()` 找出同时满足 `channel.enabled == True` 且 `event_group(event_type) in channel.events` 的全部渠道。
   - 对每个命中渠道写入一条 `status='pending', attempt=0, next_retry_at=now` 的 `notification_deliveries` 记录（`extra_json` 仅保留白名单展示字段：`code`、`title`、`actor`、`category`、`publish_time`、`dest_folder`、`detail_url`、`overview`、`transfer_label`、`subscription_range`、`history_mode`、`sync_mode`、`summary_stats`，**绝不存入凭据或任何 token**；并对文本字段复用脱敏器）。
   - **投递模式**：
     - 事务内/批量入口（如 `emby_client.sync_all_library_items`、`record_job_result`）传 `defer=True`：仅入队并调用 `request_delivery_wakeup()`，绝不在 SQLite 事务内阻塞网络 HTTP。
     - 直接调用入口（`Notifier.send_notification`）默认同步执行首轮投递（返回真实渠道回执，兼容既有调用方与单测）；若某渠道首轮投递失败，自动保留为 `status='pending', attempt=1, next_retry_at=now+30s` 交由后台投递器继续退避重试。
2. **独立投递 Worker（不阻塞 `background_jobs`）**：
   - 在 [scheduler.py](file:///Users/violin/Developer/CNMuse/app/scheduler.py) 中注册常驻轻量任务 `job_notification_delivery`（`IntervalTrigger(seconds=10)`, `max_instances=1`, `coalesce=True`，**即使 `scheduler_enabled=false` 也随后台 worker 保持运行**，确保手动操作触发的通知也能正常送达）。
   - 使用模块级锁 `_delivery_lock` 保证单飞并发安全；每次认领最多 20 条 `status='pending' AND next_retry_at <= now` 的记录逐条发送。
   - **退避重试**：
     - 成功 → `status='sent', attempt=attempt+1, sent_at=now, last_error=''`。
     - 失败且 `attempt + 1 < max_attempts` → 保持 `status='pending'`，按退避表 `(30, 120, 600)` 秒设置 `next_retry_at` 并记录脱敏后的 `last_error`。
     - 失败且达到 `max_attempts`（3 次）→ 置为 `status='failed'`，写入 1 条 `event_type='delivery_failed'`、`dedupe_key='delivery-failed:{delivery_id}'` 的站内消息（不递归外发）。
3. **站内展示与手动重发**：
   - `GET /api/notifications` 为每条返回的站内消息附带 `deliveries: [{id, channel, status, attempt, max_attempts, last_error, sent_at}]`（一次批量 `IN (...)` 查询，无 N+1）。
   - 新增 `POST /api/notifications/deliveries/{delivery_id}/retry`：将 `status='failed'` 的投递重置为 `status='pending', attempt=0, next_retry_at=now, last_error=''` 并立即唤醒投递器（若该记录不存在返回 404，若已送达返回 409）。

---

## 5. Telegram 防社死、深链按钮与批量汇总

### 5.1 Telegram 防社死（`has_spoiler`）
- 在 [notifier.py](file:///Users/violin/Developer/CNMuse/app/notifier.py) 的 Telegram 发送分支中读取 `telegram_spoiler`（默认 `false`）：
  - JSON `sendPhoto` 路径：开启时在 payload 中附加 `"has_spoiler": True`。
  - 本地封面缓存 `multipart/form-data` 上传路径：开启时在 `form_data` 中附加 `"has_spoiler": "true"`。
- 文本降级路径（`sendMessage`）不传该字段，无兼容性问题。

### 5.2 Telegram 深链按钮（`reply_markup`）
- 新增辅助函数 `build_telegram_reply_markup(event_type, extra, public_url)`：
  - 若 `cnmuse_public_url` 为空，返回 `None`（不附带任何按钮）。
  - 若 `cnmuse_public_url` 已配置，按事件构造按钮行：
    - 存在 `code`：
      - 需人工审核/冲突类事件（`collection_review`、`mdc_metadata_conflict`、`mdc_failed`、`mdc_fallback`、`resource_update`、`source_error`）→ `{"text": "🔧 打开工作台处理", "url": f"{base}/?tab=workbench&q={quote(code)}"}`
      - 入库/单部类事件（`emby_imported`、`download_push`、`clean_organize`、`mdc_success`、`collection_archive`）→ `{"text": "🎬 在片库查看", "url": f"{base}/?tab=library&q={quote(code)}"}`
    - 存在 `detail_url` 且为有效 `http(s)` 链接 → 同行附带 `{"text": "🔗 打开原站", "url": detail_url}`
    - `sync_summary` / `subscription` / 无 `code` 的告警 → `{"text": "📋 打开工作台", "url": f"{base}/?tab=workbench"}`
  - 兼容 Telegram `sendPhoto`（JSON 模式直接传 `reply_markup` dict；multipart `form_data` 模式传 `json.dumps(reply_markup)`）与 `sendMessage`。
  - 当 `sendPhoto` 因文字 > 900 字而拆分为“封面图 + 正文消息”两段时，按钮仅附在正文消息上，避免重复出现两排按钮。
- **前端深链定位**（[app.js](file:///Users/violin/Developer/CNMuse/app/static/app.js)）：
  - 页面初始化时解析 `window.location.search` 中的 `tab`（白名单：`workbench` / `library` / `actors` / `settings`）和 `q`（自动填入对应页搜索框并触发筛选），处理完成后调用 `history.replaceState` 清理 query 或保持干净状态，防止刷新反复覆盖用户后续操作。

### 5.3 批量同步轮次汇总与 Emby 批量折叠
1. **批量同步 / 历史补录 / 订阅查漏**：
   - `MadouScraper.fetch_actor_videos(...)` 增加参数 `suppress_item_notify: bool = False`；`sync_all_subscribed_actors(...)` 调用时显式传 `suppress_item_notify=True`；`jobs.py` 中的 `sync_actor`（当 `automatic=True`）、`backfill_actor`、`reconcile_actor` 同样传 `suppress_item_notify=True`。
   - 手动在前端点击单部推送（`push-download`）以及批量勾选手动推送仍按单部逻辑走（单部保持 `download_push` 卡片；如超过 1 部也可直接走 `sync_summary`）。
   - 轮次结束时调用 `Notifier.send_sync_summary(scope_label, stats)`：
     - `stats` 包含：`actors`（艺人名列表）、`new_found`（新发现作品）、`submitted`（新入队转存）、`skipped`（已存在/已入库跳过）、`review_required`（新增待审核/冲突）、`failed`（失败数）。
     - **空跑静默规则**：若 `new_found == 0 and submitted == 0 and review_required == 0 and failed == 0`，**既不发外部推送也不制造垃圾站内通知**（仍正常写入 `system_logs`）。
     - 有任意非零项时，发出 1 条 `event_type="sync_summary"` 的汇总卡片（附带深链按钮）。
2. **Emby 真实入库外推与防刷屏折叠**：
   - 在 [emby_client.py](file:///Users/violin/Developer/CNMuse/app/emby_client.py) `sync_all_library_items()` 中收集本轮新确认 `in_emby: 0 -> 1` 的影片列表 `newly_imported`：
     - 保持为每部影片写入站内 `app_notifications`（保留单部历史追踪），但外部投递按数量分支：
       - `1 <= len(newly_imported) < 5`：逐部通过 `dispatch_event(..., event_type="emby_imported", cover_url=video['cover_url'], extra={...})` 入队外发，带封面图与深链。
       - `len(newly_imported) >= 5`：抑制单部外发，统一生成 1 条 `event_type="sync_summary"` 的「Emby 批量入库汇总」卡片（列出总入库数与前 8 部番号+片名示例，超出以“等 N 部”省略），彻底避免首次全量扫描刷爆 Telegram。
3. **冲突/失败事件接入外发**：
   - `mdc_metadata_conflict`、`mdc_failed`、`mdc_fallback`、`collection_review`、`source_error`、`resource_update`、`job_failed`、`job_review` 在写入站内消息时统一经过 `dispatch_event(...)`，按 `review_alerts` 档位路由给对应已启用渠道（如 Telegram / Bark）。

---

## 6. 设置页与通知中心 UI 变更

### 6.1 设置页「消息通知」区块（[index.html](file:///Users/violin/Developer/CNMuse/app/templates/index.html) & [app.js](file:///Users/violin/Developer/CNMuse/app/static/app.js)）
- 顶部通用配置栏：
  - **CNMuse 外部访问地址（`cnmuse_public_url`）**：用于通知卡片直达按钮（留空则不附带按钮），附带一句清晰提示示例。
  - 简洁状态概览条：显示当前已启用几个通道（如 `已启用 2 个通道：Telegram、Bark`）。
- 7 张可折叠渠道卡片（Telegram / Bark / 企业微信 / 飞书 / 钉钉 / Server酱 / 通用 Webhook）：
  - 卡片头：渠道图标 + 名称 + 已启用状态开关 + 已选事件数徽标 + 「展开配置」切换。
  - 卡片体：
    - **接收事件档位（4 个复选框）**：`需人工处理与异常` / `Emby 真实入库` / `订阅与轮次汇总` / `单部转存与过程`（带简短一行说明）。
    - **通道凭据字段**（保留已有 `*_configured` 留空不变逻辑；企业微信使用独立 `wecom_webhook_url`）。
    - **Telegram 专属项**：`封面防社死模糊遮罩（Spoiler）`开关 + 折叠的自定义 HTML 模板区（含新增的 Emby 入库 / 轮次汇总模板）。
    - **独立测试按钮**：「测试此通道」，调用 `POST /api/settings/test-notification` 传入对应 `channel` 并就地展示成功/失败反馈。

### 6.2 通知中心弹窗（`#notifications-dialog`）
- 每条站内消息底部增加紧凑的渠道送达徽标行（仅当该消息存在外发记录时显示）：
  - `Telegram 已送达`（绿） / `Bark 重试中 (1/3)`（琥珀） / `Telegram 发送失败`（红）+ 「重发」按钮（调用 `POST /api/notifications/deliveries/{id}/retry`）。

---

## 7. 文件改动清单

| 文件 | 职责变更 |
| --- | --- |
| [app/schema.py](file:///Users/violin/Developer/CNMuse/app/schema.py) | 新增 `notification_deliveries` 表与索引 |
| [app/database.py](file:///Users/violin/Developer/CNMuse/app/database.py) | 新增默认设置项、敏感键 `wecom_webhook_url`、默认 TG 模板（`emby_imported` / `sync_summary`） |
| [app/settings_validation.py](file:///Users/violin/Developer/CNMuse/app/settings_validation.py) | 校验 `notification_channels_json`、`telegram_spoiler`、`cnmuse_public_url`、`wecom_webhook_url` |
| `app/notification_delivery.py`（新模块） | 聚焦职责：渠道路由解析、旧配置迁移、事件分档映射、`notification_deliveries` 入队/退避重试/手动重发 |
| [app/notifications.py](file:///Users/violin/Developer/CNMuse/app/notifications.py) | 站内快照附带 `deliveries` 摘要；`record_job_result` 等异常事件接入外发路由 |
| [app/notifier.py](file:///Users/violin/Developer/CNMuse/app/notifier.py) | 拆出单渠道投递器 `_deliver_to_channel(channel, ...)`、支持 `has_spoiler`、`reply_markup` 深链、新增 `send_sync_summary`、`send_emby_imported`、支持按指定渠道 `send_test_notification(channel)` |
| [app/scheduler.py](file:///Users/violin/Developer/CNMuse/app/scheduler.py) | 注册 `job_notification_delivery` 轻量巡检与 `request_delivery_wakeup()` |
| [app/scraper.py](file:///Users/violin/Developer/CNMuse/app/scraper.py) & [app/jobs.py](file:///Users/violin/Developer/CNMuse/app/jobs.py) | 批量同步/补录传 `suppress_item_notify=True`，轮次结束发 `send_sync_summary`（空跑静默） |
| [app/emby_client.py](file:///Users/violin/Developer/CNMuse/app/emby_client.py) | 收集新入库列表，`< 5` 部逐部外发 `emby_imported`，`>= 5` 部折叠发 `sync_summary` |
| [app/routers/notifications.py](file:///Users/violin/Developer/CNMuse/app/routers/notifications.py) & [app/routers/system.py](file:///Users/violin/Developer/CNMuse/app/routers/system.py) | 新增 `POST /api/notifications/deliveries/{id}/retry`；扩展 `test-notification` 支持 `channel` 参数 |
| [app/templates/index.html](file:///Users/violin/Developer/CNMuse/app/templates/index.html)、[app/static/app.js](file:///Users/violin/Developer/CNMuse/app/static/app.js)、[app/static/custom.css](file:///Users/violin/Developer/CNMuse/app/static/custom.css) | 多渠道卡片设置 UI、通知送达徽标与重发按钮、URL query 深链自动定位 |
| `tests/test_notification_delivery.py` & `tests/frontend/` | 全覆盖后端与前端自动化测试 |

---

## 8. 测试与验收计划

1. **后端单元测试（`pytest`）**：
   - 旧配置平滑迁移（仅设 `webhook_enabled=true` + `webhook_type=telegram` 时自动映射为 TG 启用 + 3 个默认档位）。
   - 多渠道独立路由（TG 选 `emby_ready`、Bark 选 `review_alerts` 时互不串扰）。
   - 外发退避重试（模拟前 2 次超时、第 3 次成功 → `sent`；模拟连续 3 次失败 → `failed` + 写入 1 条不递归的 `delivery_failed` 站内消息 + 手动 `retry` 接口恢复送达）。
   - Telegram `has_spoiler`（远程 URL 与本地缓存上传双路径均携带）与 `reply_markup` 深链按钮（配置 `cnmuse_public_url` 时生成，留空时省略；超长 caption 拆分时按钮不重复）。
   - 批量同步抑制单部 `download_push` + 发 1 条 `sync_summary` + 空跑静默。
   - Emby 同步 2 部新片逐部外发 `emby_imported`；同步 6 部新片折叠为 1 条 `sync_summary`。
   - 脱敏检查：Token / Webhook URL 均不出现在 `notification_deliveries` 与错误日志中。
2. **前端测试（Node `node --test`）**：
   - 多渠道路由表单序列化、向后兼容初始化、单渠道测试 payload、失败投递重发交互。
   - URL 深链参数 `?tab=workbench&q=TX-4165` / `?tab=library&q=HKD-20` 解析与跳转定位。
3. **上线前全量回归**：
   - 全量 Python `pytest` + Node 测试全绿，部署 OVH 后实测 TG 通道测试卡（含 `has_spoiler` 与深链按钮）和 `GET /api/notifications` 回归。
