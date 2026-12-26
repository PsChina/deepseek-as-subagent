# deepseek-as-subagent

[English](README.md) · **简体中文**

[![Python](https://img.shields.io/badge/python-3.10--3.13-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/PsChina/deepseek-as-subagent?style=social)](https://github.com/PsChina/deepseek-as-subagent)
[![Glama MCP server](https://glama.ai/mcp/servers/PsChina/deepseek-as-subagent/badges/score.svg)](https://glama.ai/mcp/servers/PsChina/deepseek-as-subagent)
[![MCP](https://img.shields.io/badge/protocol-MCP-purple)](https://modelcontextprotocol.io/)
[![Mentioned in Awesome MCP Servers](https://awesome.re/mentioned-badge.svg)](https://github.com/punkpeye/awesome-mcp-servers)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey)](https://github.com/PsChina/deepseek-as-subagent)

> 让 DeepSeek 或你自己的 OpenAI-compatible 本地模型，在 Claude Code / Codex CLI / Antigravity 里作为**真正的 sub-agent**运行。
> 主 Agent 保留主对话、规划、判断与验收；所选模型获得自己的工具循环，负责执行型工作。
> Coding API 使用工作区受限写入和有界 `trusted_host` Bash；独立只读 API 提供不执行命令的纯文件分析。

### 完整 coding 委派

```text
       Claude / Codex（主 Agent）
         ├─ 普通 coding → delegate_to_deepseek
         └─ 方向可能变化的 coding 任务
                           → start_deepseek → job_id
                                              ├─ send_deepseek_message(job_id, ...)
                                              ├─ get_deepseek_status(job_id)
                                              ├─ cancel_deepseek(job_id)
                                              └─ get_deepseek_result(job_id)
         ▼
       所选模型 coding sub-agent
         │  Read / Write / Edit / Bash / Glob / Grep / NotebookEdit
         │  在工作区内自主读取、修改、运行和测试
         ▼
       结果返回主 Agent
       主 Agent 抽样检查改动 / 测试后再汇报
```

Coding Bash 默认在可信宿主机上以 `cwd=workspace` 运行（`trusted_host`，有界且隔离凭证）；
如需 OS/容器级隔离，可在 `config.json` 中显式配置 `bash_sandbox`（`auto` / `sandbox_exec` / `bwrap` / 固定 `@sha256` 的 `docker`）。

### 只读分析委派

```text
       Claude / Codex（主 Agent）
         ├─ 普通只读分析 → delegate_to_deepseek_readonly
         └─ 方向可能变化的只读分析任务
                           → start_deepseek_readonly → job_id
                                                       ├─ send_deepseek_message(job_id, ...)
                                                       ├─ get_deepseek_status(job_id)
                                                       ├─ cancel_deepseek(job_id)
                                                       └─ get_deepseek_result(job_id)
         ▼
       所选模型只读 sub-agent
         │  Read / Glob / Grep
         │  自主阅读、搜索、review 和静态分析
         ▼
       分析结果返回主 Agent
       主 Agent 核验结论
```

### 受任务契约约束的委派

可选的 Task Contract 为单次委派增加工具权限、工作区相对读写范围，以及工具调用次数和文件变更字节预算。项目提供四个显式的契约版同步 / 后台入口。传入契约后会禁用模型侧交互式 Bash；文件路径在工具分发时检查，并在底层解析出规范路径后再次检查。调用方只能增加敏感路径拒绝规则，不能移除内置规则。

契约版结果会返回结构化交接报告，包含策略检查、资源用量、变更摘要和宿主机实际回读证据。传入可选的 `verification`（`run_success_checks`、`sandbox`、`timeout_seconds`、`max_repair_attempts`）后，宿主机可在沙箱内自动执行 `constraints.success_checks`，失败时将有界错误尾部回灌模型进行自动修复并复验（通过标记 `overall_status="checks_passed"`）；未传 `verification` 的旧契约保持摘要不变且 `success_checks` 为 `not_run`。完整 schema、入口、执行边界和限制见 [Task Contract 文档](docs/task-contract.md)。

## 快速开始

```bash
git clone https://github.com/PsChina/deepseek-as-subagent.git
cd deepseek-as-subagent
# 先审查 install.sh 与 requirements.lock，再执行：
./install.sh
```

需要先安装 Python 3.10–3.13。安装器不会把远程 bootstrap 脚本直接
传给 shell，依赖统一从 `requirements.lock` 按版本和 hash 校验安装。
之后会注册 MCP server，把 skill + `/ds` 命令复制到受保护的 generation，
不会修改 shell 启动文件。helper 在核心注册提交后尽力部署；遇到外来目标会保留并告警。

使用 DeepSeek 官方 API 时，POSIX 在 `~/.deepseek-mcp/config.json` 配置 key；
Windows 设置 `DEEPSEEK_API_KEY` 环境变量。本地 loopback OpenAI-compatible
服务不需要 DeepSeek key。然后运行 `claude`，例如：

```text
/ds 检查当前工作区并总结代码结构
```

升级时会先验证现有运行配置。coding 默认使用 `trusted_host`（可通过 `bash_sandbox` 切换 OS/容器沙箱）；只读 API
固定只使用 Read/Glob/Grep，不依赖容器运行时。

Codex 和其它 MCP 客户端见下方安装说明。

## 和普通 DeepSeek MCP 有什么不同？

很多 DeepSeek MCP 只暴露一次模型调用。主 Agent 仍然需要自己读文件、整理上下文、再把内容喂给模型，因此只省“思考”成本，不省“读写执行”成本。

本项目为配置的模型提供**完整 agent loop**：工具调度、文件 I/O、coding 时的命令执行与多轮推理都由模型自己完成。主 Agent 可以直接把一个完整逻辑单元交出去，再拿结果回来验收。

## 包含什么

- **MCP server**（Python，stdio）
- **真 SSE 流式与实时进度**：DeepSeek 官方端点默认启用 `stream=true`（服务端返回普通 JSON 时自动兼容回退），实时把思考/输出/工具规划字符进度同步到 MCP `report_progress` 与 `get_deepseek_status` 的 `live_progress`
- **按槽位多 Provider 路由与真实成本账本**：支持 `flash_base_url` / `pro_base_url` 与 `*_api_key_env`（如本地模型跑 Flash + 官方云端跑 Pro，严格防密钥泄漏）；官方 DeepSeek 调用自动核算 Peak/Off-Peak 估算费用与前缀缓存节省额
- **编码工具增强、长上下文压缩与宿主机 Diff 摘要**：支持 `Read(numbered=true)`、原子批量 `Edit(edits=[...])` 与近似行号提示、`Grep(ignore_case, context_lines, files_only)`、保留 `reasoning_content` 的高水位工具输出折叠，以及宿主机独立采集的 `[deepseek-mcp diff]`
- **Git Worktree 隔离与同仓库多任务并行**：新增 `delegate_to_deepseek_in_worktree`、`start_deepseek_in_worktree`、`list_deepseek_worktrees`、`remove_deepseek_worktree`，在同一仓库上安全并发运行多个隔离分支子代理
- **OS/容器级 Bash 沙箱与 Task Contract 自动验收自愈**：可选 `bash_sandbox`（`trusted_host` | `auto` | `sandbox_exec` | `bwrap` | `docker` + `@sha256` 固定镜像）以及 Task Contract 可选 `verification.run_success_checks` + `max_repair_attempts` 自动修复闭环
- **原生多模态图片输入**：支持 `images=[...]` 附带最多 4 张工作区 PNG/JPEG/GIF/WebP 图片或由模型 `Read` 直接看图（魔数校验 + 落盘会话自动剥离 base64）
- **coding 与只读委派**：`delegate_to_deepseek` / `delegate_to_deepseek_readonly`
- **后台可控任务**：`start_deepseek` / `start_deepseek_readonly` 与共用控制 API
- **Flash / Pro 模型路由**：主 Agent 只选稳定档位，用户在配置里控制真实 provider 模型名
- **DeepSeek 本地 agent loop**（`agent_loop.py`）
- **固定 capability API**：coding 为 Read / Write / Edit / Bash / Glob / Grep / NotebookEdit；只读为 Read / Glob / Grep
- **Bash 执行**：通过 tool-child 边界运行有界且隔离凭证的 `trusted_host`
- **工作区路径边界**：文件工具拒绝指向工作区外的符号链接
- **跨进程执行租约**：多个 MCP server 也不能同时对同一工作区执行 DeepSeek
- **Write / Edit / NotebookEdit 的崩溃安全 mutation journal**：每次委派前自动清理一致或被后续编辑覆盖的记录，分歧记录（`uncertain`）先归档到 `discarded-mutations.jsonl` 再清理，不阻塞连续委派；`trusted_host` Bash 的改动不进入 journal
- **可追溯与可续做的子代理会话**：支持 `conversation_id` / `label` 对话隔离、纯只读 `list_deepseek_sessions`、`view="trace"` 轻量轨迹、能力固化的 `resume_deepseek` / `resume_deepseek_readonly` 续做、7 天无损 gzip 压缩归档、宿主删对话精准同步与 `delete_deepseek_sessions` 显式清理（可用 `DEEPSEEK_SESSIONS=off` 关闭录制）
- **显式网络重试策略**：关闭 OpenAI SDK 内层重试，避免代理/TLS timeout 环境下出现重试叠加
- Claude Code 的 skill 与 `/ds` 命令；临时禁用请运行 `DEEPSEEK_MODE=off claude`

## 兼容性

委派入口新增可选参数 `model="flash" | "pro"`（默认 `flash`）和可选 `images=["path/to/shot.png"]`（最多 4 张工作区 PNG/JPEG/GIF/WebP 图片）。旧调用不传这些参数时仍然合法。
后台任务、Git worktree、契约自动验收、会话追溯/续做与恢复工具均为增量能力；mutation
journal 改为委派前自动清理并归档分歧记录，不再阻断连续委派。
健康检查和错误文本包含更明确的诊断信息，不承诺逐字节不变。Provider 使用
OpenAI-compatible Chat Completions API，也包括 DeepSeek 的
[兼容端点](https://api-docs.deepseek.com/api/create-chat-completion/)。
本地 Python 模块签名属于实现细节，不作为稳定公共 API。

## 安装

### Claude Code（默认）

```bash
git clone https://github.com/PsChina/deepseek-as-subagent
cd deepseek-as-subagent
./install.sh
```

然后在 POSIX 编辑 `~/.deepseek-mcp/config.json`；Windows 仅设置
`DEEPSEEK_API_KEY` 环境变量。

### Codex CLI

```bash
git clone https://github.com/PsChina/deepseek-as-subagent
cd deepseek-as-subagent
bash adapters/codex/install.sh
```

详细安装、自动派工策略和后台 job 使用方式见 [adapters/codex/README.md](adapters/codex/README.md)。

Claude 和 Codex 安装器都会新建隔离运行时，验证配置与 MCP 协议后才切换宿主
注册，并保留当前 generation 与一个上一代 generation 供故障恢复。手工安装时，
如果要启用文件写入工具，Python 运行时必须放在委派工作区之外；不安全的目录布局
会在启动时被拒绝。
两个安装器都会串行化 install/uninstall 事务；若进程被强杀，会故意留下
fail-closed 空锁。只有确认没有安装/卸载进程后才应人工删除该锁。

### Antigravity

参见 [adapters/antigravity/README.md](adapters/antigravity/README.md) 了解 stdio MCP 注册、`conversation_id` 隔离与 `sync-deleted` 宿主生命周期同步配置。

### Cursor / Cline / Claude Desktop / 其它 MCP 客户端

MCP server 本身与客户端无关。先用 `pip --require-hashes` 安装
`requirements.lock`，再禁用依赖解析安装本项目，最后把客户端 MCP
配置指向生成的 `deepseek-mcp` 入口。

## 使用

先按任务的**整个预期生命周期**选择能力。只有任务的每一步都只是用 Read、Glob、
Grep 做静态文件分析、且不执行任何命令时，才选择只读；只要任何阶段可能需要 Bash、
测试、build、lint、Git、运行程序、依赖操作、工作区修改，或无法确定是否只读，就选择
coding。

### 1. 普通同步委派

任务不需要中途干预时，按能力直接使用同步 API：

```text
delegate_to_deepseek(task, context, model="flash")
delegate_to_deepseek_readonly(task, context, model="flash")
```

`model` 是可选参数，只允许 `flash` / `pro`。普通任务省略即可，默认 Flash；复杂 debugging、
架构级推理、困难多文件推理，或 Flash 已明显不足时才显式选择 Pro。主 Agent 不直接传真实
provider 模型名。

前者用于 coding、Bash、测试或任何可能写工作区的任务；后者只用于静态文件分析。
MCP 请求会一直保持到 DeepSeek 完成。

### 2. 后台可控委派

对于较长、可能需要中途加指令或停止的任务，先选择对应的后台 API，随后两类
job 都使用同一组控制接口：

```text
start_deepseek(task, context, model="flash") / start_deepseek_readonly(task, context, model="flash") -> job_id
send_deepseek_message(job_id, message)
get_deepseek_status(job_id)
cancel_deepseek(job_id)
get_deepseek_result(job_id)
```

两个 `start_*` API 都会很快返回，DeepSeek 在后台 worker 中继续执行，因此同一个 MCP session 后续还能继续发送控制请求。steering 只能更新任务指令，不能改变该 job 已冻结的工具、Bash 可用性或模型档位。

如果 readonly job 后续需要执行命令或修改工作区，应取消或结束它，再用
`start_deepseek` 新建 coding job；steering 不能升级既有 readonly job。

steering 会在模型 / 工具操作之间的安全点生效。cancel 会立即唤醒 API retry backoff，并及时终止正在进行的 provider 或本地工具子进程。

如果新 steering 在 DeepSeek 已经规划出 tool call、但某个旧 tool call 尚未真正执行时到达，该旧 tool call 会被跳过，DeepSeek 下一轮直接按最新指令重新规划。

### 并行 Git worktree 与多模态输入

每个规范化工作区同一时间只允许一个 DeepSeek execution，包括由不同 MCP server 进程启动的执行。如需在同一 Git 仓库并发运行多个独立开发任务，或把改动隔离到独立分支审查，可使用受管 worktree 入口：

```text
delegate_to_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", keep_worktree=True, images=None)
start_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", images=None) -> job_id
list_deepseek_worktrees()
remove_deepseek_worktree(worktree_id, delete_branch=False, force=False)
```

Worktree 存放在 `~/.deepseek-worktrees/` 下的独立 `deepseek/<id>` 分支上；活跃租约未释放时删除会被 fail-closed 拒绝。所有委派入口均支持 `images=["ui.png"]` 附带最多 4 张工作区图片（或由模型直接 `Read` 工作区图片），落盘会话时自动剥离原始 base64。

后台任务运行期间，`get_deepseek_status(job_id)` 会返回基于 SSE 流式遥测的实时 `live_progress`（`phase`、`reasoning_chars`、`content_chars`、`turns`、`tool_calls`、`tokens`）。

这个租约只协调 DeepSeek MCP execution，无法阻止主 Agent、IDE、用户或其它本地进程修改工作区。coding 后台 job 运行期间，主 Agent 应优先通过 steering、status 或 cancel 控制该 job，不要同时独立修改同一工作区；等 job 进入终态后再恢复主 Agent 侧写入。后台 job ID 与结果只在当前 MCP session 内有效，关闭宿主前应先取回结果。

### 3. 会话追溯与续做

每次委派（包括失败与取消）都会以 owner-only 权限将元信息与对话历史持久化到
`~/.deepseek-mcp/sessions/`（设置 `DEEPSEEK_SESSIONS=off` 可关闭）。响应末尾会附带
`[deepseek-mcp session] <session_id>`，后台任务复用 `job_id`：

```text
list_deepseek_sessions(limit=20, conversation_id="", label="", include_other=False)
get_deepseek_session(session_id, view="meta", include_messages=False, tail=20, max_chars=2000, conversation_id="", allow_cross_conversation=False)
resume_deepseek(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)
resume_deepseek_readonly(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)
delete_deepseek_sessions(session_ids=None, conversation_id="", label="", older_than_days=0, archived_only=False, dry_run=False, allow_cross_conversation=False)
```

- **对话归属与能力隔离**：主 Agent 传入 `conversation_id` 与可选 `label`（如子仓库名；Codex/Claude 等已绑定会话环境变量时自动读取）；`list_deepseek_sessions` 为纯只读且默认只列出本对话，`get_deepseek_session` / `resume_deepseek*` / `delete_deepseek_sessions` 默认拒绝跨对话访问（显式接力传 `allow_cross_conversation=True`），且 `resume_deepseek` 与 `resume_deepseek_readonly` 严格固化 coding 与 readonly 能力边界。
- **轻量追溯与上下文健康**：优先使用 `get_deepseek_session(..., view="trace")` 获取精简动作流、`files_read`/`files_modified` 与 `context_health`（运行中同样实时可读）。
- **默认无损压缩、宿主同步删对话才删**：7 天后自动无损 gzip 压缩为 `.messages.json.gz`（仍可无缝追溯和续做），**不按时间或条数静默删除**，**归档（Archive）主对话也不会删除子会话**；通过 `deepseek-mcp sync-deleted`（在 MCP 启动后台 GC 及 Antigravity / Claude Code `SessionStart` hook 时自动触发）精确同步 **已确认在 Antigravity / Codex / Claude Code 中彻底删除的主对话**（不确定归属或探活失败绝不误删），也可手动调用 `delete_deepseek_sessions`（支持 `dry_run=True` 预览）清理。如需开启自动过期/淘汰，可配置 `DEEPSEEK_SESSION_TTL_DAYS` / `DEEPSEEK_SESSION_AUTO_DELETE=on` 及 `DEEPSEEK_SESSION_MAX_MB`；同时自动清理陈旧空 `transactions/*/` 目录并在 2MB 时用跨进程文件锁轮转 `discarded-mutations.jsonl`。

### 4. mutation 恢复

通过 `Write`、`Edit`、`NotebookEdit` 提交的 mutation 会在 commit 前写入持久
journal。`trusted_host` Bash 不经过这套事务 journal，它可以直接修改、重命名、
删除或生成工作区文件，这些变化不会出现在 `get_deepseek_recovery` 中。如果 coding
任务中 Bash 可能已经执行后发生取消、断连或异常中断，应先独立检查工作区状态再继续
或重试。委派本身不会被 journal 记录阻断：每次新委派前会自动清理一致（`committed`、
`not_committed`）及已被同一文件后续编辑覆盖（`superseded`）的记录；若文件在运行后被
其它进程修改导致状态分歧（`uncertain`），相关记录会先追加归档到
`~/.deepseek-mcp/discarded-mutations.jsonl` 再清除。需要显式核验时仍可调用：

```text
get_deepseek_recovery()
# 逐项核验实际文件
acknowledge_deepseek_mutations(transaction_ids)
```

手动确认接口仍然只接受状态一致的记录，拒绝 `uncertain` 记录。恢复操作不依赖有效的
DeepSeek API key，也不会删除或回滚工作区文件。

### Claude Code 辅助入口

- `delegate_to_deepseek` / `delegate_to_deepseek_readonly` —— Claude 自动选择 capability 与 Flash/Pro 档位
- `/ds <task>` —— 强制同步委派
- `pure` —— 本次 Claude 会话禁用 DeepSeek

## 网络重试

项目显式设置 connect/read/write/pool timeout，并在创建 OpenAI-compatible client 时设置：

```text
max_retries=0
```

重试只由项目自己的 `_call_with_retry()` 负责，只对网络错误、429 和 5xx 做有限外层重试。这样可以避免“SDK 内层重试 × agent loop 外层重试”导致一次 TLS handshake timeout 被放大成多轮长等待。

## 委派什么时候最划算

委派决策最好发生在主 Agent 大量读源码之前，否则主 Agent 和 DeepSeek 会重复读取同一批文件。

适合：
- ✅ 多文件实现、机械重构、补测试
- ✅ 日志扫描、ETL、批量转换
- ✅ 明确、可独立验收的完整逻辑单元

不适合：
- ❌ 极小修改，派工开销反而更大
- ❌ 跨领域架构、模糊根因分析、安全敏感判断

## 架构

```text
┌─────────────────────────────────────────────────────────────────┐
│  Claude Code / Codex CLI（主 Agent）                            │
│    ↓ stdio（本地 MCP）                                         │
│  deepseek-as-subagent（Python MCP 进程）                        │
│    ├─ 同步 delegate                                             │
│    └─ 可 steering 的后台 job manager                            │
│         ↓                                                       │
│       coding agent loop + 工作区受限工具                         │
│    ↓ 配置的 OpenAI-compatible API                               │
│  DeepSeek API 或本地 endpoint                                   │
└─────────────────────────────────────────────────────────────────┘
```

本项目不引入第三方代理或云中转。委派任务、模型消息，以及 agent 选择读取的文件/工具输出会发送到配置的 OpenAI-compatible API；只应委派该端点获准接收的数据。

## 配置

`~/.deepseek-mcp/config.json`：

```json
{
  "api_key": "sk-...",
  "flash": "deepseek-flash",
  "flash_reasoning_effort": "high",
  "pro": "deepseek-v4-pro",
  "pro_reasoning_effort": "high",
  "_reasoning_effort_options": ["provider-default", "none", "low", "high", "max"],
  "max_turns": 50,
  "max_output_tokens": 16384,
  "max_total_tokens": 1000000,
  "max_run_seconds": 18000,
  "stream": true,
  "bash_sandbox": "trusted_host",
  "allowed_tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep", "NotebookEdit"]
}
```

可选高级配置字段：
- **按槽位混合路由**：`flash_base_url`、`pro_base_url`、`flash_api_key_env`、`pro_api_key_env`（以及仅限 POSIX 的 `flash_api_key` / `pro_api_key`，Windows 禁止落盘密钥）；HTTP/loopback 槽位绝不继承云端密钥。
- **SSE 流式传输**：`stream`（布尔值；官方 DeepSeek 端点默认自动开启，通用端点默认关闭，可显式覆盖）。
- **OS/容器级 Bash 沙箱**：`bash_sandbox`（默认 `"trusted_host"`，可选 `"auto"`、macOS `"sandbox_exec"`、Linux `"bwrap"` 或 `"docker"` 配合固定 `@sha256` 摘要的 `sandbox_docker_image`），所选后端不可用时 fail-closed。

`flash` 和 `pro` 配置两个 MCP 档位对应的实际模型名。Claude/Codex 仍然只传
`model="flash"` 或 `model="pro"`。

`flash_reasoning_effort` 和 `pro_reasoning_effort` 可配置为 `provider-default`、`none`、
`low`、`high` 或 `max`。字段缺失或设为 `provider-default` 时，不发送 reasoning 参数，
由 provider 使用自己的默认行为。`none` 表示关闭 DeepSeek thinking；其余三档会显式开启
thinking 并使用对应 effort。`_reasoning_effort_options` 只是配置文件里的提示字段，运行时忽略。
新安装器生成的配置会显式把两个槽位都设为 `high`；连接通用本地服务时，请删除这些字段
或将其设为 `provider-default`。

## 本地 / OpenAI-compatible 模型

在现有配置里设置 `base_url` 和模型 ID。公共的 `flash`、`pro` 仍然只是宿主侧的 profile，
两个槽位可以指向同一个模型：

```json
{
  "base_url": "http://127.0.0.1:8080/v1",
  "flash": "your-local-model",
  "pro": "your-local-model",
  "flash_reasoning_effort": "provider-default",
  "pro_reasoning_effort": "provider-default",
  "max_output_tokens": 1024
}
```

支持实现 OpenAI-compatible `/v1/chat/completions` 接口的服务，例如 llama.cpp server、
LM Studio、vLLM、SGLang、Ollama 的兼容端点及其他兼容服务。这些是接口层面的例子；本项目
没有声称测试过每个服务版本或模型。模型服务的 `base_url` 接受合法的 `http://` 和 `https://` 地址，
也支持部署在局域网另一台机器上的服务。普通 HTTP 不加密，只应在本机或可信局域网使用；
不可信网络请优先使用 HTTPS。

修改安装器生成的配置时，要同时替换上面两个推理强度字段。通用 endpoint 不会收到
DeepSeek 专用的 `thinking` 扩展；显式设置推理强度时仅发送 `reasoning_effort`，需要服务支持。
`max_output_tokens` 控制每轮输出上限（1–65536，默认 16384）。启用 `high`/`max` 深度思考时可适当调高；本地上下文较小时应降低此值，
为提示词和累积的工具历史留出空间。

HTTP provider 和 loopback HTTPS endpoint 默认使用 dummy 凭证，不会自动继承
`DEEPSEEK_API_KEY` 或配置文件里的 `api_key`，避免把 DeepSeek 密钥误发给本地或局域网
服务（明文 HTTP 下还是明文）。这类服务需要认证时，请在启动 Claude Code 或 Codex 前
显式设置 `OPENAI_API_KEY`。非 loopback 的 HTTPS 自定义 endpoint 可以使用
`OPENAI_API_KEY`，也可在 POSIX 配置中设置 `api_key`；DeepSeek 官方 endpoint 继续使用
`DEEPSEEK_API_KEY`。Windows 凭证仍只从环境变量读取。

服务至少要支持 `/v1/chat/completions` 和 OpenAI-compatible tool calling，并提供足够容纳委派
任务及工具历史的上下文，且能返回格式合理的结构化 tool call。模型发出工具调用后，agent loop
会继续执行所选的 Read / Write / Edit / Bash / Glob / Grep / NotebookEdit，再把结果发回模型。
同一轮中连续的只读工具调用（`Read`、`Glob`、`Grep`）会按最多 4 个并发执行，写文件与 `Bash` 保持严格串行并记录检查点。
每次委派的 token 预算默认为 1,000,000（可通过 `max_total_tokens` 配置，范围 1–10,000,000），累计所有请求的输入和输出，包括每轮重新发送的历史。
同步委派在客户端提供 `progressToken` 时会尽力发送 MCP 进度通知。
每轮分别对输入和输出取 provider 报告值与本地估算值中的较大者；本地按每 4 个 UTF-8 JSON
字节估算 1 个 token，计入工具 schema，不计 Unicode 转义带来的膨胀。这个估算用于资源
预算兜底，并非精确的 tokenizer。对话历史另有独立的 12 MiB 编码后 JSON 大小限制。
若 endpoint 不返回 usage，这些限制仍然生效；因为 provider 未报告 token 数，返回的 token
计数可能为零。token/历史预算不足时，同步工具结果和 server 日志会显示具体原因。

使用项目已安装的 Python 环境，可以在临时工作区验收真实本地模型：

```bash
python scripts/smoke_local_model.py --base-url http://127.0.0.1:1234/v1 --model your-local-model
```

脚本会验证实际的 Read、Edit、Bash 调用、精确文件内容、验证命令的成功标记、
修改记录核验与确认，以及后续的只读委派；
不会下载模型或修改持久配置。

要进一步验收宿主侧 MCP stdio 调用和主代理向子代理发送消息的流程：

```bash
python scripts/smoke_local_mcp.py --base-url http://127.0.0.1:1234/v1 --model your-local-model
```

脚本使用临时 HOME 和工作区启动当前源码的服务，检查同步编码和只读委派，
核验并确认修改记录，再向 Pro 档后台任务发送随机口令；模型最终回复必须包含该口令。

单独使用 `model` 字段会同时配置两个槽位；不要与 `flash` 或 `pro` 混用。

`allowed_tools` 为兼容已有配置和校验而保留；它不用于为某次委派选择能力。
MCP API 会在加载配置后应用各自固定的 profile。

`max_run_seconds` 是单次委派的硬墙钟上限。默认 18,000 秒（5 小时），
可以显式向上调整，但配置可接受的绝对上限是 172,800 秒（48 小时）。
单次 provider 请求在总预算内仍单独限制为最多 180 秒。
同步委派时，MCP 客户端自身的 tool timeout 必须至少是运行上限再加清理
余量；Codex 安装后的默认值是 18,060 秒（5 小时加 60 秒）。

**工作区根目录**默认跟随启动宿主客户端时的当前目录。它是文件工具的路径边界，
也是 coding Bash 的工作目录；对 `trusted_host` Bash 而言它不是操作系统级沙箱。
要锁定固定路径，可加：

```json
"workspace": "/abs/path"
```

运行时可用环境变量覆盖：`DEEPSEEK_API_KEY`、`OPENAI_API_KEY`、`DEEPSEEK_WORKSPACE`、`DEEPSEEK_MODE=off`。

`delegate_to_deepseek` 与 `start_deepseek` 固定使用完整 coding 工具和有界 Bash（默认 `trusted_host`，也可通过 `bash_sandbox` 切换 OS/容器沙箱）。`delegate_to_deepseek_readonly` 与
`start_deepseek_readonly` 固定只给 Read/Glob/Grep，绝不暴露 Bash，也不依赖
Docker/Podman。

如需“**本地模型跑 Flash + 官方云端跑 Pro**”混合路由，可在配置中按槽位指定端点（HTTP/loopback 槽位绝不继承云端密钥）：

```json
{
  "flash": "your-local-model",
  "flash_base_url": "http://127.0.0.1:8080/v1",
  "flash_reasoning_effort": "provider-default",
  "pro": "deepseek-v4-pro",
  "pro_base_url": "https://api.deepseek.com",
  "pro_api_key_env": "DEEPSEEK_API_KEY",
  "pro_reasoning_effort": "high",
  "bash_sandbox": "auto"
}
```能力由所选 API 固定，而不是由 task 参数或模型请求决定，整个
job 生命周期都不能改变。具体边界见 [SECURITY.md](SECURITY.md)。

## 卸载

Claude Code：`./uninstall.sh`。Codex：`bash adapters/codex/uninstall.sh`。

两个卸载器都只移除自己管理的宿主注册，不会删除项目、DeepSeek 配置/API key、日志或账户。

## 会话持久化（CI 已验收）

保留 JSON/gzip 存储兼容性，通过每会话原生跨进程锁、单调版本与摘要校验保护续做、删除和清理。副作用执行前保存事务 ID 与意图，执行后保存检查点；中途崩溃保留上一份已提交历史。`reconcile_deepseek_session(session_id, expected_revision)` 根据对应事务日志核对结果，不自动重放工具。无日志的外部副作用需要宿主独立核查并明确确认。待恢复会话不会被自动保留策略或宿主同步删除。如果新委派的日志清理将移除匹配证据，系统会阻止委派并要求先核对。显式删除或确认日志仍由操作者决定。Windows 仅在本地机密 DACL 验证通过时保存会话，信任当前用户、SYSTEM 和管理员；Windows 宿主会话删除同步已在 [CI run 48443980317](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48443980317)（`9be7ae2737b4b24f71219d61572323c9a17f652e`，2026-12-10）通过全部九组 Linux、Windows、macOS（Python 3.10–3.12）任务；真实已安装宿主应用仍待现场验收。Codex/Claude 必须在同一本地存储中曾被确认存在，且两次完整缺失扫描至少间隔 60 秒；Antigravity 需要鉴权后的明确 not_found 响应。归档、活跃、待恢复会话受到保护，宿主不可访问不视为删除。

参见 [SQLite 评估与恢复设计](docs/session-consistency-evaluation.md)。现阶段生产路径采用原生锁和兼容的文件格式，SQLite 仍为实验；续做开启新的任务预算，不承诺任意 Bash 副作用的自动精确一次执行。

### 升级与恢复流程

1. 升级前关闭所有旧版 DeepSeek MCP 进程；旧版与新版混合写入不共享新版会话租约协议。
2. 备份私有 sessions 目录。已完成的旧版 JSON 和 gzip 会话可继续读取，在下一次成功保存时升级格式；没有持久检查点的旧版中断会话不自动续做。
3. Windows 使用本地 NTFS 卷并保证目录 ACL 私密；不安全 ACL、重解析点或不支持的卷会被拒绝。如需关闭会话记录，明确设置 `DEEPSEEK_SESSIONS=off`，但未记录的执行无法进行崩溃恢复。
4. 崩溃后先查看 `get_deepseek_session` 和 `get_deepseek_recovery`。存在未决副作用时，使用精确版本号进行核对再续做。宿主独立核查不等于机器验证，不自动重放任意 Bash 副作用。
5. 检查点是副作用执行前及工具返回后的有界完整快照，相同检查点不重复写盘，发布期间保留上一份已提交历史。恢复不重启已崩溃进程，也不继承其旧任务预算。

## 已完成的会话持久化里程碑

- [x] **Windows 会话持久化：** 复用现有安全文件 I/O，验证仅所有者可访问的 ACL 权限。
- [x] **跨进程会话一致性：** 评估 SQLite 共享状态、会话租约与版本校验，防止陈旧续做及误删活跃会话。
- [x] **增量检查点与崩溃恢复：** 持久化安全执行检查点，续做前核对事务日志，避免重复执行已完成的副作用操作。

[实现版本](https://github.com/PsChina/deepseek-as-subagent/commit/ad78ad13fe6354f4b3f4d66409cf29ac5b448951) 的九组跨平台 CI 全部通过，详见 [CI 验收记录](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48361645647) 与 [设计评估](docs/session-consistency-evaluation.md)。生产环境保留原生文件锁与 JSON/gzip 快照；SQLite 仍为实验方案。Windows 信任所有者、SYSTEM 及管理员；任意 Bash 副作用不自动重放。

## License

MIT
