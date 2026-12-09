"""Reconcile one interrupted effect without re-executing the tool."""
from __future__ import annotations

import time

from . import session_lease, session_store, transaction_journal
from .execution_lock import acquire_workspace_lease
from .session_trace import compute_ownership


class RecoveryBlocked(RuntimeError):
    pass


def _evidence(config, pending: dict, external_review: bool) -> str:
    tool = pending.get("tool")
    tid = pending.get("transaction_id")
    if tool not in {"Write", "Edit", "NotebookEdit", "Bash"}:
        raise RecoveryBlocked("unknown interrupted tool")
    records = transaction_journal.pending_records(config)
    record = next((r for r in records if r.get("transaction_id") == tid), None)
    if record is not None:
        if record.get("tool") != tool:
            raise RecoveryBlocked("transaction tool identity does not match")
        status = record.get("status")
        if status in {"committed", "not_committed"} and not record.get("warnings"):
            return f"journal-verified {status}; transaction {tid}; no tool was replayed"
        # Uncertain/superseded records need separate independent resolution.
        raise RecoveryBlocked("journal evidence is inconclusive; resolve the workspace state first")
    if not external_review:
        raise RecoveryBlocked("no exact journal evidence; explicit independent host review is required")
    return "host attested independent workspace review; outcome not machine-verified; no tool was replayed"


def _recovery_history(messages: list[dict], pending: dict, evidence: str) -> list[dict]:
    call_id = pending.get("id")
    tool = pending.get("tool")
    if not isinstance(call_id, str):
        raise RecoveryBlocked("invalid pending tool ID")
    # Locate the last tool batch; a tool response must never be invented for a
    # different call or overwrite a response already durably recorded.
    index = len(messages) - 1
    while index >= 0 and messages[index].get("role") == "tool":
        index -= 1
    if index < 0 or messages[index].get("role") != "assistant":
        raise RecoveryBlocked("missing pending assistant tool batch")
    calls = messages[index].get("tool_calls")
    if not isinstance(calls, list):
        raise RecoveryBlocked("invalid pending tool batch")
    matching = [c for c in calls if isinstance(c, dict) and c.get("id") == call_id
                and isinstance(c.get("function"), dict) and c["function"].get("name") == tool]
    if len(matching) != 1:
        raise RecoveryBlocked("pending tool call does not match checkpoint")
    result = [dict(m) for m in messages]
    answered = [m for m in result[index + 1:] if m.get("tool_call_id") == call_id]
    if len(answered) > 1:
        raise RecoveryBlocked("duplicate pending tool result")
    notice = ("RECOVERY: " + evidence + ". Inspect existing effects and re-plan; "
              "do not repeat this call merely because the prior run stopped.")
    if answered:
        # Keep actual tool output; add the evidence as a separate host message
        # after any dangling sibling calls have been closed.
        cleaned = session_store.sanitize_history_for_resume(result)
        if not cleaned:
            raise RecoveryBlocked("checkpoint history is invalid")
        cleaned.append({"role": "user", "content": notice})
        return cleaned
    result.append({"role": "tool", "tool_call_id": call_id, "content": notice})
    cleaned = session_store.sanitize_history_for_resume(result)
    if not cleaned:
        raise RecoveryBlocked("checkpoint history is invalid")
    return cleaned


def recover(config, sid: str, expected_revision: int, caller: str, allow_cross: bool,
            instance: str, external_review: bool = False) -> dict:
    if not session_store.valid_id(sid):
        raise RecoveryBlocked("invalid session ID")
    lease = acquire_workspace_lease(config.workspace,
        expected_identity=bytes.fromhex(config.expected_workspace_identity))
    try:
        scope = session_store.scope_directory(config.workspace, create=False)
        if scope is None:
            raise RecoveryBlocked("session not found")
        with session_lease.acquire(scope, sid):
            meta = session_store.load_meta(config.workspace, sid)
            messages = session_store.load_messages(config.workspace, sid)
            if not meta or not messages or meta.get("revision") != expected_revision:
                raise RecoveryBlocked("session changed or its checkpoint is unavailable")
            if not allow_cross and compute_ownership(meta, caller, instance) == "other_conversation":
                raise RecoveryBlocked("session belongs to another conversation")
            if meta.get("contract_bound"):
                raise RecoveryBlocked("contract-bound sessions require a new contract delegation")
            pending = meta.get("pending_effect")
            if not isinstance(pending, dict):
                raise RecoveryBlocked("no pending effect to reconcile")
            evidence = _evidence(config, pending, external_review)
            history = _recovery_history(messages, pending, evidence)
            meta.update(pending_effect=None, status="interrupted", updated_at=time.time(),
                        recovery_evidence=evidence)
            session_store.save(config.workspace, meta, history, maintenance=False)
            return {"ok": True, "session_id": sid, "revision": meta["revision"],
                    "evidence": evidence, "replayed": False}
    finally:
        lease.release()
