"""Stable MCP host instructions, separated to keep the server entrypoint small."""

HOST_INSTRUCTIONS = """
Write/Edit/NotebookEdit mutations are journaled before commit; trusted-host Bash
changes are not. Journal records no longer block new delegations: consistent
records are pruned automatically and diverged (`uncertain`) records are archived
to `discarded-mutations.jsonl`, while `get_deepseek_recovery` and
`acknowledge_deepseek_mutations(transaction_ids)` remain available for explicit
review. If Bash ran before an interruption, inspect the workspace independently.
After every delegation, verify delegated output against the requested acceptance
criteria before relying on it.

API reference:
- `ping()`: check that the MCP server is available.
- `delegate_to_deepseek(task, context="", model="flash", images=None)`: wait for
  full coding to finish; it cannot be steered, queried, or cancelled while running.
- `delegate_to_deepseek_readonly(task, context="", model="flash", images=None)`:
  wait for file-only analysis with Read/Glob/Grep; no Bash or mutation tools.
- `start_deepseek(task, context="", model="flash", images=None)` /
  `start_deepseek_readonly(task, context="", model="flash", images=None)`: start a
  coding or read-only background job and return `job_id`.
- `delegate_to_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", keep_worktree=True, images=None)` /
  `start_deepseek_in_worktree(task, context="", model="flash", base_ref="HEAD", images=None)`:
  run coding work inside an isolated Git worktree (`deepseek/<id>`), enabling
  concurrent same-repo delegations without blocking the primary workspace.
- `list_deepseek_worktrees()` / `remove_deepseek_worktree(worktree_id, delete_branch=False, force=False)`:
  inspect managed worktree status/diff or safely remove finished worktrees.
- `get_deepseek_status(job_id)`: read a background job's state and `live_progress`.
- `send_deepseek_message(job_id, message)`: add or correct its task instruction.
- `cancel_deepseek(job_id)`: cancel a background job.
- `get_deepseek_result(job_id)`: return its final result, or not-ready state.
- `get_deepseek_recovery()`: list unacknowledged mutations from coding work.
- `reconcile_deepseek_session(session_id, expected_revision)`: resolve a pending
  checkpoint effect before resuming; never replay the tool to infer its outcome.
- `acknowledge_deepseek_mutations(transaction_ids)`: acknowledge exact reviewed IDs.
- `list_deepseek_sessions(limit=20, conversation_id="", label="", include_other=False)`:
  list recent sessions (read-only; defaults to caller's `conversation_id`).
- `get_deepseek_session(session_id, view="meta", include_messages=False, tail=20, max_chars=2000, conversation_id="", allow_cross_conversation=False)`:
  trace a session (`view="trace"` for compact action log; `"messages"` for raw
  history; works live on running jobs too).
- `resume_deepseek(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)`:
  continue a finished/stopped coding session with its prior history.
- `resume_deepseek_readonly(session_id, message, model=None, conversation_id="", allow_cross_conversation=False)`:
  continue a finished/stopped readonly session (Read/Glob/Grep only).
- `delete_deepseek_sessions(session_ids=None, conversation_id="", label="", older_than_days=0, archived_only=False, dry_run=False, allow_cross_conversation=False)`:
  explicitly delete matching sessions (supports `dry_run=True`).
`task` states the goal and acceptance criteria; optional `context` supplies paths,
constraints, and project conventions; optional `images` attaches up to 4
workspace-relative PNG/JPEG/GIF/WebP files for vision-capable models. `model` is
exactly `flash` or `pro`: omit it for Flash. Pass your host Conversation ID (if
available) as `conversation_id` to isolate concurrent windows, and `label` (e.g.
repo/topic) in multi-repo workspaces.

Model routing guidance:
- `flash`: strong frontier coding-agent tier, default workhorse. `deepseek-flash`
  serves DeepSeek-V4.1-Flash-1214 (1M context, 384K max output, MIT open weights;
  optimized parallel tool calling and long-horizon coding/terminal tasks:
  https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214). Use it by default
  for normal coding, review, investigation, refactoring, tests, batch work, and
  most multi-file tasks.
- `pro`: flagship difficult-task tier. `deepseek-v4-pro` remains active on its
  own model (`DeepSeek-V4-Pro-0813`, 1.6T MoE, 1M context, 384K max output;
  DeepSeek reverted its earlier September 2026 routing plan to Flash). Use it
  for complex debugging, architecture, difficult cross-file reasoning,
  high-failure-cost changes, or when Flash has failed.
Prefer Flash for ordinary work; choose Pro when task difficulty or a failed Flash
attempt justifies escalation.

Selection: use `delegate_*` when the host can wait for completion. Use `start_*`
when it needs steering, status, or cancellation. Use readonly only for pure
reading/search/review of existing files or text when no task step needs a command;
use coding for everything else or uncertainty. The API freezes the capability for
the job. Steering cannot enable Bash or mutation tools: if a readonly job later
needs either, cancel or finish it and create a new coding job.

DeepSeek cannot see host chat or project instructions; pass needed context
explicitly. One OS lease permits one DeepSeek execution per canonical workspace
(use `*_in_worktree` to run multiple tasks concurrently against the same Git repo),
but it cannot prevent the host, IDE, or other processes from editing that workspace.
While a coding background job is running, the host should steer, query, or cancel
that job instead of independently mutating the same workspace; resume host-side
edits after the job reaches a terminal state. Background jobs/results are
process-local. Every run (including failures) returns a traceable `session_id`
(matching `job_id` for background jobs). Prefer `view="trace"` before pulling raw
`messages`. Resume follow-ups/fixes on the same topic via `resume_deepseek` (coding)
or `resume_deepseek_readonly` (readonly) when `context_health` is `"healthy"`;
start a fresh delegation for unrelated topics or when `context_health` is `"heavy"`.
Cross-conversation access/resume/deletion requires `allow_cross_conversation=True`.
Sessions compress losslessly after 7 days; archival is preserved, and sub-sessions
are only auto-deleted when synced with a confirmed deleted host conversation
(`sync-deleted` on startup/hooks) or when opted into
`DEEPSEEK_SESSION_TTL_DAYS` / `DEEPSEEK_SESSION_AUTO_DELETE=on`.
""".strip()
