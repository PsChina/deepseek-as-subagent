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


def format_sync_result(result: dict) -> str:
    bash = result.get("bash", {})
    summary = (
        f"{result['final_message']}\n\n"
        f"---\n"
        f"[deepseek-mcp] {result['turns_used']} turns, "
        f"{result['tool_calls']} tool calls, "
        f"{_token_summary(result['tokens'])}, "
        f"{result['duration_seconds']}s"
    )
    if bash.get("calls"):
        summary += "\n[deepseek-mcp bash] " + json.dumps(
            bash, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        )
    if result.get("session_id"):
        summary += f"\n[deepseek-mcp session] {result['session_id']} (trace: get_deepseek_session; continue: resume_deepseek / resume_deepseek_readonly)"
    if result.get("context_health") == "heavy":
        summary += "\n[deepseek-mcp context] heavy — consider starting a fresh session for new topics"
    handoff = build_handoff(result)
    if handoff is not None:
        summary += "\n\n[deepseek-mcp handoff]\n" + json.dumps(handoff, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return summary
