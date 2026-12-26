# Changelog

All notable changes to `deepseek-as-subagent` are documented in this file.

## Unreleased

### Added
- Bounded parallel execution (up to 4 concurrent calls) for contiguous read-only tool calls (`Read`, `Glob`, `Grep`) in a single turn via `src/deepseek_mcp/agent_parallel.py`, keeping mutations and `Bash` strictly serialized and checkpointed while preserving result ordering, steering between chunks, and leak-free cancellation cleanup.
- Configurable per-run cumulative token budget via `max_total_tokens` in `~/.deepseek-mcp/config.json` (default `1000000`, range `1`–`10000000`).
- Best-effort MCP progress notifications (`ctx.report_progress`) for synchronous delegations when the client supplies a `progressToken` via `src/deepseek_mcp/mcp_progress.py`.
- Python 3.13 support across `pyproject.toml`, `install.sh`, `uninstall.sh`, `adapters/codex/install.sh`, `adapters/codex/uninstall.sh`, and CI (all pinned wheels verified in the existing hash-locked `requirements.lock`).
- Antigravity integration guide (`adapters/antigravity/README.md`).

### Changed
- Decoupled `max_output_tokens` default (`16384`) from its hard upper bound (`65536`) so `high`/`max` reasoning turns can raise per-response output limits without changing defaults for local/small-context endpoints.
- Updated DeepSeek model routing guidance across `host_instructions.py`, `docs/model-selection.md`, `skills/delegate-to-deepseek/SKILL.md`, `commands/ds.md`, and `adapters/codex/instructions.md`:
  - `deepseek-flash` reflects `DeepSeek-V4.1-Flash-1214` (1M context, 384K max output, parallel tool calling).
  - Removed the outdated 2026-10-22 caveat claiming `deepseek-v4-pro` routes to V4.1-Flash; `deepseek-v4-pro` remains active on `DeepSeek-V4-Pro-0813`.
- Updated `adapters/codex/instructions.md` to include `model="flash"|"pro"`, `reconcile_deepseek_session`, and model routing guidance.
- Closed the PR #42 "pending acceptance" documentation status with CI run `48443980317` (`9be7ae2737b4b24f71219d61572323c9a17f652e`, 9/9 jobs green).

### Fixed
- Added a lock around Windows handle duplication in `src/deepseek_mcp/lease_inheritance.py` for thread-safe concurrent read-only tool launches.
- Updated `PUBLISHED_DIGESTS` in `scripts/installer_asset_guard.py` to preserve prior published helper digests (including PR #41's `SKILL.md`) alongside the updated `SKILL.md` and `commands/ds.md` digests.

## Recent Milestones on `main`

- **PR #42 (`9be7ae2`)** — Windows host conversation deletion synchronization with fail-closed local deletion witnesses and native locks.
- **PR #41 (`a3ef773`)** — Durable cross-platform session persistence, per-session native locks, revision fencing, tool-boundary checkpoints, and explicit `reconcile_deepseek_session` recovery.
- **PR #40 (`91cad88`)** — Sandboxed hidden-test benchmark runner against a bounded, networkless Docker worker.
- **PR #39 (`e5d4cc8`)** — Independent verifier benchmark pipeline with fail-closed evidence validation.
- **PR #38 (`81549fe`)** — Versioned Task Contract policy engine, contract-bound MCP entrypoints, and structured handoff evidence.
