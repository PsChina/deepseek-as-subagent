---
name: delegate-to-deepseek
description: 默认把中等及以下、批量、重复或机械任务作为完整逻辑单元派给 DeepSeek，并由主 Agent 独立验收。支持 25 个 MCP 工具：同步/后台 coding 与 readonly、隔离 Git worktree 多任务真并行、最多 4 张工作区图片多模态输入（images）、可选 OS/容器级 Bash 沙箱（sandbox_exec/bwrap/docker）与 Task Contract 宿主机自动验收自愈（verification.run_success_checks），以及 SSE 实时进度（live_progress）、Peak/Off-Peak 成本估算与宿主机 [deepseek-mcp diff]。每次委派自动生成带 conversation_id / label 归属隔离的可追溯 session_id，支持 view="trace" 轻量回溯与能力固化的 resume_deepseek / resume_deepseek_readonly 续做以复用前缀缓存；7 天后无损压缩归档、仅在宿主确认主对话已删除或用户要求时清理。适用于批量改文件、扫日志、UI/截图审查、脚本、测试、文档、CRUD、单领域重构、并行独立子任务。用户显式指令、安全、权限、隐私边界和派工后验证不可突破。DEEPSEEK_MODE=off 时跳过。
---

# delegate-to-deepseek — 主 Agent 派工准则

“主 Agent”指负责决策、整合与最终验收的上层 agent。

## 1. 不可突破的边界

- 用户显式要求派 / 不派、指定执行者或执行方式时，优先服从用户。
- 权限、安全、隐私、敏感信息和非授权写入边界不可绕过。
- `DEEPSEEK_MODE=off` 时不要派工。
- DeepSeek 读取的文件内容会发送到配置的 API endpoint；敏感工作区不得派工。
- coding 能力固定为 Read / Write / Edit / Bash / Glob / Grep / NotebookEdit；readonly 固定为 Read / Glob / Grep。不得通过 task、steering 或其它参数提权。
- coding Bash 默认为受边界约束的 trusted-host Bash；用户可在 `config.json` 中显式配置 `bash_sandbox`（`auto` / `sandbox_exec` / `bwrap` / `docker`）启用 OS/容器级沙箱隔离。
- 派工结果必须由主 Agent 独立验证，失败由主 Agent 收口（返回结果附带宿主机观测的 `[deepseek-mcp diff]` 与估算成本；Task Contract 还可显式开启 `verification.run_success_checks` 进行宿主机自检与自愈修复）。
- Write / Edit / NotebookEdit 的事务日志不再阻塞后续委派：一致或已被后续编辑覆盖的记录会在下次委派前自动清理，分歧记录（`uncertain`）会先归档到 `~/.deepseek-mcp/discarded-mutations.jsonl` 再清理；`get_deepseek_recovery()` 与 `acknowledge_deepseek_mutations(...)` 仍保留用于显式复核实际文件。trusted-host Bash 的改动不进入事务日志。

## 2. API 选择

| 需求 | API |
|---|---|
| 健康检查（查看模型槽位、沙箱模式、工具） | `ping()` |
| coding，直接等结果 | `delegate_to_deepseek(task, context="", model="flash", conversation_id="", label="", images=None)` |
| 纯静态文件分析，直接等结果 | `delegate_to_deepseek_readonly(task, context="", model="flash", conversation_id="", label="", images=None)` |
| 受契约约束的 coding / readonly（同步，支持自动验收自愈） | `delegate_to_deepseek_with_contract(task, contract, ...)` / `delegate_to_deepseek_readonly_with_contract(task, contract, ...)` |
| coding，需要 steering / status / cancel | `start_deepseek(task, context="", model="flash", conversation_id="", label="", images=None)` |
| readonly，需要 steering / status / cancel | `start_deepseek_readonly(task, context="", model="flash", conversation_id="", label="", images=None)` |
| 受契约约束的后台 coding / readonly | `start_deepseek_with_contract(task, contract, ...)` / `start_deepseek_readonly_with_contract(task, contract, ...)` |
| 隔离 Git worktree 同步 coding | `delegate_to_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", keep_worktree=True, conversation_id="", label="", images=None)` |
| 隔离 Git worktree 并行后台 coding | `start_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", conversation_id="", label="", images=None)` |
| 列出 / 清理受管 Git worktree | `list_deepseek_worktrees()` / `remove_deepseek_worktree(worktree_id, delete_branch=False, force=False)` |
| 查询后台任务（含实时流式进度 `live_progress`） | `get_deepseek_status(job_id)` |
| 追加/修正后台指令 | `send_deepseek_message(job_id, message)` |
| 取消后台任务 | `cancel_deepseek(job_id)` |
| 获取最终结果 | `get_deepseek_result(job_id)` |
| 列出工作区近期会话（纯只读、默认仅本对话） | `list_deepseek_sessions(limit=20, conversation_id="", label="", include_other=False)` |
| 追溯会话详情与轨迹 | `get_deepseek_session(session_id, view="meta", include_messages=False, tail=20, max_chars=2000, conversation_id="", allow_cross_conversation=False)` |
| 沿已有 coding 会话继续执行新指令 | `resume_deepseek(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)` |
| 沿已有 readonly 会话继续只读分析 | `resume_deepseek_readonly(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)` |
| 核对中断检查点的未决副作用（不重放工具） | `reconcile_deepseek_session(session_id, expected_revision, conversation_id="", allow_cross_conversation=False, independent_host_review=False)` |
| 显式删除已存储的会话 | `delete_deepseek_sessions(session_ids=None, conversation_id="", label="", older_than_days=0, archived_only=False, dry_run=False, allow_cross_conversation=False)` |
| 查询 mutation recovery | `get_deepseek_recovery()` |
| 确认已核验 mutation | `acknowledge_deepseek_mutations(transaction_ids)` |

只读、搜索、review 已存在文件且整个任务不执行命令/写文件时用 readonly；其余或不确定时用 coding。readonly job 后续需要 Bash 或写文件时，结束/取消后重新启动 coding job，不能 steering 提权。

### 高阶能力使用准则

- **多任务并行与 Worktree 生命周期**：多个独立开发子任务需要同时推进，或主工作区已有运行中的 DeepSeek 任务时，改用 `start_deepseek_in_worktree` / `delegate_to_deepseek_in_worktree`（在隔离分支 `deepseek/<id>` 上真并行，互不抢锁）。完成后先用 `list_deepseek_worktrees()` 查看 `git_status` / `diff_stat` 与 `commits_ahead`，决定合回改动后调用 `remove_deepseek_worktree(worktree_id, delete_branch=True)` 清理，避免残留分支与目录；活跃租约未释放前删除会被 fail-closed 拒绝。
- **契约自动验收与自愈**：需要严格限制读写路径或自动跑验收命令时，使用 `*_with_contract` 并在 `contract.verification` 中显式设置 `{"run_success_checks": true, "sandbox": "auto", "timeout_seconds": 60, "max_repair_attempts": 1}`；宿主机在沙箱中自动执行 `constraints.success_checks`，失败会把有界错误尾部回灌模型自动修复并复验。未传 `verification` 的契约保持 `not_run`。
- **多模态图片输入**：涉及截图、UI、架构图审查时，可通过 `images=["path/to/shot.png"]` 附带最多 4 张工作区 PNG/JPEG/GIF/WebP（单张 ≤ 4 MiB，魔数校验），或让模型用 `Read` 直接读取；落盘会话自动剥离原始 base64。
- **实时流式进度巡检**：长耗时后台任务轮询 `get_deepseek_status(job_id)` 时，查看 `live_progress` 的 `phase`（`thinking` / `responding` / `tool_calls`）以及 `reasoning_chars` / `content_chars` 增长情况，区分“正在深度思考”与“真正卡死”。

### 会话追溯与续做

- **归属隔离（防多窗口串台）**：若宿主上下文提供 `Conversation ID`（如 Antigravity），每次调用 `delegate_*` / `start_*` / `list_deepseek_sessions` / `get_deepseek_session` / `resume_deepseek*` 时透传 `conversation_id`（在 Codex CLI 等已绑定会话环境变量的进程中自动读取无需手传）；在多仓库总工作区（如 `~/workspace`）同时传 `label`（如子仓库/主题名 `app-ios/perf`）。`list_deepseek_sessions` 默认只列出本对话会话，`get_deepseek_session` / `resume_deepseek*` / `delete_deepseek_sessions` 默认拒绝跨对话访问或操作，只有明确接力时才传 `allow_cross_conversation=True`。
- **统一 session_id（失败也返回）**：无论成功、失败还是取消，每次委派末尾都会附带 `[deepseek-mcp session] <session_id>`（后台任务复用 `job_id`）。正常对话内直接复用拿到的 `session_id`，`/compact` 后才用 `list_deepseek_sessions` 找回。
- **轻量追溯优先**：验收或排障先调用 `get_deepseek_session(session_id, view="trace")` 查看精简动作流水账与 `files_read` / `files_modified` / `commands_run`，避免直接拉 `view="messages"` 把大段源码倒进主上下文；后台运行中也可实时读取。
- **能力固化与续做准则**：`resume_deepseek` 仅续做 `coding` 会话，`resume_deepseek_readonly` 仅续做 `readonly` 会话，不可跨能力混用。同模块返工/修 lint 单测、同一目标分阶段推进、失败/取消断点接力、或 Flash 不足改用 `model="pro"` 升级时优先续做（复用前缀缓存）；若切换到无关模块、`context_health == "heavy"`（如 `turns >= 20` / `tokens >= 300k` / 已截断）、`readonly` 会话需改代码、或原会话已走偏，则新开 `delegate_*`。
- **自动无损压缩，同步宿主删对话才删**：会话持久化在 `~/.deepseek-mcp/sessions/`（`DEEPSEEK_SESSIONS=off` 可关闭）；7 天后自动 gzip 压缩归档（仍可直接追溯和续做），**不按时间或条数静默清理**，**归档主对话也不删**；通过 `deepseek-mcp sync-deleted`（在 Antigravity / Claude Code `SessionStart` hook 与 MCP 启动后台 GC 时自动触发）仅在确认主对话已被宿主彻底删除时同步清理（未知归属或探测不确定绝不误删），也可手动调用 `delete_deepseek_sessions` 清理（支持 `dry_run=True` 预览；如需按时间/容量淘汰，可设 `DEEPSEEK_SESSION_TTL_DAYS` / `DEEPSEEK_SESSION_AUTO_DELETE=on`）。带 Task Contract 的会话可追溯但不可续做。

## 3. 模型路由

`model` 只允许 `flash` 或 `pro`；不传时使用 `flash`。

- **Flash：强前沿 coding-agent 档，默认主力。** `deepseek-flash` 对应 [DeepSeek-V4.1-Flash-1214](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214)（2026-12-14 发布，1M 上下文 / 384K 最大输出，MIT 开源权重），针对并行工具调用与长程 coding/terminal 任务优化。用于常规 coding、review、调查、重构、测试、批处理和大多数多文件任务。
- **Pro：旗舰级困难任务档。** `deepseek-v4-pro` 继续独立运行 **DeepSeek-V4-Pro-0813**（1.6T MoE / 49B 激活，1M 上下文 / 384K 最大输出；DeepSeek 已撤回 2026 年 9 月将 `deepseek-v4-pro` 路由到 Flash 的计划）。用于复杂 debugging、架构级推理、困难跨文件任务、失败代价高的改动，或 Flash 已经失败后的升级。
- 普通任务默认 Flash；只有任务难度或 Flash 的失败记录明确要求时才选 Pro。主 Agent 只选择 `flash/pro`，不要尝试控制 reasoning effort；thinking 档位由用户配置决定。
- background job 启动时冻结模型、reasoning effort 与能力。需要换模型时结束/取消当前 job，再新建 job。

## 4. 默认派工策略

**默认派给 Flash：**

- 脚本、测试、文档、CRUD、单组件 / 单 endpoint
- 批量修改、重命名、翻译、提取、ETL、日志扫描
- spec 清晰的 feature
- 单领域重构、常规多文件任务
- 静态代码/日志调查（优先 readonly）

**默认由主 Agent 自己处理：**

- 用户明确要求自己处理
- 极小改动：几乎无需读上下文即可完成的 typo / 单变量 rename / 少量注释
- 跨领域架构设计、技术选型、ADR
- 结论高度不明确、需要大量主 Agent 综合上下文的根因分析
- 强依赖主 Agent 私有记忆、CLAUDE.md 或未提供给 DeepSeek 的项目约定

这些是成本优化启发式，不是绝对限制。主 Agent 对任务边界、失败代价和验证手段有高把握时，可以调整；但不可突破第 1 节的边界。

## 5. 派工时机

尽量在主 Agent 大量读取项目源码之前决定是否派工，避免主 Agent 和 DeepSeek 重复加载同一批上下文。

派工决策前优先使用 Glob / LS / 目录树、只读 Bash（如 `ls`、`find`、`wc -l`、`git status`）和必要的外部 WebSearch / WebFetch。避免仅为了决定“要不要派”而先 Read/Grep 大量源码；若主 Agent 已经拥有相关上下文，直接利用即可。

## 6. 派工粒度

优先派**完整逻辑单元**，不要把一个 feature 拆成大量微任务。合适的单元应尽量满足：目标清晰、输入/输出边界明确、可独立验证、所需 context 能一次性给齐。

主 Agent 负责识别单元、定义接口和最终整合；DeepSeek 负责单元内部的 Read / Implement / Test 循环。如果子任务必须频繁回来询问主 Agent 或依赖前一个子任务的临时结果，通常应合并。

## 7. task / context 怎么写

DeepSeek 看不到主对话历史、主 Agent 私有记忆或未显式提供的项目约定。调用时给足完成任务所需的信息，但不要放 API key、凭证或不应发送到外部 API 的敏感数据。

`task` 至少写清：目标、范围/路径（已知时）、边界、可验证成功标准。

`context` 只补必要信息：技术栈/版本、命名/schema/接口约定、已知项目规则、外部文档关键结论、已知坑或失败现象。

普通任务省略 `model`；困难任务明确升级（示例为 Claude Code 工具名；Antigravity / Codex 等宿主使用各自注册的 `deepseek` MCP 工具名）：

```text
mcp__deepseek__delegate_to_deepseek(
  task="<目标 + 范围 + 成功标准>",
  context="<必要上下文>",
  model="pro"  # 普通任务删除此行，默认 Flash
)
```

## 8. 外部知识 pre-flight

DeepSeek 没有 web 工具。任务依赖最新或不熟悉的框架/API、小众依赖、协议/spec、SaaS API、错误码或 breaking change 时，主 Agent 先查官方/可靠资料，把**摘要**放进 `context` 再派工。常识性内容无需额外搜索。

## 9. 派工后验收

DeepSeek 自报完成不等于完成。主 Agent 至少：

1. 优先核对返回中的宿主机观测证据：`[deepseek-mcp diff]`（`mutated_files` / `git_status` / `diff_stat`）、成本与缓存命中行，以及契约模式的 `verification.overall_status`（`checks_passed` 仅证明已声明检查通过，仍需复核语义与边界）。
2. 查看关键 diff / 产物，检查 schema、接口、边界和数量级。
3. 未开启自动验收或需补充检查时，独立运行测试/静态检查。
4. 疑有异常、漏改或中途停止时，先用 `get_deepseek_session(session_id, view="trace")` 追溯动作轨迹；确实需要原始上下文再拉 `view="messages"`；需要显式核验文件摘要时可调用 `get_deepseek_recovery()`；中断检查点含 `pending_effect` 时先用 `reconcile_deepseek_session` 核对再续做。
5. 使用了隔离 worktree 时，核验合回或确认无需保留后调用 `remove_deepseek_worktree(worktree_id, delete_branch=True)` 清理。

小问题主 Agent 直接修；明显遗漏且 `context_health == "healthy"` 时，优先用 `resume_deepseek(session_id, "<明确反馈>", conversation_id=...)` 在原上下文中修补；Flash 能力不足可在原会话上调用 `resume_deepseek(session_id, "<补充要求>", model="pro", conversation_id=...)` 升级或新建 Pro 任务；大范围错误、权限问题或连续失败则停止派工并接管。

## 10. Fallback 与用户控制

| 情况 | 处理 |
|---|---|
| MCP / API 未配置或不可用 | 主 Agent 接管 |
| capability/tool not allowed | 不绕过权限；接管或让 operator 调整配置 |
| busy / workspace already owned | 同仓库独立子任务改用 `start_deepseek_in_worktree` / `delegate_to_deepseek_in_worktree` 并行推进；必须改同一工作区时先处理现有 job |
| 超 max_turns / 任务过大 | 用 `get_deepseek_session` 定位进度后按逻辑单元拆分或 `resume_deepseek` 续做 |
| Flash 质量不足 | 验证后用 `resume_deepseek(..., model="pro")` 或新建 Pro 任务 |
| 连续两次质量差 | 本会话停止主动派工 |
| 用户说“派给 DS / DeepSeek”或 `/ds` | 强制派，默认 Flash；明显困难可 Pro |
| 用户说“你自己干 / 别派” | 不派 |
| `DEEPSEEK_MODE=off` / pure 模式 | 不派 |
