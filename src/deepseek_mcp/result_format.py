"""Compact host-visible delegation summaries without sensitive tool output."""
from __future__ import annotations

import json

from .handoff import build_handoff


def _token_summary(tokens: dict) -> str:
    base = f"{tokens['total']} tokens"
    cache_hit = int(tokens.get("cache_hit", 0))
    prompt = int(tokens.get("prompt", 0))
    if cache_hit > 0 and prompt > 0:
        return f"{base} (cache hit {min(100, round(cache_hit * 100 / prompt))}%)"
    return base


def _cost_summary(cost: object) -> str:
    if not isinstance(cost, dict):
        return ""
    est = cost.get("estimated_usd")
    if not isinstance(est, (int, float)):
        return ""
    saved = cost.get("cache_saved_usd", 0.0)
    tier = cost.get("pricing_tier", "")
    tail = f", saved ${saved:.4f} via cache" if isinstance(saved, (int, float)) and saved > 0 else ""
    tier_tag = f" {tier}" if tier else ""
    return f", ~${est:.4f}{tier_tag}{tail}"


def _diff_summary(diff: object) -> str:
    if not isinstance(diff, dict):
        return ""
    stat = diff.get("diff_stat")
    status = diff.get("git_status")
    files = diff.get("mutated_files")
    if not stat and not status and not files:
        return ""
    parts: list[str] = []
    if isinstance(files, list) and files:
        parts.append("journaled: " + ", ".join(str(p) for p in files[:20]))
    if isinstance(stat, str) and stat.strip():
        parts.append(stat.strip())
    elif isinstance(status, str) and status.strip():
        parts.append(status.strip())
    return "\n[deepseek-mcp diff]\n" + "\n".join(parts) if parts else ""


def format_sync_result(result: dict) -> str:
    bash = result.get("bash", {})
    summary = (
        f"{result['final_message']}\n\n"
        f"---\n"
        f"[deepseek-mcp] {result['turns_used']} turns, "
        f"{result['tool_calls']} tool calls, "
        f"{_token_summary(result['tokens'])}"
        f"{_cost_summary(result.get('cost'))}, "
        f"{result['duration_seconds']}s"
    )
    if bash.get("calls"):
        summary += "\n[deepseek-mcp bash] " + json.dumps(
            bash, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        )
    summary += _diff_summary(result.get("workspace_diff"))
    if isinstance(result.get("worktree"), dict):
        summary += "\n[deepseek-mcp worktree] " + json.dumps(
            result["worktree"], ensure_ascii=True, separators=(",", ":"), sort_keys=True
        )
    if result.get("session_id"):
        summary += f"\n[deepseek-mcp session] {result['session_id']} (trace: get_deepseek_session; continue: resume_deepseek / resume_deepseek_readonly)"
    if result.get("context_health") == "heavy":
        summary += "\n[deepseek-mcp context] heavy — consider starting a fresh session for new topics"
    handoff = build_handoff(result)
    if handoff is not None:
        summary += "\n\n[deepseek-mcp handoff]\n" + json.dumps(handoff, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return summary
