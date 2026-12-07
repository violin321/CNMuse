# CNMuse

CNMuse 是一套面向自托管媒体库环境的**艺人订阅、影片发现、资源归属审核与入库对账工作台**，支持 `linux/amd64` 和 `linux/arm64`。

源代码：[GitHub · violin321/CNMuse](https://github.com/violin321/CNMuse) · 完整使用手册：[CNMuse Wiki](https://github.com/violin321/CNMuse/wiki)

> 本镜像不包含任何影视内容、网盘账号或第三方刮削服务；请遵守所在地区法律及各服务使用条款。

## 快速部署

创建 `docker-compose.yml`：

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
      DATA_DIR: /app/data
      TZ: Asia/Shanghai
      CNMUSE_USERNAME: "${CNMUSE_USERNAME:?请设置管理账号}"
      CNMUSE_PASSWORD: "${CNMUSE_PASSWORD:?请设置至少16位随机管理密码}"
      CNMUSE_WEBHOOK_TOKEN: "${CNMUSE_WEBHOOK_TOKEN:-}"
      CNMUSE_COOKIE_SECURE: "${CNMUSE_COOKIE_SECURE:-false}"
      CNMUSE_TRUST_PROXY_HEADERS: "${CNMUSE_TRUST_PROXY_HEADERS:-false}"
```

在同目录 `.env` 中设置 `CNMUSE_USERNAME` 与 `CNMUSE_PASSWORD`（至少 16 位随机密码），执行 `docker compose up -d`。默认监听 `127.0.0.1:8000`，远程访问请通过 Tailscale / VPN 或 HTTPS 反向代理。

- **单实例约束**：CNMuse 使用 SQLite WAL 持久化队列与串行发布锁，**严禁横向扩容多个副本或共用同一 `data/` 目录**。
- **数据安全**：`/app/data` 保存配置数据库、服务凭据、任务记录与封面缓存，请做好持久化与私有备份，不要公开分享。
- **可选 FlareSolverr**：仅在源站触发 Cloudflare 挑战且无法直连时按需独立部署，并在网页「系统设置 → 来源站点」填入地址。

## 核心能力

- **全流程入库工作台**：源站发现 → CloudDrive2（CD2）暂存隔离 → 唯一主视频自动放行 / 多视频人工归属审核 → MDC-NG / NGi 串行刮削与严格 NFO 身份核验 → Emby 全量对账。
- **统一文件归属审核**：行尾一步直达 + 连续审核队列；支持正片单选、CD1/CD2 分段排序、合集独立归档、共享磁链跨作品分配、源站“一片双号”重复条目标记、剩余候选批量忽略与补充高清资源发布。
- **艺人订阅与防爆仓护栏**：支持订阅起始日期、标题关键词黑名单、单部作品最大关联艺人数与单轮同步最大自动推送数，拦截项照常建档不推 CD2。
- **原站实时搜索与封面预览**：艺人名录与影视片库支持实时「搜原站」，附带真实封面、近期 3 部代表作、本地/Emby 收录状态与原站链接，支持一键关注或采集转存。
- **多渠道可靠通知 & Telegram 交互**：支持 Telegram、Bark、企业微信、飞书、钉钉、Server 酱、通用 Webhook 七渠道并行路由与 3 次退避重试；Telegram 支持封面防社死遮罩（Spoiler）、工作台深链按钮，以及可选开启的长轮询私聊发消息搜演员订阅/发番号转存（严格 Chat ID 白名单）。
- **内置帮助中心**：网页顶部 `?` 按钮内置图文与动图操作指南，覆盖全部审核卡点、元数据冲突排障与系统设置说明。

## 镜像标签与升级

- **`1.22.3`**：当前稳定发布版（固定版本推荐用于生产部署）。
- **`latest`**：`main` 分支最新自动构建镜像。

升级前请先确认无运行中的后台任务，使用 SQLite 在线备份保护 `/app/data/madou_crawler.db`，然后更新镜像：

```bash
docker compose pull cnmuse
docker compose up -d --no-deps cnmuse
```

升级后核对 `/healthz` 返回版本、登录状态与任务队列，勿为了部署强行中断正在执行的整理/发布任务。

## 许可证

本项目基于 **[GNU GPL v3.0](https://github.com/violin321/CNMuse/blob/main/LICENSE)** 开源发布。
