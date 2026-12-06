# 阶段 3：CNMuse 原站实时搜索与 Telegram 发消息订阅/搜片设计规范

- **日期**：2026-12-06
- **目标版本**：`v1.21.0`
- **所属路线**：3 阶段演进之阶段 3（阶段 1 通知交付升级已完成 → 阶段 2 艺人订阅防爆仓护栏 → **阶段 3 原站实时搜索 + Telegram 发消息订阅/搜片**）
- **状态**：待评审确认

---

## 1. 目标与背景

### 1.1 痛点与价值
当前 CNMuse 的「艺人名录」与「影视片库」搜索栏只能查本地 SQLite 已同步数据：
1. **新艺人发现滞后**：若本地艺人目录尚未刷新到原站新出现的演员标签，在艺人页搜不到，必须先触发一次全量「更新艺人名录」（遍历几十页 WP REST）后才能关注。
2. **缺少按需单部搜索与采集**：想找某一部特定番号（如 `TX-4165`、`JDSY-280`）或按中文标题找某部片时，如果没关注该演员，本地库里根本没有，无法像 ByteMuse / MoviePilot 那样直接搜出并一键入库/转存。

### 1.2 原站接口可行性（已实测验证）
2026-12-06 已在 OVH 生产容器内只读实测 `madouqu.com` WordPress REST API：
- **演员标签实时搜索**：`GET {base_url}/wp-json/wp/v2/tags?search=<q>&per_page=<limit>&_fields=id,count,name,link,slug` → 实测可用，直接返回标签 ID、作品数、名称、归档链接。
- **影视按番号精准直查**：`GET {base_url}/wp-json/wp/v2/posts?slug=<slug_variants>&_fields=id,slug,title,link,date,tags,categories` → 实测精准命中（如 `slug=tx4165`、`slug=jdsy-280`）。
- **影视按关键词搜索**：`GET {base_url}/wp-json/wp/v2/posts?search=<q>&per_page=<limit>&_fields=id,slug,title,link,date,tags,categories` → 实测可用，返回番号（`slug`）、片名、原站链接、日期、演员标签 ID 列表。

### 1.3 安全与一致性红线
- **严禁任意 URL 抓取（SSRF 防护）**：所有原站搜索与导入接口只允许向系统配置的 `base_url` 发起请求；导入时 `tag_url` / `detail_url` 必须经过 `canonical_source_url` 与 `validate_detail_url` 严格域名校验。
- **复用既有安全采集与转存链路**：单部影视导入必须复用 `MadouScraper.fetch_video_detail()` 与 `reserve_single_transfer()` / `submit_resources()`，保持合集保护、重复条目保护、磁链规范化与详情缓存快照（`source_metadata`）完全一致。
- **不污染订阅范围**：单独搜索采集某部影片不会把该演员自动设为已订阅（除非用户显式点击「关注订阅」）。

---

## 2. 后端模块与 API 设计

新增聚焦模块 `app/source_search.py`（负责 WP REST 搜索、标签名补全、本地状态交叉标注、演员/影视安全入库）与路由 `app/routers/search.py`（挂载到 `app/api.py`）。

### 2.1 `GET /api/search/actors`（原站演员实时搜索）
- **请求参数**：`q: str`（必填，去空白后长度 `1–80`），`limit: int = 20`（范围 `1–50`）。
- **执行流程**：
  1. 请求 `{base_url}/wp-json/wp/v2/tags`，参数 `search=q, per_page=limit, orderby=count, order=desc, _fields=id,count,name,link,slug`（复用 `MadouScraper` 的 `session`、`proxy_map()`、`Accept: application/json` 与 15s 超时）。
  2. 对每条结果做 `html.unescape(name)` 与 `canonical_source_url(link, base_url, source_aliases)`。
  3. 一次性查本地 `actors` + `actor_source_aliases`（按 `wordpress_tag_id` / `tag_url` / `name` 匹配，并解析到规范主身份 `canonical_actor_id`），拼出每条结果的状态：
     ```json
     {
       "wordpress_tag_id": 756,
       "name": "NANA",
       "tag_slug": "nana",
       "tag_url": "https://madouqu.com/video/tag/nana/",
       "video_count": 137,
       "exists_locally": true,
       "actor_id": 12,
       "canonical_name": "NANA",
       "is_subscribed": true,
       "subscription_start_date": "2026-01-01",
       "local_video_count": 98,
       "emby_video_count": 96
     }
     ```
  4. 上游超时或 5xx 返回明确中文错误（HTTP 502，不泄露代理凭据）。

### 2.2 `POST /api/search/actors/import-subscribe`（导入并可选关注订阅）
- **请求体（`extra="forbid"`）**：
  ```json
  {
    "name": "NANA",
    "tag_url": "https://madouqu.com/video/tag/nana/",
    "wordpress_tag_id": 756,
    "tag_slug": "nana",
    "video_count": 137,
    "subscribe": true,
    "start_date": "today",
    "backfill_history": false
  }
  ```
- **执行流程**：
  1. 严格校验 `tag_url` 归属 `base_url` / `source_url_aliases`（拒绝非配置域名或非法路径）。
  2. 在 `BEGIN IMMEDIATE` 事务内幂等写入/更新 `actors` 表（按 `wordpress_tag_id` / `tag_url` / `name` 命中已有记录时只补全字段并保留其已有 `canonical_actor_id` 合并关系）。
  3. 若 `subscribe=true`：复用现有关注逻辑（校验 `start_date`：`today` / `30_days` / `90_days` / `all` / `YYYY-MM-DD`，更新主身份及关联源标签的 `is_subscribed=1, subscription_start_date`，按设置排队 `backfill_actor` / `sync_actor` 任务，发送 `Notifier.send_subscription_changed`）。
  4. 返回 `{success: true, actor: {...}, is_subscribed, subscription_start_date, job_id, backfill_job_id}`。

### 2.3 `GET /api/search/videos`（原站影视实时搜索：番号 + 标题双轨）
- **请求参数**：`q: str`（必填，去空白后长度 `1–100`），`limit: int = 20`（范围 `1–30`）。
- **双轨检索策略**：
  1. **番号/Slug 精准候选识别**：若 `q` 匹配常见番号模式（如 `^[a-z0-9][a-z0-9-]{1,24}$`，例如 `tx4165`、`TX-4165`、`JDSY-280`、`hkd20`），生成规范化去重候选集合：`{q_lower, q_lower.replace('-', ''), insert_hyphen_variant}`（如 `tx4165` → `tx4165,tx-4165`；`tx-4165` → `tx-4165,tx4165`），并发或先查 `wp/v2/posts?slug=<comma_list>&_fields=id,slug,title,link,date,tags,categories`。
  2. **全文关键词搜索**：同时请求 `wp/v2/posts?search=<q>&per_page=<limit>&_fields=id,slug,title,link,date,tags,categories`。
  3. **合并去重排序**：精准 `slug` 命中置顶，其余按 WP 搜索相关性/日期排列，截断到 `limit` 条。
  4. **演员名称解析**：收集所有命中帖子的 `tags` ID 集合，先从本地 `actors.wordpress_tag_id` 批量查表；仅对本地缺失的 tag ID 发起 **1 次** `wp/v2/tags?include=<ids>&per_page=100&_fields=id,name,link` 补全名称，避免 N+1 请求。
  5. **本地片库与 Emby 状态交叉标注**：按 `code`（来自 `validate_detail_url`）或 `detail_url` 批量查本地 `videos`，返回：
     ```json
     {
       "code": "tx4165",
       "title": "原味丝袜回收直接现场肉体加工",
       "detail_url": "https://madouqu.com/video/tx4165/",
       "publish_time": "2026-06-14",
       "actors": ["NANA"],
       "exact_code_match": true,
       "in_local": true,
       "in_emby": true,
       "download_status": "success",
       "mdc_status": "success",
       "cover_url": "https://..."
     }
     ```

### 2.4 `POST /api/search/videos/import`（单部影视一键采集入库 / 采集并转存）
- **请求体（`extra="forbid"`）**：
  ```json
  {
    "detail_url": "https://madouqu.com/video/tx6242/",
    "auto_push": false
  }
  ```
- **执行流程**：
  1. 用 `validate_detail_url(detail_url, base_url=base_url, aliases=source_aliases)` 严格验证来源合法性（不合法返回 422）。
  2. 调用 `MadouScraper().fetch_video_detail(detail_url)` 抓取并校验页面详情、演员关系、磁力/ED2K 资源和 `media_type`。
  3. 调用抽离出的共享持久化函数 `persist_verified_video(detail)`（复用于 `fetch_actor_videos` 与本次导入，消除代码重复）写入 `videos`、`video_actors`、`source_links` 与 `detail_cache`；如详情中出现尚未入库的原站演员，一并创建对应 `actors` 记录（`is_subscribed=0`）。
  4. 若 `auto_push=true`：
     - 若为 `duplicate_covered` / 已 `in_emby=1` / `media_type == 'collection'` / 无磁力链接：跳过自动转存并返回清晰的 `push_skipped_reason`（影片元信息已保留入库，方便用户在工作台手工处理）。
     - 若多条源链：调用 `submit_resources(code)`。
     - 若单条源链：走标准 `reserve_single_transfer` + `cd2.add_offline_task` + `record_cd2_submission` + `Notifier.send_download_accepted`（属于用户显式手动单部推送，发单部卡片）。
  5. 返回 `{success: true, video: {...}, created: bool, pushed: bool, push_result: {...}, push_skipped_reason: str}`。

---

## 3. 前端交互设计（零顶栏冗余，无缝融入现有页面）

不新增顶级导航 Tab，直接把原站搜索自然嵌入「艺人名录」与「影视片库」的现有搜索流中：

### 3.1 艺人名录页：本地搜索 + 「搜原站演员」
- 搜索框右侧增加紧凑按钮「**搜原站**」（仅当输入关键词非空时可用；当本地搜索结果为 0 条时，空状态卡片也会主动提示「本地未找到「xxx」，试试搜原站 →」）。
- 点击「搜原站」后，在艺人列表上方展开一块可关闭的**「原站演员搜索结果」面板**：
  - 每张卡片展示：演员名、原站作品数、原站链接、本地状态徽标（`已关注` / `本地已收录` / `原站新发现`）。
  - 操作按钮：
    - 未关注 → 主按钮「**一键关注订阅**」（复用现有关注起始日期弹窗，确认时调用 `POST /api/search/actors/import-subscribe`）+ 次按钮「仅收录」。
    - 已关注 → 「**查看艺人档案**」直接打开艺人详情抽屉。

### 3.2 影视片库页：本地搜索 + 「搜原站影视」
- 搜索框右侧增加紧凑按钮「**搜原站**」（同样在本地片库搜不到结果时给出「去原站搜索「xxx」→」一键入口）。
- 点击后展开可关闭的**「原站影视搜索结果」面板**：
  - 支持输入番号（如 `tx4165` / `JDSY-280`）或中文片名关键词；精准番号命中带 `精准匹配` 徽标置顶。
  - 每条卡片展示：番号、片名、发布日期、演员标签、当前状态（`已在 Emby` / `本地已收录` / `原站未收录`）。
  - 操作按钮：
    - 未收录 → 「**采集并转存 CD2**」（主按钮）+ 「**仅采集入库**」（次按钮），点击后就地显示进度并在完成后即时切换状态徽标。
    - 已收录 → 「**在片库定位**」或「**去工作台处理**」。

---

## 4. Telegram Bot 发消息订阅演员与搜片（Long Polling）

复用阶段 3 的 `app/source_search.py` 与现有 `telegram_bot_token` / `telegram_chat_id` / `proxy_map()`，新增独立模块 `app/telegram_bot.py`，提供轻量、严格鉴权的双向指令与按钮确认。

### 4.1 新增设置项

| 设置键 | 类型 / 校验 | 敏感 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `telegram_bot_commands_enabled` | 布尔（`true`/`false`） | 否 | `"false"` | 开启后后台单守护线程运行 Telegram `getUpdates` 长轮询，并自动调用 `setMyCommands` 注册 `/` 快捷菜单 |
| `telegram_allowed_chat_ids` | 逗号分隔的数字 Chat ID 字符串（可选） | **是** | `""` | 额外允许交互的 Chat ID 白名单；默认始终自动包含主 `telegram_chat_id` |

### 4.2 鉴权与安全边界
- **严格 Chat ID 白名单**：只处理 `message.chat.id` 或 `callback_query.message.chat.id` 命中 `{telegram_chat_id} ∪ telegram_allowed_chat_ids` 的事件；任何未授权的私聊/群聊消息直接静默丢弃（不回复、不泄密）。
- **防伪造短令牌（30 分钟 TTL）**：Telegram `callback_data` 上限 64 字节且不应信任客户端回传的任意 URL。服务端维护有界内存令牌表（最多 500 条，TTL 1800 秒，LRU 淘汰），按钮仅传短键：
  - 演员订阅回调：`sub:<token>:today`、`sub:<token>:30_days`、`sub:<token>:all`、`sub:<token>:import`
  - 影视采集回调：`vid:<token>:push`、`vid:<token>:import`
  - 过期或不存在的令牌点击时返回提示 `该操作已过期，请重新发送搜索指令`，绝不执行任何写入。
- **不侵入复杂审核**：合集拆分、跨作品归属、元数据冲突等复杂人工决策仍只提供「🔧 打开工作台处理」URL 按钮跳 Web UI，避免在聊天框做误操作。

### 4.3 支持的指令与自然触发规则

| 用户发送内容 | 行为 | 回复形式与按钮 |
| --- | --- | --- |
| `/sub <关键词>`、`/actor <关键词>`、`订阅 <关键词>`、`搜演员 <关键词>` | 调用 `search_source_actors(q, limit=5)` | 返回最多 5 位匹配演员摘要；对首位精准匹配或未关注候选提供按钮：`⭐ 关注（今日起）`、`📅 近30天`、`📚 全部补录`、`💾 仅收录`；已关注则显示当前起始日期与入库数 |
| `/search <番号或片名>`、`搜片 <关键词>`，或**直接发标准番号**（如 `TX-4165`、`tx4165`、`JDSY-280`、`HKD-20`） | 调用 `search_source_videos(q, limit=5)` | 返回最多 5 部匹配影片（含演员、发布日期、本地/Emby 收录状态）；未收录项提供按钮：`📥 采集并转存 CD2`、`💾 仅采集入库`、`🔗 打开原站`；已收录项提供 `🎬 在片库查看`（配置 `cnmuse_public_url` 时） |
| `/status` | 聚合当前系统简报 | 订阅艺人数、本地作品数、Emby 已入库数、当前待处理/冲突数 + 「📋 打开工作台」按钮 |
| `/help` 或 `/start` | 返回简明指令帮助 | 展示上述 3 类指令示例 |

### 4.4 长轮询生命周期与健壮性
- 在 FastAPI lifespan（[app/api.py](file:///Users/violin/Developer/CNMuse/app/api.py)）启动与保存设置变更时调用 `sync_telegram_bot_poller()`：
  - `telegram_bot_commands_enabled == "true"` 且 `telegram_bot_token` + `telegram_chat_id` 已配置 → 启动唯一后台守护线程（通过 `threading.Event` 控制优雅停机，避免重复启动多实例导致 `409 Conflict`）。
  - 开关关闭或凭据清空 → 立即信号停止轮询线程。
- 轮询逻辑：`GET https://api.telegram.org/bot<token>/getUpdates?timeout=25&offset=<next_offset>&allowed_updates=["message","callback_query"]`（走 `proxy_map()`，HTTP timeout `35s`）：
  - 每次 `callback_query` 处理前先调用 `answerCallbackQuery` 消除客户端按钮加载圈，完成后编辑原消息或回复确认消息。
  - 网络错误或 Telegram `409`/`429` 按指数退避（`5s → 15s → 30s → 60s`）自动恢复，错误日志严格脱敏（绝不打印 `bot<token>`）。
- 设置页 Telegram 卡片内新增「**允许通过 Telegram 发消息订阅演员 / 搜片（长轮询）**」开关与可选「额外允许的 Chat ID 白名单」输入框。

---

## 5. 文件改动清单

| 文件 | 职责 |
| --- | --- |
| `app/source_search.py`（新模块） | WP REST 演员/影视双轨搜索、批量 tag 名补全、本地状态交叉标注、单部安全入库与可选转存 |
| `app/telegram_bot.py`（新模块） | Telegram Bot 指令解析、Chat ID 鉴权、短令牌表、`callback_query` 执行、单实例长轮询与优雅停机 |
| `app/routers/search.py`（新路由） | `GET /api/search/actors`、`POST /api/search/actors/import-subscribe`、`GET /api/search/videos`、`POST /api/search/videos/import` |
| [app/scraper.py](file:///Users/violin/Developer/CNMuse/app/scraper.py) | 抽离共享 `persist_verified_video(...)` 供 `fetch_actor_videos` 与原站导入复用 |
| [app/database.py](file:///Users/violin/Developer/CNMuse/app/database.py) & [app/settings_validation.py](file:///Users/violin/Developer/CNMuse/app/settings_validation.py) | 新增 `telegram_bot_commands_enabled`、`telegram_allowed_chat_ids` 默认值、脱敏与格式校验 |
| [app/api.py](file:///Users/violin/Developer/CNMuse/app/api.py) | 注册 `search.router`；lifespan 启动/停止与设置保存联动 `sync_telegram_bot_poller()` |
| `app/static/modules/source-search.js`（新前端模块） | 管理原站演员/影视搜索状态、请求防竞态取消（`AbortController`）、导入与关注联动 |
| [app/templates/index.html](file:///Users/violin/Developer/CNMuse/app/templates/index.html)、[app/static/app.js](file:///Users/violin/Developer/CNMuse/app/static/app.js)、[app/static/custom.css](file:///Users/violin/Developer/CNMuse/app/static/custom.css) | 艺人页/片库页「搜原站」入口与结果面板、空状态直达引导；设置页 Telegram 卡片增加双向指令开关与白名单 |
| [docs/wiki/04-actors-library-and-tasks.md](file:///Users/violin/Developer/CNMuse/docs/wiki/04-actors-library-and-tasks.md)、[docs/wiki/05-settings-reference.md](file:///Users/violin/Developer/CNMuse/docs/wiki/05-settings-reference.md) & [app/static/help-wiki.js](file:///Users/violin/Developer/CNMuse/app/static/help-wiki.js) | 补充原站搜索与 Telegram 发消息订阅/搜片指南 |
| `tests/test_source_search.py`、`tests/test_telegram_bot_commands.py`、`tests/source-search.test.cjs` | 后端搜索/SSRF 校验/单部导入/Telegram 指令鉴权与回调测试 + 前端竞态与状态更新测试 |

---

## 6. 测试验收清单
- **后端搜索与导入（`tests/test_source_search.py`）**：
  - 演员搜索正确解析 WP REST JSON、交叉标注已关注/别名主身份/未收录状态。
  - `import-subscribe` 拒绝非法外域 `tag_url`（422）；合法请求幂等入库并正确排队关注任务与触发订阅通知。
  - 影视搜索按番号（`TX-4165`、`tx4165`、`JDSY-280`）触发 `slug` 变体精准置顶，按中文关键词返回列表并一次批量补全未知演员 tag 名。
  - `videos/import` 拒绝外域 `detail_url`（422）；合法单部可仅入库（`auto_push=false`）或入库并安全推送 CD2（`auto_push=true`）；合集/已入库/无磁链影片自动跳过推送并返回明确 `push_skipped_reason`，且不会误订阅演员。
- **Telegram 双向指令（`tests/test_telegram_bot_commands.py`）**：
  - 未授权 Chat ID 发送 `/sub NANA` 或点击按钮直接静默忽略（0 搜索、0 写入、0 回复）。
  - 授权 Chat ID 发送 `/sub NANA`、`订阅 NANA`、直接发送番号 `TX-4165`、`/status`、`/help` 均生成预期卡片与短令牌按钮（所有 `callback_data` 长度 ≤ 64 字节）。
  - 点击 `sub:<token>:today` 完成导入并订阅；点击 `vid:<token>:push` 完成采集并推 CD2；点击过期/伪造令牌安全拒绝。
  - `telegram_allowed_chat_ids` 校验拒绝非数字项，且脱敏不泄露在公开设置中。
- **前端（`tests/source-search.test.cjs`）**：
  - 连续搜索取消旧请求（防晚到旧结果覆盖新查询）；
  - 导入/关注成功后即时更新卡片状态并刷新本地列表计数。
