"""Ownership, compact trace rendering, activity extraction, and context health."""
from __future__ import annotations

import json

_HEAVY_TURNS = 20
_HEAVY_TOKENS = 300_000
_HEAVY_HISTORY_BYTES = 120_000
_READ_TOOLS = frozenset({"Read"})
_WRITE_TOOLS = frozenset({"Write", "Edit", "NotebookEdit"})
_ARG_KEYS_BY_TOOL = {
    "Bash": ("command",),
    "Grep": ("pattern", "path", "file_path"),
    "Glob": ("pattern", "path", "file_path"),
}
_DEFAULT_ARG_KEYS = ("file_path", "path", "notebook_path", "command", "pattern")


def clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…[{len(text) - limit} more chars]"


def compute_ownership(meta: dict, conversation_id: str, server_instance_id: str) -> str:
    """Classify a stored session relative to the caller's conversation/process."""
    meta_conv = str(meta.get("conversation_id") or "").strip()
    req_conv = conversation_id.strip()
    if req_conv:
        return "current_conversation" if meta_conv == req_conv else "other_conversation"
    if meta_conv:
        return "other_conversation"
    if meta.get("server_instance_id") == server_instance_id:
        return "current_server_process"
    return "other_conversation"


def _parse_args(raw_args: str) -> dict:
    try:
        parsed = json.loads(raw_args)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _append_unique(items: list[str], value: object, max_items: int, *, limit: int = 0) -> None:
    if not isinstance(value, str):
        return
    cleaned = value.strip()
    if not cleaned:
        return
    if limit > 0:
        cleaned = clip_text(cleaned, limit)
    if cleaned not in items and len(items) < max_items:
        items.append(cleaned)


def _record_tool_activity(
    name: str, args: dict, files_read: list[str], files_modified: list[str],
    commands_run: list[str], max_items: int,
) -> None:
    target = args.get("file_path") or args.get("path") or args.get("notebook_path")
    if name in _READ_TOOLS:
        _append_unique(files_read, target, max_items)
    elif name in _WRITE_TOOLS:
        _append_unique(files_modified, target, max_items)
    elif name == "Bash":
        _append_unique(commands_run, args.get("command"), max_items, limit=120)


def _tool_outputs_by_id(messages: list[dict]) -> dict[str, str]:
    outputs: dict[str, str] = {}
    for message in messages:
        if message.get("role") == "tool" and isinstance(message.get("tool_call_id"), str):
            content = message.get("content")
            outputs[message["tool_call_id"]] = content if isinstance(content, str) else ""
    return outputs


def _failed_or_skipped(call: dict, outputs: dict[str, str]) -> bool:
    call_id = call.get("id")
    if not isinstance(call_id, str) or call_id not in outputs:
        return False
    out = outputs[call_id]
    return out.startswith("ERROR:") or out.startswith("SKIPPED:")


def extract_activity(messages: list[dict], max_items: int = 50) -> dict[str, list[str]]:
    """Summarize successful/pending files read/modified and Bash commands run."""
    outputs = _tool_outputs_by_id(messages)
    files_read: list[str] = []
    files_modified: list[str] = []
    commands_run: list[str] = []
    for message in messages:
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict) or _failed_or_skipped(call, outputs):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                _record_tool_activity(
                    str(fn.get("name") or ""),
                    _parse_args(str(fn.get("arguments") or "")),
                    files_read, files_modified, commands_run, max_items,
                )
    return {"files_read": files_read, "files_modified": files_modified, "commands_run": commands_run}


def _summarize_tool_args(name: str, raw_args: str) -> str:
    args = _parse_args(raw_args)
    for key in _ARG_KEYS_BY_TOOL.get(name, _DEFAULT_ARG_KEYS):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return clip_text(value.strip(), 120)
    return clip_text(raw_args, 120)


def _trace_action(call: dict, outputs: dict[str, str]) -> dict:
    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = str(fn.get("name") or "")
    target = _summarize_tool_args(name, str(fn.get("arguments") or ""))
    call_id = call.get("id")
    if not isinstance(call_id, str) or call_id not in outputs:
        return {"tool": name, "target": target, "status": "pending"}
    out = outputs[call_id]
    is_err = out.startswith("ERROR:")
    summary = clip_text(out, 160) if (is_err or name == "Bash") else f"{len(out)} chars"
    return {"tool": name, "target": target, "status": "error" if is_err else "ok", "output": summary}


def _user_summary_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            item.get("text", "") if isinstance(item, dict) and item.get("type") == "text"
            else "[image]" if isinstance(item, dict) and item.get("type") == "image_url"
            else ""
            for item in content
        ]
        return " ".join(part for part in parts if part)
    return ""


def _render_trace_entry(index: int, message: dict, outputs: dict[str, str]) -> dict | None:
    role = message.get("role")
    if role == "user":
        return {"index": index, "role": "user", "summary": clip_text(_user_summary_text(message.get("content")), 240)}
    if role != "assistant":
        return None
    entry: dict = {"index": index, "role": "assistant"}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        entry["text"] = clip_text(content, 280)
    calls = [call for call in (message.get("tool_calls") or ()) if isinstance(call, dict)]
    if calls:
        entry["actions"] = [_trace_action(call, outputs) for call in calls]
    return entry


def render_trace(messages: list[dict], tail: int = 30) -> list[dict]:
    """Build a compact turn-by-turn action log without full source payloads."""
    outputs = _tool_outputs_by_id(messages)
    entries = [item for idx, msg in enumerate(messages) if (item := _render_trace_entry(idx, msg, outputs)) is not None]
    return entries if tail <= 0 else entries[-tail:]


def context_health(meta: dict, messages: list[dict] | None = None) -> dict[str, str]:
    """Signal when resuming would resend a bloated history rather than saving tokens."""
    heavy = (
        int(meta.get("turns", 0)) >= _HEAVY_TURNS
        or int(meta.get("tokens", 0)) >= _HEAVY_TOKENS
        or bool(meta.get("truncated"))
    )
    if not heavy and messages is not None:
        encoded = json.dumps(messages, ensure_ascii=False).encode("utf-8")
        heavy = len(encoded) > _HEAVY_HISTORY_BYTES
    if heavy:
        return {"status": "heavy", "recommendation": "prefer_new_session_for_new_topics"}
    return {"status": "healthy"}
