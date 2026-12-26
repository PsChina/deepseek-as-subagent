"""High-water-mark context compaction that preserves prefix caching and reasoning_content."""
from __future__ import annotations

import json

COMPACT_TRIGGER_BYTES = 4 * 1024 * 1024
COMPACT_MIN_TOOL_CHARS = 2_000
KEEP_RECENT_MESSAGES = 12
_HEAD_CHARS = 400
_TAIL_CHARS = 200


def _encoded_bytes(messages: list[dict]) -> int:
    encoder = json.JSONEncoder(separators=(",", ":"), ensure_ascii=True)
    return sum(
        len(chunk.encode("utf-8", errors="backslashreplace"))
        for chunk in encoder.iterencode(messages)
    )


def _tool_name_by_call_id(messages: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            cid = call.get("id")
            fn = call.get("function")
            if isinstance(cid, str) and isinstance(fn, dict) and isinstance(fn.get("name"), str):
                mapping[cid] = fn["name"]
    return mapping


def _summarize_tool_output(tool_name: str, content: str) -> str:
    line_count = content.count("\n") + 1
    head = content[:_HEAD_CHARS].rstrip()
    tail = content[-_TAIL_CHARS:].lstrip()
    return (
        f"[compacted {tool_name} output: {len(content)} chars, {line_count} lines]\n"
        f"{head}\n... [omitted middle] ...\n{tail}"
    )


def compact_messages_if_needed(
    messages: list[dict],
    *,
    trigger_bytes: int = COMPACT_TRIGGER_BYTES,
    keep_recent: int = KEEP_RECENT_MESSAGES,
) -> int:
    """Fold older bulky tool outputs only above the high-water mark.

    Never strips system prompt, user/steering messages, tool_call_id links,
    or assistant `reasoning_content` (required by DeepSeek when tools are active).
    """
    if len(messages) <= keep_recent + 2 or _encoded_bytes(messages) <= trigger_bytes:
        return 0
    names = _tool_name_by_call_id(messages)
    cutoff = len(messages) - keep_recent
    compacted = 0
    for idx in range(1, cutoff):
        msg = messages[idx]
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or len(content) <= COMPACT_MIN_TOOL_CHARS:
            continue
        if content.startswith("[compacted "):
            continue
        tool_name = names.get(str(msg.get("tool_call_id") or ""), "tool")
        messages[idx] = {**msg, "content": _summarize_tool_output(tool_name, content)}
        compacted += 1
    return compacted
