"""Tiered session storage lifecycle: hot JSON -> warm gzip -> opt-in expiry."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
from contextlib import nullcontext, suppress
from pathlib import Path

from . import session_io, session_lease

logger = logging.getLogger(__name__)
MAX_SESSIONS_PER_WORKSPACE = 100
MAX_WORKSPACE_BYTES = 50 * 1024 * 1024
EMPTY_TX_DIR_MAX_AGE_SECONDS = 86_400
GLOBAL_GC_INTERVAL_SECONDS = 3600
ORPHAN_TMP_AGE_SECONDS = 3600
_SID = re.compile(r"[0-9a-f]{12,32}")

_GLOBAL_GC_LOCK = threading.Lock()
_last_global_gc = 0.0


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(lo, min(hi, value))


def archive_after_seconds() -> int:
    return _env_int("DEEPSEEK_SESSION_ARCHIVE_DAYS", 7, 1, 365) * 86_400


def expire_after_seconds() -> int:
    return _env_int("DEEPSEEK_SESSION_TTL_DAYS", 0, 0, 365) * 86_400


def auto_delete_enabled() -> bool:
    return os.getenv("DEEPSEEK_SESSION_AUTO_DELETE", "off").lower() in {"1", "true", "on"}


def max_total_bytes() -> int:
    return _env_int("DEEPSEEK_SESSION_MAX_MB", 150, 10, 2048) * 1024 * 1024


def scope_lock_path(directory: Path) -> Path:
    return directory.parent / f".{directory.name}.lock"


def _session_files(directory: Path, sid: str) -> tuple[Path, Path, Path, Path]:
    return directory / f"{sid}.meta.json", directory / f"{sid}.messages.json", directory / f"{sid}.messages.json.gz", directory / f"{sid}.messages.prev.json"


def _session_entry(directory: Path, meta_path: Path) -> dict | None:
    sid = meta_path.name[: -len(".meta.json")]
    if not _SID.fullmatch(sid):
        return None
    meta = session_io.read_private_json(meta_path, session_io.MAX_META_BYTES)
    if not isinstance(meta, dict):
        return None
    hot_path, gz_path = directory / f"{sid}.messages.json", directory / f"{sid}.messages.json.gz"
    try:
        age_ts = float(meta.get("updated_at") or 0) or meta_path.stat().st_mtime
        size = meta_path.stat().st_size
    except (OSError, TypeError, ValueError):
        return None
    has_hot = session_io.is_owned_regular(hot_path)
    for extra in (hot_path, gz_path, directory / f"{sid}.messages.prev.json"):
        if session_io.is_owned_regular(extra):
            with suppress(OSError):
                size += extra.stat().st_size
    return {"directory": directory, "sid": sid, "age": age_ts, "size": size, "has_hot": has_hot, "revision": meta.get("revision", 0),
            "recovery_pending": bool(meta.get("pending_effect")) and not meta.get("contract_bound") }


def _scan_workspace(directory: Path, active_ids: set[str]) -> tuple[list[dict], int, int]:
    entries: list[dict] = []
    active_count, active_bytes = 0, 0
    for meta_path in directory.glob("*.meta.json"):
        entry = _session_entry(directory, meta_path)
        if entry is None:
            continue
        if entry["sid"] in active_ids or entry["recovery_pending"] or session_lease.is_busy(directory, entry["sid"]):
            active_count += 1
            active_bytes += entry["size"]
        else:
            entries.append(entry)
    entries.sort(key=lambda item: item["age"])
    return entries, active_count, active_bytes


def _same_hot_file(hot_path: Path, expected: os.stat_result) -> bool:
    try:
        current = os.lstat(hot_path)
    except OSError:
        return False
    return (current.st_dev, current.st_ino, current.st_mtime_ns) == (expected.st_dev, expected.st_ino, expected.st_mtime_ns)


def _mark_meta_archived(meta_path: Path) -> None:
    try:
        meta = session_io.read_private_json(meta_path, session_io.MAX_META_BYTES)
        if isinstance(meta, dict):
            meta["archived"] = True
            meta["revision"] = int(meta.get("revision", 0)) + 1
            data = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            session_io.atomic_write_bytes(meta_path, data)
    except (OSError, ValueError) as error:
        logger.warning("session archive metadata update failed category=%s", type(error).__name__)


def _compress_session_locked(directory: Path, sid: str) -> bool:
    meta_path, hot_path, gz_path, previous = _session_files(directory, sid)
    if not session_io.is_owned_regular(hot_path):
        return False
    try:
        before = os.lstat(hot_path)
        raw = session_io.read_private_bytes(hot_path, session_io.MAX_MESSAGES_BYTES)
        if raw is None:
            return False
        meta = session_io.read_private_json(meta_path, session_io.MAX_META_BYTES)
        if not isinstance(meta, dict):
            return False
        digest = meta.get("messages_sha256")
        if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
            # Hot data may be uncommitted after a crash. Preserve the backup.
            return False
        session_io.atomic_write_bytes(gz_path, gzip.compress(raw, compresslevel=6))
        if not _same_hot_file(hot_path, before):
            with suppress(OSError):
                gz_path.unlink()
            return False
        hot_path.unlink()
        with suppress(OSError):
            previous.unlink()
    except (OSError, ValueError):
        return False
    _mark_meta_archived(meta_path)
    return True


def _compress_session(directory: Path, sid: str, *, _locked: bool = False) -> bool:
    ctx = nullcontext() if _locked else session_io.advisory_lock(scope_lock_path(directory))
    with ctx:
        try:
            with session_lease.acquire(directory, sid):
                return _compress_session_locked(directory, sid)
        except OSError:
            return False


def _delete_session(directory: Path, sid: str, *, expected_age: float | None = None,
                    expected_revision: int | None = None, dry_run: bool = False,
                    preserve_recovery: bool = True) -> bool:
    try:
        with session_lease.acquire(directory, sid):
            entry = _session_entry(directory, directory / f"{sid}.meta.json")
            if not _matches_snapshot(entry, expected_age, expected_revision):
                return False
            if preserve_recovery and entry["recovery_pending"]:
                return False
            if not dry_run:
                _unlink_session_files(directory, sid)
            return True
    except OSError:
        return False


def _matches_snapshot(entry: dict | None, age: float | None, revision: int | None) -> bool:
    return (entry is not None and (age is None or entry["age"] == age)
            and (revision is None or entry["revision"] == revision))


def _unlink_session_files(directory: Path, sid: str) -> None:
    for path in reversed(_session_files(directory, sid)):
        with suppress(FileNotFoundError):
            path.unlink()


def _cleanup_orphan_tmps(directory: Path, now: float) -> None:
    if not session_io.is_owned_dir(directory):
        return
    for tmp in directory.glob(".*.tmp"):
        with suppress(OSError):
            info = os.lstat(tmp)
            if not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode) and (now - info.st_mtime) > ORPHAN_TMP_AGE_SECONDS:
                tmp.unlink()


def _compress_entry(entry: dict, *, _locked: bool = False) -> bool:
    if not entry["has_hot"] or not _compress_session(entry["directory"], entry["sid"], _locked=_locked):
        return False
    refreshed = _session_entry(entry["directory"], entry["directory"] / f"{entry['sid']}.meta.json")
    entry["has_hot"] = False
    entry["size"] = refreshed["size"] if refreshed else entry["size"]
    # Do not substitute a concurrently refreshed revision for the selected one.
    # Only a single archival increment is eligible for the subsequent eviction.
    entry["revision"] += 1
    return True


def _evict_overflow_count(entries: list[dict], keep_count: int) -> tuple[list[dict], int]:
    if len(entries) <= keep_count:
        return entries, 0
    drop = len(entries) - keep_count
    kept, deleted = [], 0
    for entry in entries:
        if deleted < drop and _delete_session(entry["directory"], entry["sid"], expected_age=entry["age"], expected_revision=entry["revision"]):
            deleted += 1
        else:
            kept.append(entry)
    return kept, deleted


def _compress_to_budget(entries: list[dict], total: int, max_bytes: int, _locked: bool) -> tuple[int, int]:
    archived = 0
    for entry in entries:
        if total <= max_bytes:
            return archived, total
        before = entry["size"]
        if _compress_entry(entry, _locked=_locked):
            archived += 1
            total += entry["size"] - before
    return archived, total


def _delete_to_budget(entries: list[dict], total: int, max_bytes: int, _locked: bool) -> int:
    deleted = 0
    for entry in entries:
        if total <= max_bytes:
            return deleted
        ctx = nullcontext() if _locked else session_io.advisory_lock(scope_lock_path(entry["directory"]))
        with ctx:
            removed = _delete_session(entry["directory"], entry["sid"], expected_age=entry["age"], expected_revision=entry["revision"])
        if removed:
            total -= entry["size"]
            deleted += 1
    return deleted


def _trim_entries(
    entries: list[dict], max_count: int | None, max_bytes: int | None,
    *, reserved_count: int = 0, reserved_bytes: int = 0, allow_delete: bool = False, _locked: bool = False,
) -> tuple[int, int]:
    deleted = 0
    if allow_delete and max_count is not None:
        entries, deleted = _evict_overflow_count(entries, max(0, max_count - reserved_count))
    if max_bytes is None:
        return 0, deleted
    total = reserved_bytes + sum(entry["size"] for entry in entries)
    archived, total = _compress_to_budget(entries, total, max_bytes, _locked)
    if allow_delete and total > max_bytes:
        deleted += _delete_to_budget(entries, total, max_bytes, _locked)
    return archived, deleted


def _enforce_workspace_limits_locked(
    directory: Path, active_ids: set[str], clock: float,
    max_sessions: int | None, max_bytes: int | None, delete_ok: bool,
) -> dict:
    _cleanup_orphan_tmps(directory, clock)
    ttl, warm = expire_after_seconds(), archive_after_seconds()
    archived, deleted = 0, 0
    kept: list[dict] = []
    scanned, active_count, active_bytes = _scan_workspace(directory, active_ids)
    for entry in scanned:
        age = clock - entry["age"]
        if ttl > 0 and age > ttl:
            if _delete_session(directory, entry["sid"], expected_age=entry["age"], expected_revision=entry["revision"]):
                deleted += 1
            else:
                kept.append(entry)
        else:
            if age > warm and _compress_entry(entry, _locked=True):
                archived += 1
            kept.append(entry)
    a2, d2 = _trim_entries(
        kept, MAX_SESSIONS_PER_WORKSPACE if max_sessions is None else max_sessions,
        MAX_WORKSPACE_BYTES if max_bytes is None else max_bytes,
        reserved_count=active_count, reserved_bytes=active_bytes, allow_delete=delete_ok, _locked=True,
    )
    return {"archived": archived + a2, "deleted": deleted + d2}


def enforce_workspace_limits(
    directory: Path, active_ids: set[str], *, now: float | None = None,
    max_sessions: int | None = None, max_bytes: int | None = None,
    allow_delete: bool | None = None, _locked: bool = False,
) -> dict:
    """Apply orphan cleanup, warm gzip archival, and opt-in TTL/cap deletion."""
    if not session_io.is_owned_dir(directory):
        return {"archived": 0, "deleted": 0}
    clock = time.time() if now is None else now
    delete_ok = auto_delete_enabled() if allow_delete is None else allow_delete
    ctx = nullcontext() if _locked else session_io.advisory_lock(scope_lock_path(directory))
    with ctx:
        return _enforce_workspace_limits_locked(directory, active_ids, clock, max_sessions, max_bytes, delete_ok)


def _session_byte_size(directory: Path, sid: str) -> int:
    total = 0
    for path in _session_files(directory, sid):
        if session_io.is_owned_regular(path):
            with suppress(OSError):
                total += path.stat().st_size
    return total


def _unique_valid_sids(sids: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for sid in sids:
        if isinstance(sid, str) and sid not in seen and _SID.fullmatch(sid):
            seen.add(sid)
            unique.append(sid)
    return unique


def _delete_valid_targets(
    directory: Path, sids: list[str], active_ids: set[str], dry_run: bool,
    expected_ages: dict[str, float] | None = None, preserve_recovery: bool = False,
    expected_revisions: dict[str, int] | None = None,
) -> dict[str, object]:
    skipped_live, deleted_ids, freed = [], [], 0
    for sid in _unique_valid_sids(sids):
        if sid in active_ids:
            skipped_live.append(sid)
        elif session_io.is_owned_regular(directory / f"{sid}.meta.json"):
            size = _session_byte_size(directory, sid)
            if expected_ages is not None and sid not in expected_ages:
                skipped_live.append(sid)
                continue
            expected = expected_ages.get(sid) if expected_ages is not None else None
            revision = expected_revisions.get(sid, -1) if expected_revisions is not None else None
            if _delete_session(directory, sid, expected_age=expected, expected_revision=revision,
                               dry_run=dry_run, preserve_recovery=preserve_recovery):
                freed += size
                deleted_ids.append(sid)
            else:
                skipped_live.append(sid)
    return {"deleted_ids": deleted_ids, "skipped_live": skipped_live, "freed_bytes": freed}


def delete_sessions(
    directory: Path, sids: list[str], active_ids: set[str], *, dry_run: bool = False,
    expected_ages: dict[str, float] | None = None, preserve_recovery: bool = False,
    expected_revisions: dict[str, int] | None = None,
) -> dict[str, object]:
    """Explicitly delete stored sessions by ID, skipping any currently live run."""
    if not session_io.is_owned_dir(directory):
        return {"deleted_ids": [], "skipped_live": [], "freed_bytes": 0}
    with session_io.advisory_lock(scope_lock_path(directory)):
        return _delete_valid_targets(directory, sids, active_ids, dry_run, expected_ages, preserve_recovery, expected_revisions)


def prune_empty_transaction_dirs(transactions_root: Path, *, now: float | None = None) -> int:
    """Remove empty transaction hash subdirectories older than 24h."""
    if os.name == "nt" or not session_io.is_owned_dir(transactions_root):
        return 0
    clock, removed = time.time() if now is None else now, 0
    for child in transactions_root.iterdir():
        with suppress(OSError):
            if session_io.is_owned_dir(child) and (clock - os.lstat(child).st_mtime) > EMPTY_TX_DIR_MAX_AGE_SECONDS:
                if next(child.iterdir(), None) is None:
                    child.rmdir()
                    removed += 1
    return removed


def _collect_global_entries(
    sessions_root: Path, active_ids: set[str], clock: float, delete_ok: bool, summary: dict[str, int],
) -> tuple[list[dict], int]:
    all_entries: list[dict] = []
    active_bytes = 0
    for scope in sessions_root.iterdir():
        if not session_io.is_owned_dir(scope):
            continue
        res = enforce_workspace_limits(scope, active_ids, now=clock, allow_delete=delete_ok)
        summary["archived"] += res["archived"]
        summary["deleted"] += res["deleted"]
        scanned, _active_count, scope_active_bytes = _scan_workspace(scope, active_ids)
        all_entries.extend(scanned)
        active_bytes += scope_active_bytes
    return all_entries, active_bytes


def _claim_global_gc_slot(force: bool) -> bool:
    global _last_global_gc
    with _GLOBAL_GC_LOCK:
        mono = time.monotonic()
        if not force and _last_global_gc > 0 and (mono - _last_global_gc) < GLOBAL_GC_INTERVAL_SECONDS:
            return False
        _last_global_gc = mono
        return True


def run_global_gc(
    sessions_root: Path, transactions_root: Path | None, active_ids: set[str],
    *, force: bool = False, now: float | None = None, max_bytes: int | None = None, allow_delete: bool | None = None,
) -> dict:
    """Enforce global byte budget (compressing always; deleting only when opted in)."""
    if not _claim_global_gc_slot(force):
        return {"skipped": True}
    clock = time.time() if now is None else now
    delete_ok = auto_delete_enabled() if allow_delete is None else allow_delete
    summary = {"archived": 0, "deleted": 0, "tx_dirs_removed": 0}
    if session_io.is_owned_dir(sessions_root):
        _cleanup_orphan_tmps(sessions_root.parent, clock)
        entries, active_bytes = _collect_global_entries(sessions_root, active_ids, clock, delete_ok, summary)
        entries.sort(key=lambda item: item["age"])
        budget = max_total_bytes() if max_bytes is None else max_bytes
        a2, d2 = _trim_entries(entries, None, budget, reserved_bytes=active_bytes, allow_delete=delete_ok)
        summary["archived"] += a2
        summary["deleted"] += d2
    if transactions_root is not None:
        summary["tx_dirs_removed"] = prune_empty_transaction_dirs(transactions_root, now=clock)
    return summary


def start_background_startup_gc(sessions_root: Path, transactions_root: Path, active_ids_fn) -> None:
    def _worker() -> None:
        from . import session_host_sync
        try:
            session_host_sync.sync_deleted_conversations(sessions_root, active_ids_fn())
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("startup host sync failed category=%s", type(error).__name__)
        try:
            run_global_gc(sessions_root, transactions_root, active_ids_fn(), force=True)
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("startup global GC failed category=%s", type(error).__name__)

    threading.Thread(target=_worker, name="deepseek-session-gc", daemon=True).start()
