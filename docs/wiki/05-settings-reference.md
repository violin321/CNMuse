# 05. 系统设置逐项说明与推荐配置

![艺人名录、影视片库与系统设置全景导览](../../app/static/wiki/settings-and-modules.gif)

CNMuse 的设置页分为 **6 大板块**，修改后点「保存设置」即时生效（无需重启容器）；所有密码、API Key 与 Token 在前端均以脱敏态显示，留空保存不会覆盖已保存的密钥。

---

## 一、来源站点与网络代理

| 设置项 | 默认值 | 说明与推荐 |
| --- | --- | --- |
| **来源地址（`base_url`）** | `https://madouqu.com` | 主采集站点根域名。若站点更换新发布域名，改这里即可 |
| **历史域名别名（`source_url_aliases`）** | `madouqu.com,www.madouqu.com` | 用于识别并归一化历史详情页 URL，配合「规范化历史来源地址」使用 |
| **请求间隔（`request_delay`）** | `1.0` 秒 | 每次抓取源页的最小间隔，避免频率过高触发限流 |
| **单艺人最大翻页（`max_pages_per_actor`）** | `5` | 常规增量同步时每位艺人最多向后翻几页（全量对账不受此限） |
| **网络代理（`proxy`）** | 空（直连/沿用环境） | 支持 `http://`、`https://`、`socks5://`、`socks5h://`。**仅作用于源站采集、封面缓存与 Telegram**，不影响 CD2 / MDC / Emby 内网通信 |
| **FlareSolverr 地址（`flaresolverr_url`）** | 空（可选） | 如源站开启 Cloudflare 挑战且服务器无法直连，填入如 `http://flaresolverr:8191/v1`；不需要时留空即可，Compose 中也默认不启动 |
| **旧源页滚动复查**（`source_recheck_*`） | 开启 / 4 小时 / 32 部 | 定期回访已入库影片的源站详情页，检测是否新增高清版本或补充磁链 |
| **连接测试按钮** | — | 发一次有界只读探测（支持「按当前代理测试」与「强制直连测试」），不改配置、不触发同步 |

---

## 二、CloudDrive2（CD2）转存与目录模板

| 设置项 | 说明与红线要求 |
| --- | --- |
| **CD2 服务地址（`cd2_server_url`）** | 后端 gRPC/HTTP 通信地址（如 `http://100.x.x.x:19798` 或容器内网地址） |
| **CD2 浏览器访问地址（`cd2_public_url`）** | 可选；仅用于前端「在 CD2 打开」跳转链接，后端通信始终走 `cd2_server_url` |
| **认证方式（`cd2_auth_type`）** | 支持 `token`（API Token）或 `user_pass`（账号密码） |
| **目标发布目录（`cd2_dest_folder`）** | 单片最终落入的刮削监控目录模板，支持 `{actor}`、`{code}`、`{title}`，例如 `/115/watch/{actor}/[{code}] {title}` |
| **暂存隔离目录（`cd2_staging_folder`）** | **强烈建议配置且必须在 `cd2_dest_folder` 监控树之外！**（如 `/115/tmp/CNMuse-Staging/{actor}/[{code}] {title}`）。所有离线任务先下到这里，核验为唯一主视频后再移入发布目录 |
| **合集归档目录（`cd2_collection_folder`）** | 多作品合集归档专用目录，与单片监控目录彻底隔离 |
| **分集后缀模板（`mdcng_part_suffix_template`）** | 默认 `-cd{part}`，**必须与 MDC-NG「设置 → 命名 → 分集后缀模板」完全一致** |

---

## 三、MDC-NG / NGi 刮削联动与 NFO 校验

| 设置项 | 推荐值 | 说明 |
| --- | --- | --- |
| **启用联动（`mdcng_enabled`）** | 开启 | 关联 MDC-NG / NGi 服务 |
| **服务地址 / 浏览器地址** | 内网 / 外网分开填 | 后端调用始终走 `mdcng_server_url`，点击打开控制台走 `mdcng_public_url` |
| **严格 NFO 身份核验（`mdcng_require_metadata_verification`）** | **强烈建议开启** | 刮削回调后必须读取 NFO 确认番号匹配才放行，否则标为「元数据冲突」保护片库 |
| **本地 NFO 根目录（`mdcng_nfo_root`）** | 容器挂载路径（如 `/app/mdc_output`） | 供 CNMuse 本地只读校验输出 NFO 与海报 |
| **发布冷却 / 锁超时** | `60` 秒 / `900` 秒 | 控制串行发布节奏与异常占位超时保护 |
| **失败兜底清理（`mdcng_fallback_clean`）** | 按需开启 | 刮削明确失败后的兜底策略（不会静默伪造成功） |

> **NGi 原生精准链接环境变量**：生产部署使用 NGi 管道时，通过容器环境变量配置 `CNMUSE_NGI_ENABLED=staged`、`CNMUSE_NGI_URL`、`CNMUSE_NGI_SOURCE_PREFIX`、`CNMUSE_NGI_OUTPUT_ROOTS`、`CNMUSE_PUBLICATION_OUTPUT_ROOT` 等参数，保持只读挂载 `/app/ngi_tasks` 与读写挂载 `/app/publication_output`。

---

## 四、Emby 媒体库对账

| 设置项 | 推荐值 | 说明 |
| --- | --- | --- |
| **启用 Emby（`emby_enabled`）** | 开启 | 开启后通过 Emby API 全量分页对账真实收录状态 |
| **Emby 地址与 API Key** | 内网地址 + API Key | 可另填 `emby_public_url` 用于浏览器一键直达影片页 |
| **自动对账与间隔（`emby_auto_sync` / `emby_sync_interval_minutes`）** | 开启 / `10` 分钟 | 定时同步 Emby 入库状态，驱动 `待 Emby 入库 → 已入库` 闭环 |

---

## 五、定时调度与过滤规则

| 设置项 | 默认值 | 说明 |
| --- | --- | --- |
| **总调度开关（`scheduler_enabled`）** | `true` | 关闭后暂停所有定时任务（升级维护前会自动暂停并在完成后恢复） |
| **自动推送下载（`auto_push_download`）** | `true` | 发现订阅艺人符合起始日期的新单片时，自动提交 CD2 离线转存（合集、多链接、共享磁链、重复条目均会自动拦截转人工） |
| **艺人名录更新间隔（`actor_update_interval_hours`）** | `24` 小时 | 定期刷新源站艺人列表 |
| **关注作品同步间隔（`video_sync_interval_hours`）** | `4` 小时 | 定期扫描已关注艺人的新作 |
| **订阅全量对账间隔（`subscription_reconcile_interval_hours`）** | `24` 小时 | 兜底补漏历史页面 |
| **标题关键词黑名单（`keyword_blacklist`）** | `预告,花絮,解说` | 命中黑名单关键词的新作品不自动推送 |
| **关注时立即同步（`sync_on_subscribe`）** | `true` | 在艺人名录刚点关注时立即排队抓一次 |

---

## 六、消息通知渠道

支持 **Bark / 企业微信 / Telegram / 飞书 / 钉钉 / Server 酱** 六种推送通道：
- 勾选「启用通知」并选择通道类型，填入对应 Key / Token / Webhook URL 后点击「测试通知」验证；
- Telegram 渠道额外支持自定义 5 类事件的 HTML 消息模板（下载推送、订阅更新、刮削成功、清理整理、失败兜底），留空则使用内置美观模板。
