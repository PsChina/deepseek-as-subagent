"""MCP tools that let the host trace and safely continue DeepSeek sessions."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from . import session_gc, session_store, session_recovery, session_lease
from .model_selection import ModelChoice
from .session_runner import (
    ORIGIN,
    RESUME,
    SERVER_INSTANCE_ID,
    ResumeRequest,
    active_recorder,
    active_session_ids,
    make_origin,
    resolve_conversation_id,
    sanitize_tag,
)
from .session_trace import clip_text, compute_ownership, context_health, extract_activity, render_trace
from .transaction_recovery import TransactionRecoveryError, load_recovery_config

SessionView = Literal["meta", "trace", "messages"]
_MAX_MESSAGE_CHARS = 16_000
_MAX_TOTAL_RENDERED_CHARS = 128_000
_MAX_RENDERED_TAIL = 200
_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
)
_DESTRUCTIVE_LOCAL = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False,
)
_RECOVERY_WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False,
)
_LISTED_FIELDS = (
    "session_id", "status", "conversation_id", "label", "client_name", "host_kind",
    "capability", "model_choice", "runs", "turns", "tool_calls", "tokens",
    "prompt_tokens", "cache_hit_tokens", "archived", "created_at",
    "updated_at", "first_task", "last_task", "error", "contract_bound", "revision", "pending_effect",
)


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _workspace() -> Path:
    return load_recovery_config().workspace


def _effective_caller_conversation(conversation_id: str, allow_cross: bool) -> tuple[str, str | None]:
    resolved, from_env = resolve_conversation_id(conversation_id)
    requested = sanitize_tag(conversation_id, 128)
    if from_env and requested and requested != resolved and not allow_cross:
        return "", "conversation_id does not match the active environment session"
    return resolved, None


def _disk_status(meta: dict) -> str:
    """A `running` record with no live recorder in this process was interrupted."""
    if meta.get("status") == "running" and active_recorder(str(meta.get("session_id"))) is None:
        return "interrupted"
    return str(meta.get("status"))


def _content_to_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif isinstance(item, dict) and item.get("type") == "image_url":
            parts.append("[image]")
    return "\n".join(parts)


def _format_one_message(index: int, message: dict, char_cap: int) -> dict:
    item: dict = {"index": index, "role": message.get("role")}
    if item["role"] == "tool" and isinstance(message.get("tool_call_id"), str):
        item["tool_call_id"] = message["tool_call_id"]
    text = _content_to_text(message.get("content"))
    if text:
        item["content"] = clip_text(text, char_cap)
    calls = [
        {"name": call.get("function", {}).get("name"),
         "arguments": clip_text(str(call.get("function", {}).get("arguments", "")), char_cap)}
        for call in (message.get("tool_calls") or ()) if isinstance(call, dict)
    ]
    if calls:
        item["tool_calls"] = calls
    return item


def _render_messages(messages: list[dict], tail: int, max_chars: int) -> tuple[list[dict], bool]:
    capped_chars = min(max(max_chars, 100), _MAX_MESSAGE_CHARS)
    limit = _MAX_RENDERED_TAIL // 2 if tail <= 0 else min(tail, _MAX_RENDERED_TAIL)
    start = max(len(messages) - limit, 0)
    rendered, budget, truncated = [], _MAX_TOTAL_RENDERED_CHARS, start > 0
    for index in range(start, len(messages)):
        item = _format_one_message(index, messages[index], capped_chars)
        cost = len(json.dumps(item, ensure_ascii=False))
        if rendered and cost > budget:
            truncated = True
            break
        budget -= cost
        rendered.append(item)
    return rendered, truncated


def _load_session(workspace: Path, session_id: str) -> tuple[dict | None, list[dict] | None, bool]:
    recorder = active_recorder(session_id)
    if recorder is not None:
        return recorder.meta_snapshot(), recorder.snapshot(), True
    return session_store.load_snapshot(workspace, session_id)


def _resume_problem(meta: dict | None, messages: list[dict] | None, live: bool, expected_cap: str) -> str | None:
    if live:
        return "session is still running; wait for it to finish (or cancel it) before resuming"
    if meta is None:
        return "unknown session id for this workspace"
    if meta.get("pending_effect"):
        return "an interrupted side effect requires reconciliation; inspect get_deepseek_recovery and call reconcile_deepseek_session with the current revision"
    if meta.get("status") == "running" and not meta.get("checkpoint_version"):
        return "legacy interrupted session has no durable checkpoint; inspect the workspace before starting a new delegation"
    if meta.get("contract_bound"):
        return "contract-bound sessions cannot be resumed; start a new contract delegation instead"
    cap = meta.get("capability")
    if cap not in {"coding", "readonly"}:
        return "session has an invalid capability"
    if cap != expected_cap:
        needed = "resume_deepseek_readonly" if cap == "readonly" else "resume_deepseek"
        return f"session capability is '{cap}'; use {needed} instead"
    return None if messages else "no stored conversation (the run was interrupted before it was saved)"


def _list_entry(meta: dict, conversation_id: str, live_ids: set[str] | None = None) -> dict:
    summary = {key: meta.get(key) for key in _LISTED_FIELDS}
    summary["status"] = "running" if live_ids and meta.get("session_id") in live_ids else _disk_status(meta)
    summary["ownership"] = compute_ownership(meta, conversation_id, SERVER_INSTANCE_ID)
    summary["context_health"] = context_health(meta)["status"]
    summary["files_read"] = list(meta.get("files_read") or [])[:10]
    summary["files_modified"] = list(meta.get("files_modified") or [])[:10]
    return summary


def _filter_by_label(listed: list[dict], label: str) -> list[dict]:
    needle = label.strip().lower()
    if not needle:
        return listed
    return [m for m in listed if needle in str(m.get("label") or "").lower()]


def _partition_entries(filtered: list[dict], caller_conv: str, live_ids: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    entries = [_list_entry(meta, caller_conv, live_ids) for meta in filtered]
    mine = [e for e in entries if e["ownership"] != "other_conversation"]
    others = [e for e in entries if e["ownership"] == "other_conversation"]
    return mine, others


def _build_list_payload(
    listed: list[dict], caller_conv: str, label: str, limit: int, include_other: bool, storage: dict,
    live_ids: set[str] | None = None,
) -> dict:
    filtered = _filter_by_label(listed, label)
    mine, others = _partition_entries(filtered, caller_conv, live_ids)
    cap = min(max(limit, 1), 100)
    selected = (mine + others)[:cap] if include_other else mine[:cap]
    live = [m["session_id"] for m in filtered if (live_ids and m["session_id"] in live_ids) or active_recorder(str(m.get("session_id"))) is not None]
    payload: dict = {
        "ok": True, "recording": session_store.enabled(), "server_instance_id": SERVER_INSTANCE_ID,
        "count": len(selected), "other_conversations_count": len(others),
        "live": live, "storage": storage, "sessions": selected,
    }
    if not include_other and not selected and others:
        payload["hint"] = "No sessions for this conversation; pass include_other=True to inspect sessions from other conversations."
    return payload


def _list_sessions(limit: int, conversation_id: str, label: str, include_other: bool) -> str:
    caller_conv, _ = resolve_conversation_id(conversation_id)
    try:
        workspace = _workspace()
    except (RuntimeError, TransactionRecoveryError) as error:
        return _json({"ok": False, "error": f"deepseek-mcp not configured ({type(error).__name__})"})
    try:
        listed = session_store.list_meta(workspace, 0)
        storage = session_store.workspace_storage_stats(workspace)
        scope = session_store.scope_directory(workspace, create=False)
        live_ids = active_session_ids()
        if scope is not None:
            live_ids |= {str(m['session_id']) for m in listed if m.get('status') == 'running' and session_lease.is_busy(scope, str(m['session_id']))}
    except OSError as error:
        return _json({"ok": False, "error": f"sessions unavailable ({type(error).__name__})"})
    return _json(_build_list_payload(listed, caller_conv, label, limit, include_other, storage, live_ids))


def _get_session(
    session_id: str, view: SessionView, include_messages: bool, tail: int,
    max_chars: int, conversation_id: str, allow_cross_conversation: bool,
) -> str:
    caller_conv, err = _effective_caller_conversation(conversation_id, allow_cross_conversation)
    if err is not None:
        return _json({"ok": False, "error": err})
    try:
        workspace = _workspace()
        meta, messages, live = _load_session(workspace, session_id)
    except (RuntimeError, TransactionRecoveryError, OSError) as error:
        return _json({"ok": False, "error": f"sessions unavailable ({type(error).__name__})"})
    if meta is None:
        return _json({"ok": False, "error": "unknown session id for this workspace"})
    ownership = compute_ownership(meta, caller_conv, SERVER_INSTANCE_ID)
    if not allow_cross_conversation and ownership == "other_conversation":
        return _json({"ok": False, "error": "session belongs to another conversation; pass matching conversation_id or allow_cross_conversation=True"})
    return _format_session_payload(meta, messages, live, ownership, view, include_messages, tail, max_chars)


def _attach_session_view(
    payload: dict, messages: list[dict], view: SessionView,
    include_messages: bool, tail: int, max_chars: int,
) -> None:
    effective = "messages" if (include_messages and view == "meta") else view
    if effective == "trace":
        payload["trace"] = render_trace(messages, tail)
        return
    if effective == "messages":
        rendered, truncated = _render_messages(messages, tail, max_chars)
        payload["messages"] = rendered
        if truncated:
            payload["output_truncated"] = True


def _format_session_payload(
    meta: dict, messages: list[dict] | None, live: bool, ownership: str,
    view: SessionView, include_messages: bool, tail: int, max_chars: int,
) -> str:
    health = context_health(meta, messages)
    enriched = {
        **meta, "status": "running" if live else _disk_status(meta),
        "live": live, "ownership": ownership, "context_health": health["status"],
    }
    if live and messages:
        enriched.update(extract_activity(messages))
    payload: dict = {"ok": True, "session": enriched, "message_count": len(messages or [])}
    if "recommendation" in health:
        payload["recommendation"] = health["recommendation"]
    _attach_session_view(payload, messages or [], view, include_messages, tail, max_chars)
    return _json(payload)


def _load_resume_session(session_id: str) -> tuple[dict | None, list[dict] | None, bool] | str:
    try:
        workspace = _workspace()
    except (RuntimeError, TransactionRecoveryError) as error:
        return f"ERROR: deepseek-mcp not configured ({type(error).__name__})"
    try:
        return _load_session(workspace, session_id)
    except OSError as error:
        return f"ERROR: sessions unavailable ({type(error).__name__})"


def _check_resume_access(
    session_id: str, meta: dict, caller_conv: str, allow_cross_conversation: bool,
) -> str | None:
    meta_conv = str(meta.get("conversation_id") or "").strip()
    if allow_cross_conversation or not meta_conv or caller_conv == meta_conv:
        return None
    return (
        f"ERROR: cannot resume {session_id}: session belongs to conversation "
        f"'{meta_conv}'; pass matching conversation_id or allow_cross_conversation=True"
    )


def _validate_resume_target(
    session_id: str, meta: dict | None, messages: list[dict] | None, live: bool,
    expected_cap: str, caller_conv: str, allow_cross_conversation: bool,
) -> tuple[dict, list[dict], str] | str:
    problem = _resume_problem(meta, messages, live, expected_cap)
    if problem is not None:
        return f"ERROR: cannot resume {session_id}: {problem}"
    assert meta is not None and messages is not None
    access_err = _check_resume_access(session_id, meta, caller_conv, allow_cross_conversation)
    if access_err is not None:
        return access_err
    history = session_store.sanitize_history_for_resume(messages)
    if not history:
        return f"ERROR: cannot resume {session_id}: stored conversation is invalid"
    return meta, history, (caller_conv or str(meta.get("conversation_id") or "").strip())


def _prepare_resume(
    session_id: str, conversation_id: str, allow_cross_conversation: bool, expected_cap: str,
) -> tuple[dict, list[dict], str] | str:
    caller_conv, err = _effective_caller_conversation(conversation_id, allow_cross_conversation)
    if err is not None:
        return f"ERROR: cannot resume {session_id}: {err}"
    loaded = _load_resume_session(session_id)
    if isinstance(loaded, str):
        return loaded
    meta, messages, live = loaded
    return _validate_resume_target(
        session_id, meta, messages, live, expected_cap, caller_conv, allow_cross_conversation,
    )


async def _resume_session(
    delegate, coding_profile, readonly_profile, session_id: str, message: str,
    model: ModelChoice | None, conversation_id: str, allow_cross_conversation: bool,
    ctx: object | None, expected_cap: str,
) -> str:
    prepared = _prepare_resume(session_id, conversation_id, allow_cross_conversation, expected_cap)
    if isinstance(prepared, str):
        return prepared
    meta, history, target_conv = prepared
    profile = coding_profile if expected_cap == "coding" else readonly_profile
    chosen_model: ModelChoice = model or meta.get("model_choice", "flash")
    res_token = RESUME.set(ResumeRequest(meta, tuple(history)))
    orig_token = ORIGIN.set(make_origin(target_conv, str(meta.get("label") or ""), ctx, model_choice=chosen_model))
    try:
        return await delegate(message, "", profile, chosen_model, None)
    finally:
        ORIGIN.reset(orig_token)
        RESUME.reset(res_token)


def _normalize_ids(session_ids: list[str] | None) -> tuple[set[str] | None, bool]:
    if session_ids is None:
        return None, False
    cleaned = {item.strip() for item in session_ids if isinstance(item, str) and item.strip()}
    return (cleaned, False) if cleaned else (None, True)


def _matches_attr_filters(meta: dict, needle: str, cutoff: float | None, archived_only: bool) -> bool:
    if needle and needle not in str(meta.get("label") or "").lower():
        return False
    if cutoff is not None and float(meta.get("updated_at") or 0) > cutoff:
        return False
    return not archived_only or bool(meta.get("archived"))


def _matches_delete_filter(
    meta: dict, id_set: set[str] | None, conv: str, needle: str, cutoff: float | None,
    archived_only: bool, caller_conv: str, allow_cross: bool,
) -> bool:
    sid = meta.get("session_id")
    if not session_store.valid_id(sid):
        return False
    if not allow_cross and compute_ownership(meta, caller_conv, SERVER_INSTANCE_ID) == "other_conversation":
        return False
    if id_set is not None and sid not in id_set:
        return False
    if conv and str(meta.get("conversation_id") or "").strip() != conv:
        return False
    return _matches_attr_filters(meta, needle, cutoff, archived_only)


def _select_delete_targets(
    workspace: Path, id_set: set[str] | None, conv: str, needle: str, cutoff: float | None,
    archived_only: bool, live_ids: set[str], caller_conv: str, allow_cross: bool,
) -> list[str]:
    targets = [
        str(meta["session_id"]) for meta in session_store.list_meta(workspace, 0)
        if _matches_delete_filter(meta, id_set, conv, needle, cutoff, archived_only, caller_conv, allow_cross)
    ]
    for sid in sorted(live_ids):
        rec = active_recorder(sid)
        if rec is not None and sid not in targets:
            if _matches_delete_filter(rec.meta_snapshot(), id_set, conv, needle, cutoff, archived_only, caller_conv, allow_cross):
                targets.append(sid)
    return targets


def _delete_sessions(
    session_ids: list[str] | None, conversation_id: str, label: str,
    older_than_days: int, archived_only: bool, dry_run: bool, allow_cross_conversation: bool,
) -> str:
    id_set, invalid_ids = _normalize_ids(session_ids)
    if invalid_ids:
        return _json({"ok": False, "error": "session_ids must contain at least one valid id"})
    if older_than_days < 0:
        return _json({"ok": False, "error": "older_than_days must be >= 0"})
    caller_conv, err = _effective_caller_conversation(conversation_id, allow_cross_conversation)
    if err is not None:
        return _json({"ok": False, "error": err})
    conv, needle = sanitize_tag(conversation_id, 128), label.strip().lower()
    cutoff = (time.time() - older_than_days * 86_400) if older_than_days > 0 else None
    if id_set is None and not conv and not needle and cutoff is None and not archived_only:
        return _json({"ok": False, "error": "refusing to delete without a filter; specify session_ids, conversation_id, label, older_than_days, or archived_only=True"})
    return _execute_delete(id_set, conv, needle, cutoff, archived_only, dry_run, caller_conv, allow_cross_conversation)


def _execute_delete(
    id_set: set[str] | None, conv: str, needle: str, cutoff: float | None,
    archived_only: bool, dry_run: bool, caller_conv: str, allow_cross: bool,
) -> str:
    try:
        workspace = _workspace()
        scope = session_store.scope_directory(workspace, create=False)
    except (RuntimeError, TransactionRecoveryError, OSError) as error:
        return _json({"ok": False, "error": f"sessions unavailable ({type(error).__name__})"})
    if scope is None:
        return _json({"ok": True, "dry_run": dry_run, "deleted_count": 0, "freed_bytes": 0, "deleted_ids": [], "skipped_live": []})
    live_ids = active_session_ids()
    listed = session_store.list_meta(workspace, 0)
    ages = {str(m['session_id']): float(m.get('updated_at') or 0) for m in listed}
    targets = _select_delete_targets(workspace, id_set, conv, needle, cutoff, archived_only, live_ids, caller_conv, allow_cross)
    revisions = {str(m["session_id"]): m.get("revision", 0) for m in listed}
    res = session_gc.delete_sessions(scope, targets, live_ids, dry_run=dry_run,
                                     expected_ages=ages, expected_revisions=revisions)
    return _json({"ok": True, "dry_run": dry_run, "deleted_count": len(res["deleted_ids"]), **res})  # type: ignore[arg-type]


def register_session_tools(mcp, delegate, coding_profile, readonly_profile, coding_annotations, readonly_annotations) -> None:
    @mcp.tool(annotations=_READ_ONLY)
    def list_deepseek_sessions(
        limit: int = 20, conversation_id: str = "", label: str = "", include_other: bool = False,
    ) -> str:
        """List recent sessions for this workspace (defaults to the caller's conversation)."""
        return _list_sessions(limit, conversation_id, label, include_other)

    @mcp.tool(annotations=_READ_ONLY)
    def get_deepseek_session(
        session_id: str, view: SessionView = "meta", include_messages: bool = False,
        tail: int = 20, max_chars: int = 2000, conversation_id: str = "", allow_cross_conversation: bool = False,
    ) -> str:
        """Trace a session: view='meta' (summary), 'trace' (compact actions), or 'messages'."""
        return _get_session(session_id, view, include_messages, tail, max_chars, conversation_id, allow_cross_conversation)

    @mcp.tool(annotations=coding_annotations)
    async def resume_deepseek(
        session_id: str, message: str, model: ModelChoice | None = None,
        conversation_id: str = "", allow_cross_conversation: bool = False, ctx: Context | None = None,
    ) -> str:
        """Continue a finished coding session with its prior history."""
        return await _resume_session(delegate, coding_profile, readonly_profile, session_id, message, model, conversation_id, allow_cross_conversation, ctx, "coding")

    @mcp.tool(annotations=readonly_annotations)
    async def resume_deepseek_readonly(
        session_id: str, message: str, model: ModelChoice | None = None,
        conversation_id: str = "", allow_cross_conversation: bool = False, ctx: Context | None = None,
    ) -> str:
        """Continue a finished readonly session with Read/Glob/Grep only."""
        return await _resume_session(delegate, coding_profile, readonly_profile, session_id, message, model, conversation_id, allow_cross_conversation, ctx, "readonly")

    @mcp.tool(annotations=_DESTRUCTIVE_LOCAL)
    def delete_deepseek_sessions(
        session_ids: list[str] | None = None, conversation_id: str = "", label: str = "",
        older_than_days: int = 0, archived_only: bool = False, dry_run: bool = False, allow_cross_conversation: bool = False,
    ) -> str:
        """Explicitly delete stored DeepSeek sessions matching at least one filter (supports dry_run)."""
        return _delete_sessions(session_ids, conversation_id, label, older_than_days, archived_only, dry_run, allow_cross_conversation)
    _register_recovery_tool(mcp)


def _register_recovery_tool(mcp) -> None:
    @mcp.tool(annotations=_RECOVERY_WRITE)
    def reconcile_deepseek_session(
        session_id: str, expected_revision: int, conversation_id: str = "",
        allow_cross_conversation: bool = False, independent_host_review: bool = False,
    ) -> str:
        """Reconcile an interrupted effect without executing it. Host review is an explicit attestation, not proof."""
        caller, error = _effective_caller_conversation(conversation_id, allow_cross_conversation)
        if error:
            return _json({"ok": False, "error": error})
        try:
            return _json(session_recovery.recover(
                load_recovery_config(), session_id, expected_revision, caller,
                allow_cross_conversation, SERVER_INSTANCE_ID, independent_host_review,
            ))
        except (OSError, RuntimeError, ValueError) as failure:
            return _json({"ok": False, "error": str(failure)})
