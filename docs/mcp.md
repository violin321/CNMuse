# CNMuse MCP 与对话 Skill

CNMuse 提供可选的桌面 **stdio MCP 服务**，用于对话查询艺人、作品状态、待审核事项与后台任务；可配置开启只发现作品的艺人扫描。客户端启动 `cnmuse_mcp.py`，由它登录现有 CNMuse HTTP API。这个进程不加载数据库、调度器或 Web lifespan，不创建第二个队列 worker。

MCP 提供功能入口；`.agents/skills/cnmuse/SKILL.md` 提供对话工作方法。业务门禁仍由 CNMuse 服务端执行，Skill、工具说明与 annotations 都不是权限校验。第一版面向能启动本地进程的桌面客户端；远端 CNMuse 可以通过 HTTPS 连接。纯云端客户端需要另做带完整鉴权的 Streamable HTTP 服务，不能直接使用这个 stdio 配置。

## 安装与私有连接配置

Web 服务保持原有安装方式。MCP 依赖单独维护，不加入 `requirements.txt`；也可以为桌面适配器建独立虚拟环境：

```bash
python3.11 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements-mcp.txt
cp .mcp.env.example .mcp.env
```

编辑 `.mcp.env`：设置 `CNMUSE_MCP_BASE_URL` 及控制台实际账号密码 `CNMUSE_MCP_USERNAME/PASSWORD`。账号密码不会通过工具参数传入；适配器通过现有 CSRF 登录表单取得会话 Cookie。未配置账号的本机开发服务可以留空。远端连接默认要求 HTTPS；可信内网 HTTP 可显式设置 `CNMUSE_MCP_ALLOW_HTTP=true`。TLS 校验始终开启，不自动跟随跳转、不使用环境代理、不自动重试超时请求。

`.mcp.env` 已被 Git 和 Docker 构建上下文排除。适配器默认只读进程环境，只有指定 `--env-file` 才读文件，不会自动读取项目运行用的 `.env`。

本版使用官方 MCP Python SDK `mcp==1.30.0` 的 1.x API。SDK 主版本单独固定，升级到 2.x 时需按迁移文档重新验证。Python 3.11+；本地验证使用的 Python 版本以验证记录为准。

## 控制台设置入口与一键配置

登录 CNMuse Web 控制台后，可在「系统设置」中的「AI 对话与 MCP 接入」卡片查看当前接入状态：
- **环境检测**：点击「环境检测」即可测试本地适配器脚本 `cnmuse_mcp.py`、Skill 文件与 Python `mcp` 依赖库的就绪状态。
- **一键复制配置**：系统根据当前运行环境和路径，自动生成 **Codex (TOML)** 与 **Claude Desktop (JSON)** 配置文件模板，支持直接复制。
- **折叠使用指南**：可在页面内直接展开查看 7+1 项工具的对话示例与参数约束。

## 接入 Codex

在 Codex 的 MCP 设置中添加自定义 stdio server；也可以将 [配置示例](mcp-codex.example.toml) 或下面一段合并进你自己的配置。替换三个绝对路径；示例不包含密码：

```toml
[mcp_servers.cnmuse]
command = "/absolute/path/to/CNMuse/.venv-mcp/bin/python"
args = ["/absolute/path/to/CNMuse/cnmuse_mcp.py", "--env-file", "/absolute/path/to/CNMuse/.mcp.env"]
startup_timeout_sec = 30
tool_timeout_sec = 60
```

保存并重启该 MCP server。已有配置使用进程环境时，也可配置 `env_vars` 转发 `CNMUSE_MCP_BASE_URL`、`CNMUSE_MCP_USERNAME`、`CNMUSE_MCP_PASSWORD`、`CNMUSE_MCP_ENABLE_SCAN` 和 `CNMUSE_MCP_ALLOW_HTTP`。

项目 Skill 位于 `.agents/skills/cnmuse/`，Codex 在本仓库中可自动发现。必要时在新对话中显式使用 `$cnmuse`；若没有显示，重启客户端。Skill 是按任务加载，并非每轮完整加载。其他客户端应按自身 Skill 支持导入同一目录；不支持 Skill 的客户端仍可获取 MCP 初始化说明和 `cnmuse://guide` 资源。

其他支持 stdio 的客户端可以使用以下连接对象；具体配置文件位置由客户端决定：

```json
{
  "mcpServers": {
    "cnmuse": {
      "command": "/absolute/path/to/CNMuse/.venv-mcp/bin/python",
      "args": ["/absolute/path/to/CNMuse/cnmuse_mcp.py", "--env-file", "/absolute/path/to/CNMuse/.mcp.env"]
    }
  }
}
```

## 工具与工作方式

| 工具 | 用途 |
| --- | --- |
| `cnmuse_search_actors` | 按名称/已确认别名搜索艺人，返回 ID、订阅、计数和分页 |
| `cnmuse_get_actor` | 艺人身份来源、订阅范围统计和最近扫描/同步任务 |
| `cnmuse_get_intake_summary` | 当前订阅范围或整个片库的阶段汇总 |
| `cnmuse_list_works` | 按关键字、艺人、阶段筛选并分页查作品 |
| `cnmuse_list_review_pending` | 待人工处理、冲突、失败和结果不确定的作品 |
| `cnmuse_get_work_status` | 完整番号的状态、任务、转存尝试与候选名称 |
| `cnmuse_get_job` | 后台任务状态与有限结果计数 |
| `cnmuse_scan_actor` | 可选：为已确认艺人身份组的每个来源排队扫描作品 |

所有结果支持 `response_format=json/markdown`，JSON 还提供 MCP `structuredContent`。列表返回 `total/page/limit/has_more/next_page`，每页最多 50 条。结果过大时明确标记截断并要求从第 1 页以更小 `limit` 重查，不能把截断页当完整结果。输出仅保留任务所需字段，不转发原始磁链、签名 URL、路径、配置、任务 payload 或可能含凭据的远端错误。

示例问题：

- “查一下测试甲订阅日期范围内还有哪些作品没处理完，分别卡在哪里。”
- “TEST-001 下载完了吗？区分接收任务、落盘、刮削核验和 Emby 入库证据。”
- “列出需要人工审核的影片，先告诉我原因。”

`scope=subscription` 只统计订阅日期范围内已经发现的本地作品；查所有本地作品使用 `scope=all`。数据是持久化快照，`snapshot_at` 是服务本地时间，`observed_at` 是适配器 UTC 查询时间；都不等于刚刚请求了外部 CD2/Emby。未知实时进度返回 `null`，不推断百分比或 ETA。

## 开启只发现作品的扫描

将 `.mcp.env` 的 `CNMUSE_MCP_ENABLE_SCAN` 改为 `true`，重启 MCP server 后出现扫描工具。它使用本次新增的鉴权接口 `POST /api/actors/{actor_id}/scan` 和独立的 `scan_actor` 任务类型；后台固定 `auto_push=False`，不复用会转存的 `/api/actors/{name}/sync`。

对话示例：“扫描测试甲最新两页作品，先不要转存。”助手先确认搜索结果中的艺人 ID，再提交扫描。相同来源的活动扫描去重；返回的 `jobs[].id` 用于查询最终结果。扫描支持最多 50 页，不承诺完整历史扫描。服务端须更新到包含新接口的代码版本；旧服务的查询功能仍可使用。

扫描会访问来源站并更新本地作品记录。CNMuse 已启用的独立定时对账/自动转存策略继续有效，所以“不推送”仅描述这次扫描任务，不表示暂停整个系统。多候选主片选择、共享资源分配、发布、身份合并、重试、删片和配置修改仍通过现有控制台处理。

## 验证

```bash
python -m pip install -r requirements-dev.txt -r requirements-mcp.txt
python -m unittest discover -s tests -p 'test_cnmuse_mcp.py' -v
python -m unittest discover -s tests -p 'test_hardening.py' -v
python -m unittest discover -s tests -p 'test_actor_identity_api.py' -v
python -m unittest discover -s tests -p 'test_workbench.py' -v
```

测试使用临时 SQLite、ASGI 内存传输与 SDK 内存/stdio 客户端，覆盖真实登录和协议消息、不连接生产 NAS。Skill 可用 `skill-creator` 的 `quick_validate.py` 校验。`tests/fixtures/cnmuse_mcp_evaluation.xml` 是针对 `test_cnmuse_mcp.py` 固定数据集的对话评估题，不应拿生产数据验证固定答案；运行模型评估需要另行提供评估环境和模型凭据。

2026-10-27 本地验证：Python 3.14 环境下 13 项 MCP 测试、1 项源码打包测试、34 项鉴权/队列测试、9 项艺人身份 API 测试及 41 项工作台测试通过；Python 3.11.3 的独立依赖环境完成真实 stdio 初始化与 7 个只读工具发现。Skill 校验通过，10 个评估题的参考答案已通过固定数据和真实 MCP 调用核验。尚未连接生产 NAS、调用真实来源扫描或在实际聊天客户端验收，也没有执行收费模型对话评估。

规范参考：[MCP 协议](https://modelcontextprotocol.io/specification/latest)、[官方 Python SDK 1.x](https://py.sdk.modelcontextprotocol.io/v1/)、[Codex MCP 配置](https://developers.openai.com/codex/mcp/)、[Codex Skill 发现与结构](https://developers.openai.com/codex/skills/)。
