# CNMuse

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

CNMuse 是一个面向自托管媒体库环境的**艺人订阅、影片发现、资源归属审核与入库对账工作台**。它把 **源站发现 → CloudDrive2（CD2）离线暂存 → 人工归属审核 → MDC-NG / NGi 刮削与 NFO 身份核验 → Emby 全量对账 → 多渠道通知** 串成一条可观测、防误覆盖、防重复推送的自动化流水线。

> 本项目不提供影视内容、网盘账号或第三方服务；请遵守所在地区法律及各数据源和服务的使用条款。CD2 接受任务、文件落盘、MDC-NG / NGi 刮削、Emby 入库是四个独立阶段，界面不会将前一步成功等同于最终入库。

---

## 使用指南（Wiki）

完整中文操作手册托管于 **[GitHub Wiki](https://github.com/violin321/CNMuse/wiki)** 与仓库内 [docs/wiki/](docs/wiki/README.md)，同时已内置在网页顶部 **`?` 使用指南** 弹窗中（含脱敏实景操作动图与关键字检索）：

- [01. 系统全景与自动入库流水线](docs/wiki/01-overview-and-architecture.md)
- [02. 入库工作台与文件归属审核实战](docs/wiki/02-workbench-and-review.md)
- [03. 元数据冲突、NGi 异常与排障手册](docs/wiki/03-metadata-conflict-and-troubleshooting.md)
- [04. 艺人名录、影视片库、任务与日志](docs/wiki/04-actors-library-and-tasks.md)
- [05. 系统设置逐项说明与推荐配置](docs/wiki/05-settings-reference.md)
- [工作台人工处理完整手册](docs/manual-review-handbook.md) · [补充视频正式发布](docs/supplement-publication.md) · [MCP 服务与 Skill 接入](docs/mcp.md)

---

## 核心功能（v1.22.3）

- **入库工作台与统一归属审核**：顶部待办胶囊筛选 + 行尾一步直达按钮 + 连续审核队列；支持多主视频正片选择、CD1/CD2 分段排序、独立合集归档、共享磁链跨作品分配、源站“一片双号”标记为重复条目、剩余候选批量标记不要及补充资源（追加/替换/合并分段）正式发布。
- **NGi / MDC-NG 严格核验与证据面板**：CD2 独立暂存区隔离与串行发布锁；可选 NGi 原生精准链接管道与严格 NFO 身份核验，番号不匹配时强制阻断为「元数据冲突」并展示核查证据面板；CD2 空目录自动阶梯退避（`5m → 30m → 6h → 24h`）。
- **艺人订阅与防爆仓护栏**：WordPress REST 完整分页同步与跨源艺人身份合并/拆分；统一订阅护栏同时覆盖定时同步与历史补录，支持订阅起始日期、标题关键词黑名单、单部作品最大关联艺人数（`subscription_max_actors_per_video`）与单轮最大自动推送数（`subscription_max_push_per_run`），拦截项照常建档不推 CD2。
- **原站实时搜索 + 封面与代表作预览**：艺人名录与影视片库均支持点击「搜原站」实时检索未收录的新艺人/新影片（番号精准匹配 + 关键词检索），返回真实全尺寸封面、近期 3 部代表作、本地/Emby 收录状态与原站作品页直达链接，可一键关注或采集转存。
- **多渠道可靠通知与 Telegram 发消息交互**：支持 Telegram、Bark、企业微信、飞书、钉钉、Server 酱、通用 Webhook 7 渠道同时启用与 4 档事件独立路由，内置 Outbox 外发队列与 3 次退避重试（`30s → 120s → 600s`）及手动重发；Telegram 支持封面防社死遮罩（Spoiler）、工作台深链按钮，以及可选开启的长轮询发消息交互（严格 Chat ID 白名单，私聊直接发艺人名或番号即可收到带图确认卡片一键关注/转存，亦支持 `/sub`、`/search`、`/status`）。
- **源站解析防污染加固**：详情页解析器限定严格正文标签容器并设单部最大艺人标签阈值（防源站模板改动把侧边栏标签云写入影片），重解析验证通过时自动剔除过期关联并剥离站点后缀。
- **技术栈**：Python 3.11、FastAPI、SQLite（WAL 单写者模型）、APScheduler；前端为 Vue 3 + Tailwind CSS（构建期静态编译，无运行时 CDN 依赖）。

---

## 快速部署

### 方式一：使用 Docker Hub 预构建镜像（推荐）

支持 `linux/amd64` 与 `linux/arm64` 多架构镜像 `violin321/cnmuse`（详见 [docs/DOCKERHUB.md](docs/DOCKERHUB.md)）：

```yaml
services:
  cnmuse:
    image: violin321/cnmuse:1.22.3
    container_name: cnmuse
    restart: unless-stopped
    init: true
    ports:
      - "${CNMUSE_BIND_IP:-127.0.0.1}:8000:8000"
    volumes:
      - ./data:/app/data
    environment:
      - DATA_DIR=/app/data
      - TZ=Asia/Shanghai
      - CNMUSE_USERNAME=${CNMUSE_USERNAME:?Set CNMUSE_USERNAME in .env}
      - CNMUSE_PASSWORD=${CNMUSE_PASSWORD:?Set CNMUSE_PASSWORD in .env}
      - CNMUSE_WEBHOOK_TOKEN=${CNMUSE_WEBHOOK_TOKEN:-}
      - CNMUSE_COOKIE_SECURE=${CNMUSE_COOKIE_SECURE:-false}
      - CNMUSE_TRUST_PROXY_HEADERS=${CNMUSE_TRUST_PROXY_HEADERS:-false}
```

### 方式二：源码 Docker Compose 构建

```bash
cp .env.example .env
# 编辑 .env：设置账号，并将 CNMUSE_PASSWORD 改为至少 16 位的随机密码
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 cnmuse
```

- 默认仅绑定 `127.0.0.1:8000`；如需经 Tailscale 或局域网访问，在 `.env` 设置 `CNMUSE_BIND_IP=<你的绑定IP>`，外网请置于 HTTPS 反代之后。
- **单实例约束**：CNMuse 使用 SQLite 持久化队列与串行发布锁，**严禁横向扩容多个 Web Worker 或多容器共用同一 `data/`**。
- **可选 FlareSolverr**：默认不启动；仅在源站存在 Cloudflare 挑战且无法直连时通过 `docker compose --profile flaresolverr up -d` 启动，或在设置页填入已有 FlareSolverr 地址。

### 本地开发运行

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
corepack enable && corepack pnpm install --frozen-lockfile
corepack pnpm build:css
python run.py web --host 127.0.0.1 --port 8000
```

---

## 核心配置与环境变量

首次登录后进入 **「系统设置」** 完成来源站点、CD2（务必将暂存目录配置在 MDC-NG 监控树外部）、MDC-NG / NGi、Emby、定时调度护栏与消息通知配置，详见 [05. 系统设置逐项说明与推荐配置](docs/wiki/05-settings-reference.md)。

| 环境变量 | 说明 |
| --- | --- |
| `CNMUSE_USERNAME` / `CNMUSE_PASSWORD` | 首次启动引导账号（密码至少 16 位且不能使用示例值）；在系统设置修改账号后以数据库哈希为准。 |
| `CNMUSE_BIND_IP` | Compose 宿主机监听地址，默认 `127.0.0.1`。 |
| `CNMUSE_COOKIE_SECURE` | 仅当浏览器经 HTTPS 访问时设为 `true`。 |
| `CNMUSE_TRUST_PROXY_HEADERS` | 仅当部署在可信反代之后时设为 `true`。 |
| `CNMUSE_WEBHOOK_TOKEN` | 可选的 MDC-NG 回调共享密钥（优先放 `X-CNMuse-Webhook-Token` 请求头）。 |
| `CNMUSE_VERSION` / `CNMUSE_RELEASE_CHANNEL` / `CNMUSE_BUILD` | 界面与 `/healthz` 展示的版本元数据标记。 |

> **安全边界**：CD2、Emby、Telegram 等服务凭据保存在 `data/madou_crawler.db`，接口不回显明文；但 `data/` 与数据库备份均属敏感资料，请妥善保护，切勿随源码分享。

---

## 手动命令行与测试

```bash
# 手动维护命令（CLI 内置文件锁，生产环境请勿与 Web 队列并发写库）
python run.py update-actors
python run.py sync-actor --actor '示例艺人' --pages 3 --no-push
python run.py sync-subscribed --pages 5

# SQLite 在线快照备份（默认输出到 data/backups/）
sh scripts/backup_sqlite.sh

# 白名单源码安全打包（自动排除 .env、data/、.git/ 并检查敏感值）
python3 scripts/create_source_bundle.py

# 本地隔离回归测试
pip install -r requirements-dev.txt
python -m unittest discover -s tests -q
node --test tests/*.test.cjs
```

---

## 近期版本演进

- **`v1.22.3`**：解析器新增单部最大艺人标签防污染阈值与旧站点后缀剥离；详情页核验重解析自动清理过期 `video_actors` 关联。
- **`v1.22.0 – v1.22.2`**：原站实时搜索新增真实封面与近期 3 部代表作、原站标签页直达；Telegram 搜索返回带防社死遮罩的选片/艺人确认图卡，优先原站单人作品封面防止历史脏关联串图。
- **`v1.21.0 – v1.21.1`**：上线原站实时搜索与单部采集/关注接口，新增 Telegram 长轮询双向发消息交互（支持私聊直搜、`/sub`、`/search`、`/status` 与 30 分钟有界短令牌回调）。
- **`v1.20.0`**：新增统一订阅护栏策略层（关键词黑名单 + 多艺人拼盘上限 + 单轮跨艺人防爆仓配额），定时同步与历史补录双路径一致生效。
- **`v1.19.0`**：升级 7 渠道多通道独立事件路由与轻量 Outbox 退避重试队列，支持批量同步汇总、Emby 真实入库折叠推送、Telegram 防社死遮罩与深链按钮。
- **`v1.18.0 – v1.18.1`**：上线完整中文 Wiki、脱敏实景操作动图、网页内嵌帮助中心与移动端响应式布局优化。
- **`v1.17.0 – v1.17.4`**：完成前后端模块化重构、统一文件归属审核工作台、NGi 证据面板、CD2 空目录阶梯退避与同磁链“一片双号”重复条目标记。

---

## 开源许可证

本项目基于 **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)** 开源发布。你可以自由使用、自托管与修改源码；若对外分发修改版本或衍生作品，须同样以 GPL-3.0 协议开源并保留原作者版权与许可声明。

> 免责声明：本软件按“现状（AS IS）”提供，不附带任何明示或暗示的担保；请遵守所在地区法律法规及所接入数据源/第三方服务的使用条款。
