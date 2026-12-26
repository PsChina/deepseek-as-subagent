# deepseek-as-subagent

**English** · [简体中文](README.zh-CN.md)

[![Python](https://img.shields.io/badge/python-3.10--3.13-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/PsChina/deepseek-as-subagent?style=social)](https://github.com/PsChina/deepseek-as-subagent)
[![Glama MCP server](https://glama.ai/mcp/servers/PsChina/deepseek-as-subagent/badges/score.svg)](https://glama.ai/mcp/servers/PsChina/deepseek-as-subagent)
[![MCP](https://img.shields.io/badge/protocol-MCP-purple)](https://modelcontextprotocol.io/)
[![Mentioned in Awesome MCP Servers](https://awesome.re/mentioned-badge.svg)](https://github.com/punkpeye/awesome-mcp-servers)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey)](https://github.com/PsChina/deepseek-as-subagent)

> Run DeepSeek — or your own OpenAI-compatible local model — as a **real sub-agent** inside Claude Code / Codex CLI / Antigravity.
> The host agent keeps the main conversation, planning, judgment, and verification.
> The selected model gets its own agent loop for execution-heavy work.
> Coding APIs use workspace-scoped writes and bounded trusted-host Bash; separate read-only APIs provide pure file analysis without command execution.

### Full coding delegation

```text
       Claude / Codex (main agent)
         ├─ ordinary coding → delegate_to_deepseek
         └─ coding task whose direction may change
                            → start_deepseek → job_id
                                               ├─ send_deepseek_message(job_id, ...)
                                               ├─ get_deepseek_status(job_id)
                                               ├─ cancel_deepseek(job_id)
                                               └─ get_deepseek_result(job_id)
         ▼
       Configured-model coding sub-agent
         │  Read / Write / Edit / Bash / Glob / Grep / NotebookEdit
         │  autonomously reads, modifies, runs, and tests in the workspace
         ▼
       Result returns to the host
       Host verifies representative changes / tests
```

Coding Bash defaults to bounded, credential-isolated `trusted_host` execution
(`cwd=workspace`); set `bash_sandbox` in `config.json` (`auto`, `sandbox_exec`,
`bwrap`, or digest-pinned `docker`) to enforce OS/container sandboxing.

### Read-only analysis delegation

```text
       Claude / Codex (main agent)
         ├─ ordinary read-only analysis → delegate_to_deepseek_readonly
         └─ read-only analysis whose direction may change
                            → start_deepseek_readonly → job_id
                                                        ├─ send_deepseek_message(job_id, ...)
                                                        ├─ get_deepseek_status(job_id)
                                                        ├─ cancel_deepseek(job_id)
                                                        └─ get_deepseek_result(job_id)
         ▼
       Configured-model read-only sub-agent
         │  Read / Glob / Grep
         │  autonomously reads, searches, reviews, and performs static analysis
         ▼
       Analysis returns to the host
       Host verifies the conclusion
```

### Contract-bound delegation

Optional Task Contracts add per-delegation tool permissions, workspace-relative
read/write scopes, and bounded tool-call and mutation budgets through four
explicit contract-aware entrypoints. When a contract is supplied, interactive
Bash is disabled; file scopes are checked at dispatch and again after canonical
path resolution. Built-in secret-path denials cannot be removed by caller rules.

Contract-bound results include a structured handoff with policy checks,
resource accounting, mutation digests, and host-observed workspace readback.
An optional `verification` block (`run_success_checks`, `sandbox`,
`timeout_seconds`, `max_repair_attempts`) lets the host run declared
`constraints.success_checks` inside the configured sandbox and feed failure
tails back for bounded self-heal turns (`overall_status="checks_passed"`).
Legacy contracts without `verification` remain digest-compatible and mark
`success_checks` as `not_run`. See [Task Contracts](docs/task-contract.md) for
the schema, entrypoints, enforcement model, and limitations.

## Quick start

```bash
git clone https://github.com/PsChina/deepseek-as-subagent.git
cd deepseek-as-subagent
# Inspect install.sh and requirements.lock, then:
./install.sh
```

Python 3.10–3.13 must already be installed. The installer never pipes a remote
bootstrap script into a shell. It installs the exact, hash-verified dependency
set in `requirements.lock`, registers the MCP server with Claude Code, deploys
protected generation copies of the skill + `/ds` slash command. It does not
modify shell startup files. Helper deployment is best-effort after the core MCP
registration commits; a foreign destination is preserved and reported.

For DeepSeek's hosted API, configure a key in `~/.deepseek-mcp/config.json` on
POSIX or set `DEEPSEEK_API_KEY` on Windows (get one at
[platform.deepseek.com](https://platform.deepseek.com)). A local loopback
OpenAI-compatible server does not need a DeepSeek key. Then run `claude` and
try `/ds inspect this workspace and summarize its structure`.

To upgrade, fetch and inspect an explicit tag or commit, then re-run the local
installer. Coding defaults to `trusted_host` (configurable via `bash_sandbox`);
read-only APIs need neither Bash nor Docker/Podman. For
Codex or other MCP clients, see [Install](#install) below.

## How is this different from existing DeepSeek MCP servers?

Most `deepseek-mcp-server` projects expose DeepSeek as a **single LLM call** (`create_chat_completion`, `create_anthropic_message`). The host has to read every file itself and feed content into the prompt — DeepSeek only saves the "thinking" cost, not the "reading/writing" cost.

This project gives the configured model **its own agent loop**: tool dispatch,
file I/O, optional command execution for coding, and multi-turn reasoning
against the configured workspace. The host hands off a complete logical unit
and gets a result back. Token savings are end-to-end.

## What's in the box

- **MCP server** (Python, stdio transport)
- **True SSE streaming & live progress**: `stream` defaults to `true` on official DeepSeek endpoints (with transparent JSON fallback) and streams live thinking/responding/tool-call telemetry via MCP `report_progress` and `get_deepseek_status`'s `live_progress`
- **Per-slot multi-provider routing & DeepSeek cost ledger**: configure `flash_base_url` / `pro_base_url` and `*_api_key_env` to pair e.g. a local Flash server with cloud Pro without leaking secrets; official DeepSeek runs report Peak/Off-Peak USD cost & prefix-cache savings
- **Upgraded coding tools, context compaction & host diff**: `Read(numbered=true)`, atomic `Edit(edits=[...])` with near-match line hints, `Grep(ignore_case, context_lines, files_only)`, high-water-mark context compaction preserving `reasoning_content`, and host-observed `[deepseek-mcp diff]` summaries
- **Git worktree isolation & parallel same-repo jobs**: `delegate_to_deepseek_in_worktree`, `start_deepseek_in_worktree`, `list_deepseek_worktrees`, and `remove_deepseek_worktree` run multiple coding agents concurrently on isolated `deepseek/<id>` branches without blocking the primary working tree
- **OS/container Bash sandbox & Task Contract self-heal**: optional `bash_sandbox` (`trusted_host` | `auto` | `sandbox_exec` | `bwrap` | `docker` with digest-pinned `sandbox_docker_image`) plus opt-in Task Contract `verification.run_success_checks` and bounded `max_repair_attempts`
- **Native multimodal image input**: attach up to 4 workspace PNG/JPEG/GIF/WebP files via `images=[...]` or let the model `Read` workspace images directly (magic-byte verified; raw base64 stripped before session persistence)
- **Coding and read-only delegation**: `delegate_to_deepseek` / `delegate_to_deepseek_readonly`
- **Steerable background jobs**: `start_deepseek` / `start_deepseek_readonly` plus shared controls
- **Flash / Pro model routing**: host chooses a stable profile; users control the actual provider model IDs in config
- **Local coding agent loop** (`agent_loop.py`) with OpenAI-compatible tool calling
- **Fixed capability APIs**: coding gets Read / Write / Edit / Bash / Glob / Grep / NotebookEdit; read-only gets Read / Glob / Grep
- **Bash execution**: bounded credential-isolated trusted-host commands through the tool-child boundary
- **Workspace path boundary** for file tools, with outbound symlinks rejected
- **Cross-process execution lease** so two MCP servers cannot run DeepSeek concurrently against the same workspace
- **Crash-safe mutation journal for Write / Edit / NotebookEdit** with automatic non-blocking pruning on the next delegation (archiving diverged `uncertain` records to `discarded-mutations.jsonl`) and optional manual recovery query/ack; trusted-host Bash changes are not journaled
- **Traceable, resumable sessions** stored under `~/.deepseek-mcp/sessions/` with `conversation_id`/`label` isolation, `view="trace"` compact action logs, capability-pinned `resume_deepseek` / `resume_deepseek_readonly` continuation, lossless 7-day gzip archival, host-synced deletion (`sync-deleted`), and explicit `delete_deepseek_sessions` cleanup (`DEEPSEEK_SESSIONS=off` to disable)
- **Explicit network retry policy** with OpenAI SDK internal retries disabled to avoid nested retry amplification in proxy/TLS-timeout environments
- **Claude Code skill + `/ds` command** for delegation policy and forced delegation

## Compatibility

The delegation entry points accept optional `model="flash" | "pro"` (defaulting
to `flash`) and optional `images=["path/to/shot.png"]` (up to 4 workspace
PNG/JPEG/GIF/WebP files). Existing calls that omit them remain valid.
Background-job, Git worktree, session-tracing/resuming, contract, and recovery
tools remain additive, and mutation journaling no longer blocks new delegations.
Clients should not parse health/error text byte-for-byte because diagnostics are now more specific. Provider calls use an OpenAI-compatible Chat Completions API, including DeepSeek's [compatible endpoint](https://api-docs.deepseek.com/api/create-chat-completion/).
Local Python module signatures are implementation details rather than a stable
public API.

## Install

### Claude Code (default)

```bash
git clone https://github.com/PsChina/deepseek-as-subagent
cd deepseek-as-subagent
./install.sh
```

Then edit `~/.deepseek-mcp/config.json` on POSIX, or set
`DEEPSEEK_API_KEY` on Windows.

### Codex CLI

```bash
git clone https://github.com/PsChina/deepseek-as-subagent
cd deepseek-as-subagent
bash adapters/codex/install.sh
```

See [adapters/codex/README.md](adapters/codex/README.md) for the Codex-specific install, delegation policy, and background-job workflow.

The Claude and Codex installers build a fresh isolated runtime, validate its
configuration and MCP protocol, and only then switch the host registration.
They keep the active generation plus one previous generation for recovery. Any
manual runtime must stay outside a delegated workspace when file-mutation tools
are enabled; unsafe layouts are rejected at startup.
Both installers serialize install/uninstall transactions. A hard-killed
installer intentionally leaves an empty fail-closed lock that must be removed
only after confirming no installer is running.

### Antigravity

See [adapters/antigravity/README.md](adapters/antigravity/README.md) for stdio MCP registration, `conversation_id` isolation, and `sync-deleted` host-lifecycle configuration.

### Cursor / Cline / Claude Desktop / other MCP clients

The MCP server itself is client-agnostic. Install `requirements.lock` with
`pip --require-hashes`, install this project with dependency resolution disabled,
then point your client's MCP config at the generated `deepseek-mcp` entrypoint.

## Usage

Choose capability for the task's **entire expected lifecycle** first. Use
read-only only when every expected step is static file analysis with Read, Glob,
and Grep—no command execution. If any step might need Bash, tests, builds,
lint, Git, program execution, dependency work, workspace mutation, or is not
clearly read-only, choose coding.

### Simple delegation

Use a synchronous API when the task can run to completion without mid-flight
intervention. The MCP request remains open until DeepSeek finishes:

- `delegate_to_deepseek(task, context, model="flash")` for coding, Bash, tests,
  or any task that might write the workspace.
- `delegate_to_deepseek_readonly(task, context, model="flash")` for static file
  analysis only.

`model` is optional and accepts only `flash` or `pro`. Omit it for normal work;
select `pro` explicitly for difficult debugging, architecture-level reasoning,
or when Flash has already proved insufficient. The host never passes a provider
model ID directly.

### Steerable background delegation

For longer tasks that may need new instructions or cancellation, choose the
matching background API, then use the same controls for either job type:

```text
start_deepseek(task, context, model="flash") / start_deepseek_readonly(task, context, model="flash") -> job_id
send_deepseek_message(job_id, message)
get_deepseek_status(job_id)
cancel_deepseek(job_id)
get_deepseek_result(job_id)
```

Either `start_*` API returns quickly while the DeepSeek agent continues in a
background worker. Steering changes only the task instruction: it cannot change
the job's fixed tools, Bash availability, or selected model profile. Cancellation
wakes retry backoff and promptly terminates an in-flight provider or local-tool
subprocess.

If a readonly job later needs a command or workspace mutation, cancel or finish
it, then create a new coding job with `start_deepseek`; steering cannot upgrade
the existing readonly job.

If a steering message arrives after DeepSeek has planned tool calls but before a not-yet-executed tool runs, the stale tool call is skipped and DeepSeek re-plans from the new parent instruction.

### Parallel Git worktrees & multimodal input

Only **one DeepSeek execution per canonical workspace** may run at a time,
including executions started by separate MCP server processes. To run multiple
coding tasks concurrently on the same Git repository—or isolate changes on a
review branch—use the managed worktree entrypoints:

```text
delegate_to_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", keep_worktree=True, images=None)
start_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", images=None) -> job_id
list_deepseek_worktrees()
remove_deepseek_worktree(worktree_id, delete_branch=False, force=False)
```

Worktrees live under `~/.deepseek-worktrees/` on isolated `deepseek/<id>`
branches; removal refuses to run while an active execution lease owns that
worktree. On any delegation entrypoint, pass `images=["ui.png"]` (up to 4
workspace-relative PNG/JPEG/GIF/WebP files) or let the model call `Read` on a
workspace image directly; raw base64 payloads are stripped before session
persistence.

During background runs, `get_deepseek_status(job_id)` exposes `live_progress`
(`phase`, `reasoning_chars`, `content_chars`, `turns`, `tool_calls`, `tokens`)
driven by SSE streaming.

This lease coordinates DeepSeek MCP executions only; it cannot prevent the host agent, IDE, user, or another local process from changing the workspace. While a coding background job is running, the host should steer, query, or cancel that job rather than independently mutate the same workspace, then resume host-side edits after the job reaches a terminal state. Background job IDs and results are session-scoped; collect the result before closing the host session.

### Session tracing & continuation

Every run (including failures and cancellations) records owner-only metadata and
conversation history under `~/.deepseek-mcp/sessions/` (set
`DEEPSEEK_SESSIONS=off` to disable). Each response ends with
`[deepseek-mcp session] <session_id>`, and background jobs reuse `job_id`:

```text
list_deepseek_sessions(limit=20, conversation_id="", label="", include_other=False)
get_deepseek_session(session_id, view="meta", include_messages=False, tail=20, max_chars=2000, conversation_id="", allow_cross_conversation=False)
resume_deepseek(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)
resume_deepseek_readonly(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)
delete_deepseek_sessions(session_ids=None, conversation_id="", label="", older_than_days=0, archived_only=False, dry_run=False, allow_cross_conversation=False)
```

- **Conversation & capability isolation**: pass `conversation_id` (inferred
  automatically from `CODEX_THREAD_ID`/`ANTIGRAVITY_CONVERSATION_ID`/`CLAUDE_SESSION_ID`
  when bound) and optional `label` (`list_deepseek_sessions` is pure read-only and
  filters to the caller's conversation; `get_deepseek_session`, `resume_deepseek*`,
  and `delete_deepseek_sessions` require matching `conversation_id` unless
  `allow_cross_conversation=True`; `resume_deepseek` and `resume_deepseek_readonly`
  pin coding vs readonly).
- **Lightweight tracing**: `get_deepseek_session(..., view="trace")` returns a
  compact action summary plus `files_read`/`files_modified`/`commands_run` and
  `context_health` (works live on running jobs too).
- **Lossless storage by default, host-synced deletion**: transcripts
  automatically compress to `.messages.json.gz` after 7 days
  (`DEEPSEEK_SESSION_ARCHIVE_DAYS`) while remaining transparently readable and
  resumable, and are **never silently deleted by time/cap defaults** (archived
  host conversations stay untouched). Delete explicitly via
  `delete_deepseek_sessions` (supports `dry_run=True`), or run
  `deepseek-mcp sync-deleted` (also triggered on server startup and optional
  `SessionStart` hooks for Antigravity / Claude Code / Codex) to remove
  sub-sessions only when their confirmed host conversation was actually deleted.
  Opt-in TTL/cap eviction is available via `DEEPSEEK_SESSION_TTL_DAYS` /
  `DEEPSEEK_SESSION_AUTO_DELETE=on` and `DEEPSEEK_SESSION_MAX_MB`; stale empty
  `transactions/*/` dirs are pruned and `discarded-mutations.jsonl` rotates at 2 MB
  under a cross-process file lock.

### Mutation recovery

Mutations committed through `Write`, `Edit`, and `NotebookEdit` are journaled
before commit. Trusted-host Bash runs outside this transaction journal and may
modify workspace files directly; those changes are not represented by
`get_deepseek_recovery`. After an interrupted coding run in which Bash may have
executed, inspect the workspace independently before continuing or retrying work.
After a result reports journaled mutations—or after cancellation, disconnection,
or MCP restart—run:

```text
get_deepseek_recovery()
# verify every reported file
acknowledge_deepseek_mutations(transaction_ids)
```

Delegation is never blocked by journal records. Before each delegation the
journal is cleared: consistent records (`committed`, `not_committed`) and earlier
edits a later edit superseded (`superseded`) are simply pruned, and `uncertain`
records (the file no longer matches, e.g. the host or someone else edited it
afterwards) are first appended to `discarded-mutations.jsonl` next to the
journal for audit, then dropped. `get_deepseek_recovery` and
`acknowledge_deepseek_mutations` remain available for manual review; the manual
acknowledgement still refuses `uncertain` records. Only an unreadable journal
still fails closed.
Recovery works without a valid DeepSeek API credential and never deletes or
rolls back workspace files.

### Claude Code helpers

- `delegate_to_deepseek` / `delegate_to_deepseek_readonly` — Claude selects the
  matching fixed capability and Flash/Pro profile
- `/ds <task>` — force synchronous coding delegation
- `DEEPSEEK_MODE=off claude` — start one session with DeepSeek disabled

## When delegation actually saves money

The delegation decision should happen **before the host reads large amounts of source**. If the host reads first and then delegates, both agents pay the repository-reading cost.

Sweet spot:
- ✅ Multi-file implementation / mechanical refactors / test generation
- ✅ Large data + simple processing (log scan, file conversion, ETL)
- ✅ Tasks that may benefit from a cheap independent execution loop
- ❌ Tiny edits where orchestration overhead dominates
- ❌ Cross-domain architecture / ambiguous root-cause analysis / security-sensitive judgment

## Architecture

```text
┌─────────────────────────────────────────────────────────────────┐
│  Claude Code / Codex CLI (main agent)                           │
│    ↓ stdio (MCP protocol, local)                                │
│  deepseek-as-subagent (Python MCP process)                      │
│    ├─ synchronous delegate                                      │
│    └─ steerable background job manager                          │
│         ↓                                                       │
│       coding agent loop + selected fixed-capability tools       │
│    ↓ configured OpenAI-compatible API                          │
│  DeepSeek API or a local endpoint                               │
└─────────────────────────────────────────────────────────────────┘
```

No third-party proxy or cloud relay is introduced by this project. Delegated
prompts and tool/file outputs selected by the agent are sent to the configured
OpenAI-compatible API, so only delegate data that endpoint is permitted to
receive.

## Configuration

`~/.deepseek-mcp/config.json`:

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

Optional advanced settings in `~/.deepseek-mcp/config.json`:
- **Per-slot hybrid routing**: `flash_base_url`, `pro_base_url`, `flash_api_key_env`, `pro_api_key_env` (and POSIX-only `flash_api_key` / `pro_api_key`; forbidden on Windows). HTTP/loopback slots never inherit hosted keys.
- **SSE streaming**: `stream` (boolean; auto-enabled on official DeepSeek endpoints, auto-disabled on generic endpoints unless explicitly set).
- **OS/container Bash sandbox**: `bash_sandbox` (`"trusted_host"` default, `"auto"`, `"sandbox_exec"` on macOS, `"bwrap"` on Linux, or `"docker"` requiring digest-pinned `"sandbox_docker_image": "image@sha256:..."`). Fails closed if the requested backend is unavailable.

`flash` and `pro` configure the provider model IDs for the two MCP profiles.
Claude/Codex still passes only `model="flash"` or `model="pro"`.

`flash_reasoning_effort` and `pro_reasoning_effort` accept `provider-default`,
`none`, `low`, `high`, or `max`. `provider-default` (also the default when the
field is absent) sends no reasoning controls. `none` disables DeepSeek thinking;
the other values explicitly enable it at that effort. `_reasoning_effort_options`
is only an in-file hint and is ignored at runtime. New installer-generated
configs explicitly set both slots to `high`; for a generic local server, change
those fields to `provider-default` or remove them.

## Local / OpenAI-compatible models

Set `base_url` and the model IDs in the existing config. The public `flash` and
`pro` choices remain host-facing profiles and may both point to the same model:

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

This supports servers that implement the OpenAI-compatible
`/v1/chat/completions` interface, such as llama.cpp server, LM Studio, vLLM,
SGLang, Ollama's compatible endpoint, and other compatible servers. These are
interface-level examples; this project does not claim to have tested every
server version or model. Any valid `http://` or `https://` provider URL is accepted,
including a model server on another machine in your LAN. Plain HTTP is unencrypted;
use it only on loopback or a trusted network, and prefer HTTPS on untrusted networks.

When updating an installer-generated config, replace both reasoning effort fields
as shown above. Generic endpoints receive no DeepSeek-specific `thinking` extension;
explicit efforts send only `reasoning_effort`, which the server must support.
`max_output_tokens` bounds each response (1–65536; default 16384). Raise it for
heavy `high`/`max` reasoning turns; lower it for small local context windows,
leaving room for the prompt and accumulated tool history.

HTTP provider endpoints and loopback HTTPS endpoints use a dummy credential by
default and never inherit `DEEPSEEK_API_KEY` or the stored `api_key`; this
prevents accidentally sending a DeepSeek secret to a local or LAN server — over
plaintext HTTP in cleartext. If one of those endpoints requires authentication,
explicitly set `OPENAI_API_KEY` before starting Claude Code or Codex.
Non-loopback HTTPS custom endpoints support `OPENAI_API_KEY` or `api_key` in the
POSIX config, while DeepSeek's hosted endpoint continues to use
`DEEPSEEK_API_KEY`. Windows secrets remain environment-only.

The server must support `/v1/chat/completions` with OpenAI-compatible tool
calling, enough context for the delegated task and tool history, and reasonably
well-formed structured tool calls. The agent loop continues after a tool call,
executes the selected Read / Write / Edit / Bash / Glob / Grep / NotebookEdit
tool, and sends the result back to the model. Contiguous read-only tool calls
(`Read`, `Glob`, `Grep`) in a single turn execute in bounded parallel batches
(up to 4 at a time), while mutations and `Bash` remain strictly serialized and
checkpointed. The per-run token budget defaults to 1,000,000 cumulative input
and output tokens across all requests (`max_total_tokens`, configurable 1–10,000,000),
including re-sent history. Synchronous delegations emit best-effort MCP progress
notifications when the client supplies a `progressToken`. Each request uses the greater of reported usage and a local
estimate of one token per four UTF-8 JSON bytes, separately for input and output.
The estimate includes tool schemas and excludes Unicode escape expansion; it
is a resource-accounting fallback, not an exact tokenizer. Conversation history
also has an independent 12 MiB encoded-JSON limit. If an endpoint omits usage,
these limits still apply, but returned token counts can be zero because the
provider did not report them. Token/history budget failures include their reason
in the synchronous tool result and server log.

To validate a real local model against a disposable workspace, run:

```bash
python scripts/smoke_local_model.py --base-url http://127.0.0.1:1234/v1 --model your-local-model
```

Use the project's installed Python environment. The check verifies real Read,
Edit, and Bash calls, exact file contents, the command's success marker, mutation
recovery acknowledgement, and a subsequent read-only delegation.
It does not download models or change your persistent configuration.

To also verify the host-facing MCP stdio boundary and parent-to-agent messages:

```bash
python scripts/smoke_local_mcp.py --base-url http://127.0.0.1:1234/v1 --model your-local-model
```

This starts the current source server with a disposable HOME and workspace,
checks synchronous coding and read-only delegation, verifies and acknowledges
mutation records, and sends a random steering token to a Pro-profile background
job. The check requires that token in the model's final response.

A single `model` field also maps to both slots; do not combine it with `flash` or `pro`.

`allowed_tools` is retained for configuration compatibility and validation. It
does not select capabilities for a delegation: each MCP API applies its own
fixed profile after configuration is loaded.

`max_run_seconds` is the wall-clock limit for one delegated run. Its default is
18,000 seconds (5 hours), it may be increased explicitly, and its absolute
accepted maximum is 172,800 seconds (48 hours). Individual provider requests
remain bounded to 180 seconds within that run budget.
For synchronous delegation, the MCP client's tool timeout must be at least the
configured run limit plus cleanup grace; Codex installs with an 18,060-second
default (five hours plus 60 seconds).

**Workspace root** auto-follows the directory where you launch the host client.
To lock it to a fixed path regardless of cwd, add `"workspace": "/abs/path"`
to the config. It is the file-tool path boundary and the working directory for
coding Bash; it is not an OS sandbox for trusted-host Bash.

`delegate_to_deepseek` and `start_deepseek` always use full coding tools and
bounded Bash (default `trusted_host`, or the configured `bash_sandbox`).
`delegate_to_deepseek_readonly` and `start_deepseek_readonly` always use only
Read/Glob/Grep and never expose Bash.

For hybrid **local Flash + cloud Pro** routing, set per-slot endpoints without
sharing hosted keys with HTTP/loopback servers:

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
```
The selected API—not a task argument or model request—freezes that capability
for the job lifetime.
See [SECURITY.md](SECURITY.md) for boundaries and platform limitations.

Override at runtime with env vars: `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_WORKSPACE`, `DEEPSEEK_MODE=off`.

## Uninstall

Claude Code: `./uninstall.sh`. Codex: `bash adapters/codex/uninstall.sh`.

Each uninstaller removes only its owned host registration. Neither deletes your
projects, DeepSeek config/API key, logs, or account.

## Session durability (CI verified)

The session backend retains JSON/gzip compatibility. Native per-session locks fence concurrent resume, deletion and GC. A monotonic revision and digest-checked previous checkpoint guard interrupted publication. Tool-boundary checkpoints record an exact transaction ID before side effects. `reconcile_deepseek_session(session_id, expected_revision)` uses matching journal evidence without replaying a tool; unjournaled operations require explicit independent host review. Recoverable pending sessions are protected from automatic retention deletion and host-sync deletion. Ordinary delegation is blocked when its journal cleanup would remove matching evidence; reconcile first. Explicit deletion or acknowledgement remains an intentional operator action. Windows stores sessions only in local paths with protected confidential DACLs; SYSTEM and administrators remain trusted. Windows host-deletion sync passed all nine Linux, Windows, and macOS CI jobs across Python 3.10–3.12 in [CI run 48443980317](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48443980317) (`9be7ae2737b4b24f71219d61572323c9a17f652e`, 2026-12-10); actual installed host applications still require field acceptance. Codex/Claude deletion requires a previous positive observation in the same local store and two complete negative scans at least 60 seconds apart. Antigravity requires an authenticated explicit not-found response. Archived, active and recovery-pending sessions are protected; unavailable stores are not deletion evidence.

See [SQLite evaluation and recovery design](docs/session-consistency-evaluation.md). Native locks and the existing file format are preferred for the current production path; the SQLite experiment is not a transcript backend. Recovery is explicit continuation with a new task budget, not automatic exact-once resumption of arbitrary Bash commands.

### Upgrade and recovery procedure

1. Stop all older DeepSeek MCP server processes before upgrading. Mixed old/new writers do not share the new per-session lease protocol.
2. Back up the private sessions directory. Completed legacy JSON and gzip sessions remain readable and are upgraded on the next successful save. Interrupted legacy sessions without a durable checkpoint are not automatically resumable.
3. On Windows, use a local NTFS volume and keep the session root private; unsafe ACLs, reparse points or unsupported volumes are rejected. To continue without recording, explicitly set `DEEPSEEK_SESSIONS=off` (no crash recovery for unrecorded runs).
4. After a crash, inspect `get_deepseek_session` and `get_deepseek_recovery`. If a pending effect exists, reconcile the exact revision before resuming. An external review attestation is not a machine proof; never replay arbitrary Bash effects automatically.
5. Checkpoints are bounded full snapshots at effect boundaries and after tool results. Identical checkpoints are skipped; one prior committed transcript is retained during publication. Automatic recovery never restarts a crashed process or reuses its old resource budget.

## Completed session durability milestones

- [x] **Windows session persistence:** reuse secure Windows file I/O and validate owner-only ACLs.
- [x] **Cross-process session consistency:** evaluate SQLite for shared session state, leases, and revision checks to prevent stale resumes and deletion of active sessions.
- [x] **Incremental checkpoints and crash recovery:** persist safe execution checkpoints, reconcile mutation journals before resuming, and avoid replaying completed side effects.

All nine OS/Python CI jobs passed on [the implementation commit](https://github.com/PsChina/deepseek-as-subagent/commit/ad78ad13fe6354f4b3f4d66409cf29ac5b448951); see [CI evidence](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48361645647) and the [design evaluation](docs/session-consistency-evaluation.md). The production backend retains native locks and JSON/gzip snapshots; SQLite remains experimental. Windows trusts the owner, SYSTEM and administrators; arbitrary Bash effects are not automatically replayed.

## License

MIT
