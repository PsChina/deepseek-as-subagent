# Antigravity integration

`deepseek-as-subagent` works with Antigravity as a standard stdio MCP server and
already includes built-in conversation attribution and host-deletion sync probes.

## 1. Install the isolated runtime

Python 3.10–3.13 must already be installed. Install from a reviewed checkout
into a dedicated virtual environment outside any delegated workspace:

```bash
python3.13 -m venv ~/.deepseek-mcp/antigravity-venv
~/.deepseek-mcp/antigravity-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r requirements.lock
~/.deepseek-mcp/antigravity-venv/bin/python -m pip install --no-deps --no-build-isolation .
~/.deepseek-mcp/antigravity-venv/bin/python adapters/codex/mcp_smoke.py \
  ~/.deepseek-mcp/antigravity-venv/bin/deepseek-mcp
```

Register `~/.deepseek-mcp/antigravity-venv/bin/deepseek-mcp` as a stdio MCP
server in your Antigravity MCP configuration (using `DEEPSEEK_WORKSPACE` only if
you want to pin a fixed project directory instead of following `cwd`).

## 2. Conversation isolation

- When `ANTIGRAVITY_CONVERSATION_ID` is present in the server environment,
  `deepseek-mcp` reads it automatically to isolate sessions per conversation.
- Otherwise, pass the active conversation ID as `conversation_id` on
  `delegate_*`, `start_*`, `list_deepseek_sessions`, `get_deepseek_session`,
  `resume_deepseek*`, and `delete_deepseek_sessions`.
- In multi-repo workspaces, also pass `label` (for example `repo-name/topic`).
- The delegation policy skill lives at `skills/delegate-to-deepseek/SKILL.md`.

## 3. Host-deletion sync (`sync-deleted`)

`deepseek-mcp sync-deleted` removes DeepSeek sub-sessions only when Antigravity
returns an authenticated explicit `not_found` (`404`) response over loopback
HTTP; archived, active, recovery-pending, and unreachable conversations are
preserved.

Environment variables read by the Antigravity probe:

- `ANTIGRAVITY_CONVERSATION_ID` — protects the active conversation from cleanup.
- `ANTIGRAVITY_LS_ADDRESS` — loopback `host:port` (or `http://host:port`) with no
  credentials, path, query, or fragment.
- `ANTIGRAVITY_CSRF_TOKEN` — sent as `x-antigravity-csrf-token`.

To preview without deleting anything:

```bash
~/.deepseek-mcp/antigravity-venv/bin/deepseek-mcp sync-deleted --host antigravity --dry-run
```

For a `SessionStart` hook, pipe JSON containing `"conversationId"` into:

```bash
~/.deepseek-mcp/antigravity-venv/bin/deepseek-mcp sync-deleted --from-antigravity-hook
```

The hook prints `{}` and exits `0`, recording any probe error in
`~/.deepseek-mcp/host-sync-status.json`.
