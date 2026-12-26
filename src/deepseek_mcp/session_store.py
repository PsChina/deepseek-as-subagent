"""Private on-disk transcripts of DeepSeek delegations.

Each session is stored under ``~/.deepseek-mcp/sessions/<workspace-scope>/``:
``<id>.meta.json`` and ``<id>.messages.json`` (or compressed ``.messages.json.gz``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import suppress
from pathlib import Path

from . import session_gc, session_io, session_lease

SESSIONS_DIRECTORY: Path | None = None  # tests override; default is under HOME
MAX_SESSIONS_PER_WORKSPACE = session_gc.MAX_SESSIONS_PER_WORKSPACE
MAX_STORED_CONTENT_CHARS = 32_000
MAX_STORED_FILE_BYTES = session_io.MAX_MESSAGES_BYTES
_ALLOWED_RESUME_ROLES = frozenset({"user", "assistant", "tool"})
_ID = re.compile(r"[0-9a-f]{12,32}")
_enabled = False


def enable() -> None:
    """Turn recording on; Windows requires a confidential local storage root."""
    global _enabled
    _enabled = os.getenv("DEEPSEEK_SESSIONS", "on") != "off"
    # Do not create directories during startup or read-only queries.
    # A first recording must prove the storage root is safe before work starts.


def disable() -> None:
    global _enabled
    _enabled = False


def enabled() -> bool:
    return _enabled


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def sessions_root() -> Path:
    return SESSIONS_DIRECTORY or (Path.home() / ".deepseek-mcp" / "sessions")


def scope_directory(workspace: Path, *, create: bool = True) -> Path | None:
    root_dir = session_io.ensure_private_dir(sessions_root(), create=create)
    if root_dir is None:
        return None
    digest = hashlib_sha256_prefix(workspace)
    return session_io.ensure_private_dir(root_dir / digest, create=create)


def hashlib_sha256_prefix(workspace: Path) -> str:
    import hashlib
    return hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:24]


def _encode_json(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def messages_digest(messages: list[dict]) -> str:
    """Canonical transcript identity, independent of file compression."""
    return hashlib.sha256(_encode_json(messages)).hexdigest()


def _sanitize_content_parts(parts: list) -> tuple[list, bool]:
    cleaned: list = []
    truncated = False
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "image_url":
            cleaned.append({"type": "text", "text": "[deepseek-mcp: image payload omitted from stored transcript]"})
            truncated = True
        elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) and len(part["text"]) > MAX_STORED_CONTENT_CHARS:
            omitted = len(part["text"]) - MAX_STORED_CONTENT_CHARS
            cleaned.append({**part, "text": part["text"][:MAX_STORED_CONTENT_CHARS] + f"\n[deepseek-mcp: {omitted} characters omitted]"})
            truncated = True
        else:
            cleaned.append(part)
    return cleaned, truncated


def storable_messages(messages: list[dict]) -> tuple[list[dict], bool]:
    """Copy messages, shortening oversized text and stripping raw image base64."""
    truncated = False
    stored = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str) and len(content) > MAX_STORED_CONTENT_CHARS:
            omitted = len(content) - MAX_STORED_CONTENT_CHARS
            message = {**message, "content": content[:MAX_STORED_CONTENT_CHARS]
                       + f"\n[deepseek-mcp: {omitted} characters omitted from stored transcript]"}
            truncated = True
        elif isinstance(content, list):
            parts, part_truncated = _sanitize_content_parts(content)
            message = {**message, "content": parts}
            truncated = truncated or part_truncated
        stored.append(message)
    return stored, truncated


def save(
    workspace: Path, meta: dict, messages: list[dict] | None = None,
    *, active_ids: set[str] | None = None, maintenance: bool = True,
) -> None:
    """Persist metadata, and the conversation when given. Raises OSError/ValueError on failure."""
    session_id = meta.get("session_id")
    if not valid_id(session_id):
        raise ValueError("meta.session_id must be a valid session id")
    directory = scope_directory(workspace, create=True)
    if directory is None:
        raise OSError("private session storage is unavailable")
    live = set(active_ids or set()) | {session_id}
    auto_del = session_gc.auto_delete_enabled()
    with session_io.advisory_lock(session_gc.scope_lock_path(directory)):
        _publish_snapshot(directory, session_id, meta, messages, load_meta(workspace, session_id))
        if maintenance:
            session_gc.enforce_workspace_limits(
                directory, live, max_sessions=MAX_SESSIONS_PER_WORKSPACE, allow_delete=auto_del, _locked=True,
            )
    if maintenance:
        session_gc.run_global_gc(sessions_root(), None, live, force=False, allow_delete=auto_del)


def _publish_snapshot(directory: Path, session_id: str, meta: dict,
                      messages: list[dict] | None, prior: dict | None) -> None:
    meta["revision"] = int((prior or {}).get("revision", 0)) + 1
    if messages is not None:
        if prior is not None and not prior.get("messages_sha256"):
            previous = _read_matching_messages(directory, session_id, prior)
            if previous is not None:
                prior["messages_sha256"] = hashlib.sha256(_encode_json(previous)).hexdigest()
                session_io.atomic_write_bytes(directory / f"{session_id}.meta.json", _encode_json(prior))
        _stage_messages(directory, session_id, meta, messages, prior)
    elif prior is not None:
        meta["messages_sha256"] = prior.get("messages_sha256")
    session_io.atomic_write_bytes(directory / f"{session_id}.meta.json", _encode_json(meta))
    if messages is not None:
        # The metadata commit is the publication point. The prior snapshot
        # remains available on every crash before it, even after hot replace.
        for suffix in (".messages.prev.json", ".messages.json.gz"):
            with suppress(OSError):
                (directory / f"{session_id}{suffix}").unlink()


def _stage_messages(directory: Path, sid: str, meta: dict, messages: list[dict], prior: dict | None) -> None:
    encoded = _encode_json(messages)
    if len(encoded) > MAX_STORED_FILE_BYTES:
        raise ValueError("session transcript exceeds storage limit")
    digest = hashlib.sha256(encoded).hexdigest()
    hot = directory / f"{sid}.messages.json"
    existing = session_io.read_private_bytes(hot, MAX_STORED_FILE_BYTES)
    if existing != encoded:
        _preserve_committed_messages(directory, sid, prior, existing, digest)
        session_io.atomic_write_bytes(hot, encoded)
    meta["messages_sha256"] = digest
    meta["archived"] = False


def _preserve_committed_messages(directory: Path, sid: str, prior: dict | None,
                                 hot: bytes | None, new_digest: str) -> None:
    if prior is None or prior.get("messages_sha256") == new_digest:
        return
    # The ordinary hot-file path needs no JSON parse or second serialization.
    if hot is not None and hashlib.sha256(hot).hexdigest() == prior.get("messages_sha256"):
        previous = hot
    else:
        old = _read_matching_messages(directory, sid, prior)
        if old is None:
            return
        previous = _encode_json(old)
    session_io.atomic_write_bytes(directory / f"{sid}.messages.prev.json", previous)


def load_meta(workspace: Path, session_id: str) -> dict | None:
    if not valid_id(session_id):
        return None
    directory = scope_directory(workspace, create=False)
    if directory is None:
        return None
    value = session_io.read_private_json(directory / f"{session_id}.meta.json", session_io.MAX_META_BYTES)
    if not isinstance(value, dict) or value.get("session_id") != session_id:
        return None
    return value


def load_messages(workspace: Path, session_id: str) -> list[dict] | None:
    if not valid_id(session_id):
        return None
    directory = scope_directory(workspace, create=False)
    if directory is None:
        return None
    meta = load_meta(workspace, session_id)
    return _read_matching_messages(directory, session_id, meta) if meta is not None else None


def _read_matching_messages(directory: Path, sid: str, meta: dict) -> list[dict] | None:
    digest = meta.get("messages_sha256")
    for suffix in (".messages.json", ".messages.json.gz", ".messages.prev.json"):
        path = directory / f"{sid}{suffix}"
        if suffix.endswith(".gz"):
            value = session_io.read_private_gzip_json(path, MAX_STORED_FILE_BYTES)
        else:
            value = session_io.read_private_json(path, MAX_STORED_FILE_BYTES)
        if not isinstance(value, list):
            continue
        if digest is None or hashlib.sha256(_encode_json(value)).hexdigest() == digest:
            return value
    return None


def load_snapshot(workspace: Path, session_id: str) -> tuple[dict | None, list[dict] | None, bool]:
    """Read metadata and transcript under the same scope lock."""
    if not valid_id(session_id):
        return None, None, False
    directory = scope_directory(workspace, create=False)
    if directory is None:
        return None, None, False
    with session_io.advisory_lock(session_gc.scope_lock_path(directory)):
        meta = load_meta(workspace, session_id)
        if meta is None:
            return None, None, False
        busy = session_lease.is_busy(directory, session_id)
        return meta, load_messages(workspace, session_id), busy


def _read_valid_meta_entry(path: Path) -> tuple[float, dict] | None:
    stem = path.name[: -len(".meta.json")]
    if not valid_id(stem):
        return None
    value = session_io.read_private_json(path, session_io.MAX_META_BYTES)
    if not isinstance(value, dict) or value.get("session_id") != stem:
        return None
    try:
        ts = float(value.get("updated_at")) if value.get("updated_at") else path.stat().st_mtime
        return ts, value
    except (OSError, TypeError, ValueError):
        return None


def list_meta(workspace: Path, limit: int) -> list[dict]:
    """Newest sessions first (by updated_at, falling back to mtime), metadata only."""
    directory = scope_directory(workspace, create=False)
    if directory is None:
        return []
    items = [entry for path in directory.glob("*.meta.json") if (entry := _read_valid_meta_entry(path)) is not None]
    items.sort(key=lambda pair: pair[0], reverse=True)
    selected = items if limit <= 0 else items[:limit]
    return [value for _ts, value in selected]


def workspace_storage_stats(workspace: Path) -> dict[str, object]:
    directory = scope_directory(workspace, create=False)
    if directory is None:
        return {"bytes": 0, "archived_count": 0, "soft_limit_bytes": session_gc.MAX_WORKSPACE_BYTES, "over_soft_limit": False}
    total_bytes = 0
    archived = 0
    for path in directory.iterdir():
        if session_io.is_owned_regular(path):
            with suppress(OSError):
                total_bytes += path.stat().st_size
                if path.name.endswith(".messages.json.gz"):
                    archived += 1
    return {
        "bytes": total_bytes, "archived_count": archived,
        "soft_limit_bytes": session_gc.MAX_WORKSPACE_BYTES,
        "over_soft_limit": total_bytes > session_gc.MAX_WORKSPACE_BYTES,
    }


def _collect_trailing_tool_ids(cleaned: list[dict]) -> tuple[int, set[str]]:
    idx = len(cleaned) - 1
    answered: set[str] = set()
    while idx >= 0 and cleaned[idx].get("role") == "tool":
        call_id = cleaned[idx].get("tool_call_id")
        if isinstance(call_id, str):
            answered.add(call_id)
        idx -= 1
    return idx, answered


def _close_dangling_tool_calls(cleaned: list[dict]) -> list[dict]:
    idx, answered = _collect_trailing_tool_ids(cleaned)
    if idx < 0 or cleaned[idx].get("role") != "assistant":
        return cleaned
    calls = cleaned[idx].get("tool_calls")
    if not isinstance(calls, list):
        return cleaned
    for call in calls:
        call_id = call.get("id") if isinstance(call, dict) else None
        if isinstance(call_id, str) and call_id not in answered:
            cleaned.append({
                "role": "tool", "tool_call_id": call_id,
                "content": "ERROR: previous run stopped before this tool call finished",
            })
    return cleaned


def sanitize_history_for_resume(messages: list[dict]) -> list[dict]:
    """Validate stored messages, reject injected trailing roles, and close dangling tools."""
    if not messages or not all(isinstance(item, dict) for item in messages):
        return []
    first = messages[0]
    if first.get("role") != "system" or not isinstance(first.get("content"), str):
        return []
    if any(msg.get("role") not in _ALLOWED_RESUME_ROLES for msg in messages[1:]):
        return []
    return _close_dangling_tool_calls(list(messages))
