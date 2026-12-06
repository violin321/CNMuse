# 阶段 2：CNMuse 艺人订阅防爆仓护栏设计规范

- **日期**：2026-12-06
- **目标版本**：`v1.20.0`
- **所属路线**：3 阶段演进之阶段 2（阶段 1 通知交付升级已完成 → **阶段 2 艺人订阅防爆仓护栏** → 阶段 3 原站实时搜索与单部采集）
- **状态**：待评审确认

---

## 1. 目标与背景

### 1.1 现状与痛点
当前 CNMuse（`v1.19.0`）的艺人订阅自动转存控制存在 3 个明显缺口（对照 ByteMuse 的 `MAX_ACTOR` / `TAG_MAX_SUB_PER_RUN` 实操经验）：
1. **缺少群像/拼盘人数上限**：多人合演大拼盘（如 5–10 人圣诞特辑、综合合集）在原站会同时挂在所有参演艺人标签下，自动同步时容易占用单人订阅配额或触发共享磁链人工审核。
2. **缺少单轮自动转存防爆仓上限**：刚关注一位高产老艺人（尤其选「不限日期」或近 90 天）、或源站突然批量补档时，单轮可能一次性提交数十上百条 CD2 离线任务，打满 115/CD2 离线配额并阻塞 MDC 串行发布队列。
3. **黑名单在历史补录路径未生效**：`keyword_blacklist`（默认 `预告,花絮,解说`）目前仅在 `fetch_actor_videos` 非 `full_scan` 路径生效；`_history_transfer_eligible`（历史补录/全量查漏排队转存）并未检查黑名单关键词，且也没有跳过 `duplicate_covered` 状态。

### 1.2 设计原则与成功标准
- **只拦截自动转存，不丢失作品发现**：命中「多演员人数上限」或「单轮转存上限」的作品仍正常收录进本地 `videos` 片库（方便用户随时手动查看或单部推送），仅跳过自动提交 CD2 离线任务，并在日志与 `sync_summary` 摘要中清晰计数。
- **默认向后兼容**：新增两个数值型护栏默认值为 `0`（不限制），确保升级后不意外改变任何现有订阅行为或既有回归测试；设置页提供清晰推荐值提示（人数上限建议 `3`，单轮上限建议 `10`）。
- **单一策略源**：定时同步（`fetch_actor_videos`）与历史补录/全量查漏（`queue_actor_history_transfers`）共用同一个纯策略模块 `app/subscription_guardrails.py`，避免两套路径规则漂移。

### 1.3 明确不做（Out of Scope）
- 本阶段先做全局订阅护栏，暂不做单艺人维度的独立覆盖表（保持设置简洁，满足 YAGNI；后续确有需要再加按艺人覆盖）。
- 不改变手动点击单部「推送 CD2」的行为（用户显式手动推送任何影片永远不受自动护栏阻拦）。

---

## 2. 新增与增强的配置项

| 设置键 | 类型与范围 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `keyword_blacklist`（已有，增强覆盖） | 逗号分隔关键词字符串 | `"预告,花絮,解说"` | 标题命中任一关键词（大小写不敏感）时，不仅跳过日常抓取，也在历史补录/全量查漏自动转存中被过滤 |
| `subscription_max_actors_per_video`（新增） | 整数 `0–20` | `"0"` | `0` = 不限制；`> 0` 时，作品已核验参演演员数 `len(verified_actor_ids) > N` 的群像拼盘只收录进片库，不自动推送 CD2 |
| `subscription_max_push_per_run`（新增） | 整数 `0–200` | `"0"` | `0` = 不限制；`> 0` 时，单次同步轮次（含 `sync_all_subscribed_actors` 全轮累计、单艺人同步、单艺人历史补录排队）最多自动提交/排队 `N` 部转存，超出部分跳过并在汇总卡提示 |

校验规则（[settings_validation.py](file:///Users/violin/Developer/CNMuse/app/settings_validation.py)）：
- `subscription_max_actors_per_video` 加入 `INTEGER_RANGES`：`(0, 20)`。
- `subscription_max_push_per_run` 加入 `INTEGER_RANGES`：`(0, 200)`。

---

## 3. 核心策略模块设计（`app/subscription_guardrails.py`）

新增零循环依赖纯模块 `app/subscription_guardrails.py`：

```python
def parse_keyword_blacklist(raw: str) -> list[str]:
    """拆分逗号/中文逗号/换行分隔的排除关键词并去重。"""

def evaluate_auto_transfer_guardrails(
    *,
    title: str,
    verified_actor_ids: Optional[Sequence[int]],
    keyword_blacklist: str,
    max_actors_per_video: int,
    pushed_so_far: int,
    max_push_per_run: int,
) -> dict[str, Any]:
    """返回 {'allowed': bool, 'reason': None | 'keyword_blacklist' | 'max_actors' | 'max_push_per_run', 'detail': str}。"""
```

判定优先级（确定性顺序）：
1. **`keyword_blacklist`**：`title.lower()` 包含黑名单任一关键词 → 拦截，返回命中词。
2. **`max_actors`**：`max_actors_per_video > 0` 且 `isinstance(verified_actor_ids, (list, tuple, set))` 且 `len(set(verified_actor_ids)) > max_actors_per_video` → 拦截，返回实际演员数与阈值。
3. **`max_push_per_run`**：`max_push_per_run > 0` 且 `pushed_so_far >= max_push_per_run` → 拦截，返回已达单轮上限。
4. 全部通过 → `allowed=True`。

---

## 4. 两条自动转存路径接入点

### 4.1 定时同步 / 单艺人同步（[app/scraper.py](file:///Users/violin/Developer/CNMuse/app/scraper.py)）
- `fetch_actor_videos(..., push_budget_remaining: Optional[int] = None)`：
  - 仅在 `automatic_push`（自动推送）模式下应用 `subscription_max_actors_per_video` 与 `subscription_max_push_per_run`（显式手动点单艺人「抓取并转存」不触发防爆仓静默截断，或按设置仅保护自动调度）。
  - **精确口径**：
    - `keyword_blacklist`：继续在列表扫描期过滤（非 `full_scan`），同时在自动推送闸门也做兜底检查（防止详情标题与列表标题差异）。
    - `subscription_max_actors_per_video` 与 `subscription_max_push_per_run`：在自动推送闸门判定；被拦截时记录清晰的 `INFO` 日志，累计 `guardrail_skipped` 计数器（按原因分桶 `{"max_actors": n, "max_push_per_run": m, "keyword_blacklist": k}`），作品本身依然完整写入 `videos`。
- `sync_all_subscribed_actors(...)`：
  - 若 `subscription_max_push_per_run > 0`，在整个定时同步轮次内跨所有订阅艺人共享一个总剩余额度 `remaining = max_push_per_run`，每推送成功 1 部递减 1，防止 23 位艺人每人各推 10 部变成 230 部！
  - 将 `guardrail_skipped` 汇总写入 `Notifier.send_sync_summary(...)`（例如：`防爆仓跳过：4 部（人数超限 1 / 达单轮上限 3）`）。

### 4.2 历史补录 / 全量查漏排队转存（[app/jobs.py](file:///Users/violin/Developer/CNMuse/app/jobs.py)）
- `_history_transfer_eligible(conn, actor_name, code=None)`：
  - SQL 额外排除 `COALESCE(v.mdc_status, 'none') != 'duplicate_covered'`（修复历史补录可能误推重复条目的边界）。
  - 在遍历 `observed = load_detail_cache(...)` 时，调用 `evaluate_auto_transfer_guardrails(...)` 检查 `keyword_blacklist` 与 `subscription_max_actors_per_video`（被拦截的记录记日志并跳过）。
- `queue_actor_history_transfers(actor_name)`：
  - 若 `subscription_max_push_per_run > 0`，本次最多实际新排队 `max_push_per_run` 部（已有重复任务的 `duplicates` 不占新增额度），超出部分记录日志与 `capped_count` 并在 `sync_summary` 摘要卡中提示。

---

## 5. 前端设置页与展示

- 在设置页「定时调度与过滤规则」卡片（[index.html](file:///Users/violin/Developer/CNMuse/app/templates/index.html)）中，紧邻现有的「标题关键词黑名单（`keyword_blacklist`）」新增两项清晰输入：
  1. **多演员拼盘人数上限（`subscription_max_actors_per_video`）**：数字输入 `0–20`，提示 `0 为不限制；建议填 3 以跳过多人拼盘自动转存（仍收录片库）`。
  2. **单轮自动转存上限（`subscription_max_push_per_run`）**：数字输入 `0–200`，提示 `0 为不限制；建议填 10 防止新关注高产艺人或源站补档一次性塞爆 CD2`。
- 同步更新 [docs/wiki/05-settings-reference.md](file:///Users/violin/Developer/CNMuse/docs/wiki/05-settings-reference.md) 与 [app/static/help-wiki.js](file:///Users/violin/Developer/CNMuse/app/static/help-wiki.js)。

---

## 6. 测试验收清单
- `tests/test_subscription_guardrails.py`：
  - 黑名单解析（中英文逗号、大小写、空白）与命中判定。
  - 多演员人数上限：3 人片通过、4 人拼盘跳过自动推送但仍收录 `videos`。
  - 单轮自动转存上限：跨多位订阅艺人共享总预算；超出上限后停止推送并在 `sync_summary` 汇报跳过数。
  - 历史补录 `_history_transfer_eligible` 与 `queue_actor_history_transfers` 同时遵守黑名单、人数上限、单轮上限和 `duplicate_covered` 排除。
  - 默认值 `0` 时 100% 保持既有行为零回归。
