"""Record DeepSeek runs as traceable sessions and continue them safely."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from . import agent_loop, session_gc, session_host_sync, session_io, session_lease, session_store, session_trace
from .config import Config
from .provider_retry import AgentBudgetExceeded, MutationOutcomeError, ProviderOutputError
from .mutation_outcome import mutation_failure_message, records_from_result

logger = logging.getLogger(__name__)
PREVIEW_CHARS = 4000
SERVER_INSTANCE_ID = f"srv-{uuid.uuid4().hex[:8]}"
HostKind = Literal["antigravity", "codex", "claude", "unknown"]
_VALID_HOSTS = frozenset({"antigravity", "codex", "claude", "unknown"})
_ENV_CONVERSATION_VARS = (
    ("CODEX_THREAD_ID", "codex"),
    ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
    ("CLAUDE_SESSION_ID", "claude"),
)


@dataclass(frozen=True)
class ResumeRequest:
    meta: Mapping[str, Any]
    history: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        if not session_store.valid_id(self.meta.get("session_id")):
            raise ValueError("ResumeRequest requires a valid session_id")
        if self.meta.get("capability") not in {"coding", "readonly"}:
            raise ValueError("ResumeRequest requires a valid capability")
        if not self.history or not isinstance(self.history[0], dict) or self.history[0].get("role") != "system":
            raise ValueError("ResumeRequest requires history starting with a system message")
        object.__setattr__(self, "meta", MappingProxyType(dict(self.meta)))
        object.__setattr__(self, "history", tuple(dict(item) for item in self.history))


@dataclass(frozen=True)
class SessionOrigin:
    conversation_id: str = ""
    label: str = ""
    client_name: str = ""
    host_kind: HostKind = "unknown"
    model_choice: str = ""

    def __post_init__(self) -> None:
        if self.host_kind not in _VALID_HOSTS:
            raise ValueError(f"invalid host_kind: {self.host_kind!r}")


RESUME: ContextVar[ResumeRequest | None] = ContextVar("deepseek_resume", default=None)
ORIGIN: ContextVar[SessionOrigin | None] = ContextVar("deepseek_origin", default=None)
_ACTIVE: dict[str, "SessionRecorder"] = {}
_ACTIVE_LOCK = threading.Lock()


def active_recorder(session_id: str) -> "SessionRecorder | None":
    with _ACTIVE_LOCK:
        return _ACTIVE.get(session_id)


def active_session_ids() -> set[str]:
    with _ACTIVE_LOCK:
        return set(_ACTIVE)


def sanitize_tag(value: object, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch >= " " and ch != "\x7f").strip()
    return cleaned[:max_len]


def env_conversation_id() -> tuple[str, HostKind]:
    for env_name, host in _ENV_CONVERSATION_VARS:
        value = sanitize_tag(os.getenv(env_name, ""), 128)
        if value:
            return value, host  # type: ignore[return-value]
    return "", "unknown"


def resolve_conversation_id(conversation_id: str = "") -> tuple[str, bool]:
    """Return authoritative env conversation_id when present, else caller tag."""
    env_cid, _ = env_conversation_id()
    if env_cid:
        return env_cid, True
    return sanitize_tag(conversation_id, 128), False


def client_name_from_context(ctx: object | None) -> str:
    try:
        info = ctx.session.client_params.clientInfo  # type: ignore[union-attr]
        return sanitize_tag(getattr(info, "name", ""), 64)
    except (AttributeError, TypeError, LookupError, ValueError):
        return ""


def make_origin(
    conversation_id: str = "", label: str = "", ctx: object | None = None, *, model_choice: str = "",
) -> SessionOrigin:
    conv, _ = resolve_conversation_id(conversation_id)
    client = client_name_from_context(ctx)
    raw_host = session_host_sync.infer_host_kind(client)
    host: HostKind = raw_host if raw_host in _VALID_HOSTS else "unknown"  # type: ignore[assignment]
    return SessionOrigin(
        conversation_id=conv, label=sanitize_tag(label, 128),
        client_name=client, host_kind=host, model_choice=sanitize_tag(model_choice, 16),
    )


def append_session_hint(message: str, error: BaseException) -> str:
    sid = getattr(error, "session_id", None)
    if not sid:
        return message
    return f"{message}\n[deepseek-mcp session] {sid} (trace: get_deepseek_session; continue: resume_deepseek / resume_deepseek_readonly)"


def _model_choice(config: Config, requested: str = "") -> str:
    if requested in {"flash", "pro"}:
        return requested
    return "flash" if config.model == config.flash_model else "pro" if config.model == config.pro_model else "flash"


def _resolve_ownership_pair(prior: Mapping[str, Any], origin: SessionOrigin) -> tuple[str, str]:
    prior_conv = str(prior.get("conversation_id") or "").strip()
    prior_host = str(prior.get("host_kind") or "unknown").strip().lower()
    if prior_host not in _VALID_HOSTS:
        prior_host = "unknown"
    if not prior:
        return origin.conversation_id, origin.host_kind
    if not origin.conversation_id or origin.conversation_id == prior_conv:
        return prior_conv, prior_host
    return origin.conversation_id, origin.host_kind


def _safe_error_summary(error: BaseException | None) -> str | None:
    if error is None:
        return None
    if isinstance(error, agent_loop.AgentLoopCancelled):
        return "cancelled"
    if isinstance(error, (AgentBudgetExceeded, agent_loop.AgentIncompleteResponse, ProviderOutputError, MutationOutcomeError)):
        return f"{type(error).__name__}: {error}"[:PREVIEW_CHARS]
    if isinstance(error, agent_loop.AgentLoopError):
        return "AgentLoopError"
    return type(error).__name__


def _initial_meta(config: Config, task: str, session_id: str | None, resume: ResumeRequest | None, origin: SessionOrigin) -> dict[str, Any]:
    prior = resume.meta if resume else {}
    now = time.time()
    resolved_sid = str(prior["session_id"]) if resume else (session_id if session_store.valid_id(session_id) else uuid.uuid4().hex[:12])
    conv_id, host_kind = _resolve_ownership_pair(prior, origin)
    return {
        "version": 1, "session_id": resolved_sid, "workspace": str(config.workspace),
        "messages_sha256": prior.get("messages_sha256"), "pending_effect": None,
        "checkpoint_version": 1,
        "conversation_id": conv_id, "label": origin.label or prior.get("label", ""),
        "server_instance_id": SERVER_INSTANCE_ID, "client_name": origin.client_name or prior.get("client_name", ""),
        "host_kind": host_kind, "capability": config.delegation_capability,
        "model": config.model, "model_choice": _model_choice(config, origin.model_choice),
        "contract_bound": config.effective_policy is not None, "status": "running",
        "archived": bool(prior.get("archived", False)),
        "created_at": prior.get("created_at", now), "updated_at": now,
        "first_task": prior.get("first_task") or task[:PREVIEW_CHARS], "last_task": task[:PREVIEW_CHARS],
        "runs": int(prior.get("runs", 0)) + 1, "turns": int(prior.get("turns", 0)),
        "tool_calls": int(prior.get("tool_calls", 0)), "tokens": int(prior.get("tokens", 0)),
        "prompt_tokens": int(prior.get("prompt_tokens", 0)), "cache_hit_tokens": int(prior.get("cache_hit_tokens", 0)),
        "duration_seconds": float(prior.get("duration_seconds", 0)), "final_message": prior.get("final_message", ""),
        "files_read": list(prior.get("files_read", [])), "files_modified": list(prior.get("files_modified", [])),
        "commands_run": list(prior.get("commands_run", [])), "error": None, "truncated": bool(prior.get("truncated", False)),
    }


class SessionRecorder:
    def __init__(self, config: Config, task: str, session_id: str | None, resume: ResumeRequest | None) -> None:
        self.workspace = config.workspace
        self._lock = threading.Lock()
        self.messages: list[dict] = []
        self._bound = False
        self._resumed = resume is not None
        self._last_checkpoint: tuple[str, dict | None] | None = None
        self.meta = _initial_meta(config, task, session_id, resume, ORIGIN.get() or SessionOrigin())

    @property
    def session_id(self) -> str:
        return self.meta["session_id"]

    def bind(self, messages: list[dict]) -> None:
        """Track the agent's live conversation list (read by in-flight queries)."""
        with self._lock:
            self.messages = messages
            self._bound = True

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self.messages)

    def meta_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.meta)

    def start(self) -> None:
        with _ACTIVE_LOCK:
            _ACTIVE[self.session_id] = self
        try:
            self._persist(None, required=True)
        except BaseException:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(self.session_id, None)
            raise

    def checkpoint(self, *, pending_effect: dict | None = None) -> None:
        """Write a durable boundary before effects and after tool responses."""
        with self._lock:
            stored, truncated = session_store.storable_messages(list(self.messages))
            fingerprint = (session_store.messages_digest(stored), pending_effect)
            if self._last_checkpoint == fingerprint:
                return
            old_pending = self.meta.get("pending_effect")
            self.meta["pending_effect"] = pending_effect
            self.meta["truncated"] = self.meta["truncated"] or truncated
        try:
            self._persist(stored, required=True, maintenance=False)
            with self._lock:
                self._last_checkpoint = (fingerprint[0], dict(pending_effect) if pending_effect is not None else None)
        except BaseException:
            # An inconclusive post-effect checkpoint must never clear the intent.
            with self._lock:
                self.meta["pending_effect"] = old_pending or pending_effect
            raise

    def _apply_stats_locked(self, stats: dict[str, Any] | None) -> None:
        if not isinstance(stats, dict):
            return
        tokens = stats.get("tokens") or {}
        self.meta["turns"] += int(stats.get("turns_used", 0))
        self.meta["tool_calls"] += int(stats.get("tool_calls", 0))
        self.meta["tokens"] += int(tokens.get("total", 0))
        self.meta["prompt_tokens"] += int(tokens.get("prompt", 0))
        self.meta["cache_hit_tokens"] += int(tokens.get("cache_hit", 0))
        self.meta["duration_seconds"] += float(stats.get("duration_seconds", 0))
        if "final_message" in stats:
            self.meta["final_message"] = str(stats.get("final_message", ""))[:PREVIEW_CHARS]
        if isinstance(stats.get("cost"), dict):
            self.meta["cost"] = stats["cost"]

    def finish(self, result: dict | None = None, error: BaseException | None = None) -> None:
        try:
            stats = result if result is not None else getattr(error, "progress", None)
            with self._lock:
                self.meta["status"] = "completed" if error is None else "cancelled" if isinstance(error, agent_loop.AgentLoopCancelled) else "failed"
                self.meta["error"] = _safe_error_summary(error)
                self._apply_stats_locked(stats)
                snap = list(self.messages)
                keep_prior = self._resumed and not self._bound
                if not keep_prior:
                    self.meta.update(session_trace.extract_activity(snap))
                    stored, truncated = session_store.storable_messages(snap)
                    self.meta["truncated"] = self.meta["truncated"] or truncated
                else:
                    stored = None
            self._persist(stored, required=error is None)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(self.session_id, None)

    def _persist(self, messages: list[dict] | None, *, required: bool = False, maintenance: bool = True) -> None:
        with self._lock:
            self.meta["updated_at"] = time.time()
            meta_copy = dict(self.meta)
        try:
            session_store.save(self.workspace, meta_copy, messages, active_ids=active_session_ids(), maintenance=maintenance)
            with self._lock:
                self.meta["revision"] = meta_copy.get("revision")
                if messages is not None:
                    self.meta["archived"] = False
                    self.meta["messages_sha256"] = meta_copy.get("messages_sha256")
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("session record not persisted category=%s", type(error).__name__)
            if required:
                raise agent_loop.AgentLoopError("durable session checkpoint failed; execution stopped safely") from error
            return
        if maintenance:
            _register_host_best_effort(meta_copy)


def _register_host_best_effort(meta_copy: dict) -> None:
    cid, host = str(meta_copy.get("conversation_id") or ""), str(meta_copy.get("host_kind") or "")
    if not cid or host not in session_host_sync.HOSTS:
        return
    try:
        session_host_sync.register_host_conversation(host, cid, sessions_root=session_store.sessions_root())
    except (OSError, ValueError, RuntimeError) as error:
        logger.warning("host registry update failed category=%s", type(error).__name__)


def mark_session_cancelled(workspace: Path, session_id: str) -> None:
    """Update persisted session status to cancelled when late cancellation wins."""
    if not session_store.valid_id(session_id):
        return
    scope = session_store.scope_directory(workspace, create=False)
    if scope is None:
        return
    try:
        with session_io.advisory_lock(session_gc.scope_lock_path(scope)):
            meta = session_store.load_meta(workspace, session_id)
            if isinstance(meta, dict) and meta.get("status") == "completed":
                meta["status"] = "cancelled"
                meta["error"] = "cancelled"
                meta["revision"] = int(meta.get("revision", 0)) + 1
                meta["updated_at"] = time.time()
                data = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                session_io.atomic_write_bytes(scope / f"{session_id}.meta.json", data)
    except (OSError, ValueError) as error:
        logger.warning("late cancel metadata update failed category=%s", type(error).__name__)


def run_agent(task: str, config: Config, *, session_id: str | None = None, **kwargs: Any) -> dict:
    """Drop-in for ``agent_loop.run_agent`` that records a resumable session."""
    resume = RESUME.get()
    history = [dict(item) for item in resume.history] if resume else None
    if not session_store.enabled() and resume is None:
        return agent_loop.run_agent(task, config, history=history, **kwargs)
    recorder = SessionRecorder(config, task, session_id, resume)
    scope = session_store.scope_directory(config.workspace, create=True)
    if scope is None:
        raise agent_loop.AgentLoopError("private session storage is unavailable")
    try:
        with session_lease.acquire(scope, recorder.session_id):
            if resume is not None:
                _validate_current_resume(config.workspace, resume, scope)
            elif session_store.load_meta(config.workspace, recorder.session_id) is not None:
                raise agent_loop.AgentLoopError("session ID is already in use")
            return _run_recorded(recorder, task, config, history, kwargs)
    except BlockingIOError:
        raise agent_loop.AgentLoopError("session is active in another process") from None


def _validate_current_resume(workspace: Path, resume: ResumeRequest, scope: Path) -> None:
    sid = str(resume.meta["session_id"])
    with session_io.advisory_lock(session_gc.scope_lock_path(scope)):
        meta = session_store.load_meta(workspace, sid)
        messages = session_store.load_messages(workspace, sid)
        if meta != dict(resume.meta) or not messages or session_store.sanitize_history_for_resume(messages) != list(resume.history):
            raise agent_loop.AgentLoopError("session changed since resume preparation; load it again")
        if meta.get("pending_effect") or meta.get("contract_bound") or (meta.get("status") == "running" and not meta.get("checkpoint_version")):
            raise agent_loop.AgentLoopError("session cannot be resumed before recovery or with a prior contract")


def _run_recorded(recorder: SessionRecorder, task: str, config: Config, history, kwargs) -> dict:
    recorder.start()
    try:
        result = agent_loop.run_agent(task, config, recorder=recorder, history=history, **kwargs)
    except BaseException as error:
        recorder.finish(error=error)
        with suppress(AttributeError, TypeError):
            setattr(error, "session_id", recorder.session_id)
        raise
    _finish_success(recorder, result)
    result["session_id"] = recorder.session_id
    result["context_health"] = session_trace.context_health(recorder.meta_snapshot(), recorder.snapshot())["status"]
    return result


def _finish_success(recorder: SessionRecorder, result: dict) -> None:
    """Keep known mutation evidence visible even when terminal persistence fails."""
    try:
        recorder.finish(result=result)
    except agent_loop.AgentLoopError as failure:
        records = records_from_result(result)
        error = MutationOutcomeError(mutation_failure_message(records, failure), tuple(records)) if records else failure
        error.session_id = recorder.session_id
        error.progress = result
        if error is failure:
            raise
        raise error from None
