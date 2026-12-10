"""Sync DeepSeek sub-session deletion with host conversation lifecycles."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from . import session_gc, session_host_probes, session_io, windows_host_evidence

logger = logging.getLogger(__name__)
HOSTS = ("antigravity", "codex", "claude")
MIN_DELETE_GRACE_SECONDS = 60.0
REGISTRY_STALE_SECONDS = 7 * 86_400
_SAFE_CID = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_REGISTRY_LOCK = threading.Lock()


def valid_conversation_id(value: object) -> bool:
    return isinstance(value, str) and _SAFE_CID.fullmatch(value) is not None


def infer_host_kind(client_name: str = "") -> str:
    """Attribute the caller to antigravity, codex, claude, or unknown."""
    lowered = client_name.strip().lower()
    if "antigravity" in lowered or "cascade" in lowered:
        return "antigravity"
    if "codex" in lowered:
        return "codex"
    if "claude" in lowered:
        return "claude"
    if os.getenv("ANTIGRAVITY_CONVERSATION_ID") or os.getenv("ANTIGRAVITY_LS_ADDRESS"):
        return "antigravity"
    return "codex" if os.getenv("CODEX_THREAD_ID") else "claude" if os.getenv("CLAUDE_SESSION_ID") else "unknown"


def _load_registry(path: Path) -> dict[str, dict[str, float]]:
    reg: dict[str, dict[str, float]] = {host: {} for host in HOSTS}
    parsed = session_io.read_private_json(path, session_io.MAX_META_BYTES)
    if not isinstance(parsed, dict):
        return reg
    for host in HOSTS:
        bucket = parsed.get(host)
        if isinstance(bucket, dict):
            reg[host] = {cid: float(ts) for cid, ts in bucket.items() if valid_conversation_id(cid) and isinstance(ts, (int, float))}
    return reg


def _registry_paths(sessions_root: Path) -> tuple[Path, Path, Path]:
    parent = sessions_root if os.name == "nt" else sessions_root.parent
    return parent / "host-conversations.json", parent / ".host-conversations.lock", parent / "host-sync-status.json"


def _write_private_json(path: Path, payload: object) -> None:
    if session_io.ensure_private_dir(path.parent, create=True) is None:
        return
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    session_io.atomic_write_bytes(path, data)


def register_host_conversation(
    host: str, conversation_id: str, *, sessions_root: Path | None = None, now: float | None = None,
) -> bool:
    """Record a confirmed host conversation ID in the cross-process registry."""
    cid = conversation_id.strip() if isinstance(conversation_id, str) else ""
    if host not in HOSTS or not valid_conversation_id(cid):
        return False
    if sessions_root is None:
        from . import session_store
        sessions_root = session_store.sessions_root()
    reg_path, lock_path, _ = _registry_paths(sessions_root)
    clock = time.time() if now is None else now
    with _REGISTRY_LOCK, session_io.advisory_lock(lock_path):
        reg = _load_registry(reg_path)
        reg[host][cid] = clock
        _write_private_json(reg_path, reg)
    return True


def _collect_one_meta(scope: Path, meta_path: Path, groups: dict[str, list[dict]]) -> None:
    meta = session_io.read_private_json(meta_path, session_io.MAX_META_BYTES)
    if not isinstance(meta, dict):
        return
    sid = meta_path.name[: -len(".meta.json")]
    if meta.get("session_id") != sid:
        return
    cid = str(meta.get("conversation_id") or "").strip()
    if not valid_conversation_id(cid):
        return
    try:
        updated_at = float(meta.get("updated_at") or 0) or meta_path.stat().st_mtime
    except (OSError, TypeError, ValueError):
        return
    host_kind = str(meta.get("host_kind") or "unknown").strip().lower()
    groups.setdefault(cid, []).append({"scope": scope, "sid": sid, "updated_at": updated_at, "host_kind": host_kind,
                                    "revision": meta.get("revision", 0)})


def _collect_sessions(sessions_root: Path) -> dict[str, list[dict]]:
    if not session_io.is_owned_dir(sessions_root):
        return {}
    groups: dict[str, list[dict]] = {}
    for scope in sessions_root.iterdir():
        if session_io.is_owned_dir(scope):
            for meta_path in scope.glob("*.meta.json"):
                _collect_one_meta(scope, meta_path, groups)
    return groups


def _resolve_host(cid: str, records: list[dict], registry: dict[str, dict[str, float]]) -> str:
    explicit = {r["host_kind"] for r in records if r["host_kind"] in HOSTS}
    if len(explicit) == 1:
        return next(iter(explicit))
    if len(explicit) > 1:
        return "unknown"
    from_reg = [host for host in HOSTS if cid in registry.get(host, {})]
    return from_reg[0] if len(from_reg) == 1 else "unknown"


def _backfill_unknown_hosts(
    unknown_cids: set[str], enabled_hosts: tuple[str, ...], ag_addr: str, ag_token: str,
    c_dir: Path, cl_dir: Path, deadline: float,
) -> dict[str, set[str]]:
    if not unknown_cids:
        return {}
    hits: dict[str, set[str]] = {}
    if "antigravity" in enabled_hosts:
        hits["antigravity"] = session_host_probes.backfill_antigravity(unknown_cids, ag_addr, ag_token, deadline=deadline)
    if "codex" in enabled_hosts:
        res = session_host_probes.probe_codex_batch(unknown_cids, c_dir)
        hits["codex"] = {cid for cid, state in res.items() if state == "alive"}
    if "claude" in enabled_hosts:
        res = session_host_probes.probe_claude_batch(unknown_cids, cl_dir)
        hits["claude"] = {cid for cid, state in res.items() if state == "alive"}
    return hits


def _is_protected(cid: str, records: list[dict], active_ids: set[str], current_cid: str, cutoff: float) -> bool:
    if current_cid and cid == current_cid:
        return True
    return any(rec["sid"] in active_ids for rec in records) or max(rec["updated_at"] for rec in records) > cutoff


def _probe_host_cids(
    host: str, cids: set[str], ag_addr: str, ag_token: str, c_dir: Path, cl_dir: Path, deadline: float,
) -> dict[str, str]:
    if host == "antigravity":
        return session_host_probes.probe_antigravity_batch(cids, ag_addr, ag_token, deadline=deadline)
    if host == "codex":
        return session_host_probes.probe_codex_batch(cids, c_dir)
    if host == "claude":
        return session_host_probes.probe_claude_batch(cids, cl_dir)
    return {cid: "unknown" for cid in cids}


def _delete_cid_records(records: list[dict], active_ids: set[str], dry_run: bool) -> tuple[int, int, bool]:
    by_scope: dict[Path, list[str]] = {}
    for rec in records:
        by_scope.setdefault(rec["scope"], []).append(rec["sid"])
    deleted, freed, all_gone = 0, 0, True
    for scope, sids in by_scope.items():
        res = session_gc.delete_sessions(scope, sids, active_ids, dry_run=dry_run,
            expected_ages={rec['sid']: rec['updated_at'] for rec in records if rec['scope'] == scope},
            preserve_recovery=True,
            expected_revisions={rec["sid"]: rec.get("revision", 0) for rec in records if rec["scope"] == scope})
        deleted += len(res["deleted_ids"])  # type: ignore[arg-type]
        freed += int(res["freed_bytes"])  # type: ignore[arg-type]
        all_gone = all_gone and not bool(res["skipped_live"])
    return deleted, freed, all_gone


def _prune_registry(registry: dict[str, dict[str, float]], known_cids: set[str], cutoff: float) -> bool:
    changed = False
    for host in HOSTS:
        bucket = registry[host]
        stale = [cid for cid, ts in bucket.items() if cid not in known_cids and ts < cutoff]
        for cid in stale:
            del bucket[cid]
            changed = True
    return changed


def _merge_registry_delta(
    sessions_root: Path, known_cids: set[str], additions: dict[str, set[str]],
    removals: dict[str, set[str]], clock: float,
) -> None:
    reg_path, lock_path, _ = _registry_paths(sessions_root)
    with _REGISTRY_LOCK, session_io.advisory_lock(lock_path):
        reg = _load_registry(reg_path)
        changed = False
        for host, cids in additions.items():
            for cid in cids:
                if cid not in reg[host]:
                    changed = True
                reg[host].setdefault(cid, clock)
        for host, cids in removals.items():
            for cid in cids:
                if reg[host].pop(cid, None) is not None:
                    changed = True
        if _prune_registry(reg, known_cids, clock - REGISTRY_STALE_SECONDS):
            changed = True
        if changed:
            _write_private_json(reg_path, reg)


def _apply_verdicts(
    outcomes: dict[str, str], groups: dict[str, list[dict]], active_ids: set[str], dry_run: bool,
) -> tuple[dict[str, int], list[str], set[str], int, int]:
    stats = {"checked": len(outcomes), "alive": 0, "deleted": 0, "unknown": 0}
    deleted_cids: list[str] = []
    reg_removals: set[str] = set()
    deleted_sessions, freed_bytes = 0, 0
    for cid, verdict in outcomes.items():
        stats[verdict] += 1
        if verdict != "deleted":
            continue
        d_cnt, d_bytes, all_gone = _delete_cid_records(groups[cid], active_ids, dry_run)
        deleted_sessions += d_cnt
        freed_bytes += d_bytes
        deleted_cids.append(cid)
        if not dry_run and all_gone:
            reg_removals.add(cid)
    return stats, deleted_cids, reg_removals, deleted_sessions, freed_bytes


def _read_registry_snapshot(sessions_root: Path) -> dict[str, dict[str, float]]:
    reg_path, lock_path, _ = _registry_paths(sessions_root)
    if not session_io.is_owned_regular(reg_path):
        return {host: {} for host in HOSTS}
    with _REGISTRY_LOCK, session_io.advisory_lock(lock_path):
        return _load_registry(reg_path)


def _collect_candidates(
    groups: dict[str, list[dict]], reg: dict[str, dict[str, float]],
    enabled: tuple[str, ...], active_ids: set[str], current_cid: str, cutoff: float,
) -> dict[str, set[str]]:
    candidates: dict[str, set[str]] = {host: set() for host in enabled}
    for cid, recs in groups.items():
        host = _resolve_host(cid, recs, reg)
        if host in candidates and not _is_protected(cid, recs, active_ids, current_cid, cutoff):
            candidates[host].add(cid)
    return candidates


def _run_host_probes(
    candidates: dict[str, set[str]], groups: dict[str, list[dict]], active_ids: set[str], dry_run: bool,
    ag_addr: str, ag_token: str, c_dir: Path, cl_dir: Path, deadline: float,
    sessions_root: Path, clock: float,
) -> tuple[dict[str, dict[str, int]], list[str], dict[str, set[str]], int, int]:
    host_stats: dict[str, dict[str, int]] = {}
    deleted_cids: list[str] = []
    removals: dict[str, set[str]] = {host: set() for host in HOSTS}
    deleted_sessions, freed_bytes = 0, 0
    for host, cids in candidates.items():
        outcomes = _probe_with_evidence(host, cids, ag_addr, ag_token, c_dir, cl_dir,
                                        deadline, sessions_root, clock, dry_run)
        stats, d_cids, reg_del, d_cnt, d_bytes = _apply_verdicts(outcomes, groups, active_ids, dry_run)
        host_stats[host] = stats
        deleted_cids.extend(d_cids)
        removals[host].update(reg_del)
        deleted_sessions += d_cnt
        freed_bytes += d_bytes
    return host_stats, deleted_cids, removals, deleted_sessions, freed_bytes


def _probe_with_evidence(host, cids, ag_addr, ag_token, c_dir, cl_dir, deadline,
                         sessions_root, clock, dry_run):
    if os.name != "nt" or host == "antigravity" or not cids:
        return _probe_host_cids(host, cids, ag_addr, ag_token, c_dir, cl_dir, deadline)
    root = c_dir if host == "codex" else cl_dir
    identity = windows_host_evidence.store_identity(host, root)
    outcomes = _probe_host_cids(host, cids, ag_addr, ag_token, c_dir, cl_dir, deadline)
    if identity is None or identity != windows_host_evidence.store_identity(host, root):
        return {cid: "unknown" for cid in cids}
    return windows_host_evidence.filter_outcomes(sessions_root, host, identity, outcomes,
                                                 clock, dry_run=dry_run)


def _apply_backfill_local(reg: dict[str, dict[str, float]], additions: dict[str, set[str]], clock: float) -> None:
    for host, cids in additions.items():
        for cid in cids:
            reg[host].setdefault(cid, clock)


def _default_host_dir(override: Path | None, env_var: str, fallback_name: str) -> Path:
    if override is not None:
        return override
    return Path(os.getenv(env_var) or (Path.home() / fallback_name))


def _sync_settings(
    hosts: tuple[str, ...] | None, now: float | None, budget_seconds: float,
    ag_addr: str | None, ag_token: str | None, codex_dir: Path | None, claude_dir: Path | None,
) -> tuple[tuple[str, ...], float, float, str, str, Path, Path]:
    enabled = tuple(h for h in (hosts or HOSTS) if h in HOSTS) or HOSTS
    clock = time.time() if now is None else now
    deadline = time.monotonic() + max(0.5, budget_seconds)
    addr = os.getenv("ANTIGRAVITY_LS_ADDRESS", "") if ag_addr is None else ag_addr
    token = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "") if ag_token is None else ag_token
    c_dir = _default_host_dir(codex_dir, "CODEX_HOME", ".codex")
    cl_dir = _default_host_dir(claude_dir, "CLAUDE_CONFIG_DIR", ".claude")
    return enabled, clock, deadline, addr, token, c_dir, cl_dir


def _write_sync_status(sessions_root: Path, summary: dict[str, object]) -> None:
    try:
        _write_private_json(_registry_paths(sessions_root)[2], summary)
    except OSError as error:
        logger.warning("host sync status write failed category=%s", type(error).__name__)


def sync_deleted_conversations(
    sessions_root: Path, active_ids: set[str], *, hosts: tuple[str, ...] | None = None,
    current_conversation_id: str = "", dry_run: bool = False, now: float | None = None,
    budget_seconds: float = 10.0, antigravity_addr: str | None = None, antigravity_token: str | None = None,
    codex_dir: Path | None = None, claude_dir: Path | None = None,
) -> dict[str, object]:
    """Delete DeepSeek sub-sessions only when their confirmed host deleted the conversation."""
    # A Windows OS label without the native Win32 runtime cannot provide the
    # handle/ACL guarantees required by the Windows deletion probes.
    if os.name == "nt" and sys.platform != "win32":
        return {"ok": True, "skipped": "windows"}
    enabled, clock, deadline, ag_addr, ag_token, c_dir, cl_dir = _sync_settings(
        hosts, now, budget_seconds, antigravity_addr, antigravity_token, codex_dir, claude_dir,
    )
    reg = _read_registry_snapshot(sessions_root)
    groups = _collect_sessions(sessions_root)
    unknown = {cid for cid, recs in groups.items() if _resolve_host(cid, recs, reg) == "unknown"}
    additions = _backfill_unknown_hosts(unknown, enabled, ag_addr, ag_token, c_dir, cl_dir, deadline)
    _apply_backfill_local(reg, additions, clock)
    candidates = _collect_candidates(groups, reg, enabled, active_ids, current_conversation_id.strip(), clock - MIN_DELETE_GRACE_SECONDS)
    host_stats, deleted_cids, removals, deleted_sessions, freed_bytes = _run_host_probes(
        candidates, groups, active_ids, dry_run, ag_addr, ag_token, c_dir, cl_dir, deadline,
        sessions_root, clock,
    )
    summary: dict[str, object] = {
        "ok": True, "dry_run": dry_run, "synced_at": clock,
        "antigravity_env_present": bool(ag_addr.strip() and ag_token.strip()),
        "checked_conversations": sum(s["checked"] for s in host_stats.values()),
        "deleted_conversations": sorted(deleted_cids), "deleted_sessions": deleted_sessions,
        "freed_bytes": freed_bytes, "hosts": host_stats,
    }
    if not dry_run and (os.name != "nt" or session_io.is_owned_dir(sessions_root)):
        _merge_registry_delta(sessions_root, set(groups), additions, removals, clock)
        _write_sync_status(sessions_root, summary)
    return summary


def _parse_hook_conversation_id(kind: str) -> str:
    raw = sys.stdin.read(256 * 1024)
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict):
        return ""
    cid_key = "conversationId" if kind == "antigravity" else "session_id"
    return str(parsed.get(cid_key) or "").strip()


def _write_hook_error(status_path: Path, kind: str, error: BaseException) -> None:
    logger.warning("session hook sync failed host=%s category=%s", kind, type(error).__name__)
    try:
        _write_private_json(status_path, {"ok": False, "host": kind, "error": type(error).__name__, "synced_at": time.time()})
    except OSError:
        pass


def _run_hook(kind: str, sessions_root: Path) -> int:
    _, _, status_path = _registry_paths(sessions_root)
    try:
        cid = _parse_hook_conversation_id(kind)
        if valid_conversation_id(cid):
            register_host_conversation(kind, cid, sessions_root=sessions_root)
        hosts = HOSTS if kind == "antigravity" else ("claude", "codex")
        sync_deleted_conversations(sessions_root, set(), hosts=hosts, current_conversation_id=cid, budget_seconds=3.5)
    except (OSError, ValueError, RuntimeError) as error:
        _write_hook_error(status_path, kind, error)
    print("{}", flush=True)
    return 0


def _parse_cli_args(argv: list[str]) -> argparse.Namespace:
    from . import session_store
    parser = argparse.ArgumentParser(prog="deepseek-mcp sync-deleted")
    parser.add_argument("--host", default="auto", choices=("auto", *HOSTS))
    parser.add_argument("--from-antigravity-hook", action="store_true")
    parser.add_argument("--from-claude-hook", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sessions-dir", type=Path, default=session_store.sessions_root())
    return parser.parse_args(argv)


def cli_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `deepseek-mcp sync-deleted` and host SessionStart hooks."""
    args = _parse_cli_args(list(sys.argv[1:] if argv is None else argv))
    sessions_root = args.sessions_dir.expanduser()
    if args.from_antigravity_hook:
        return _run_hook("antigravity", sessions_root)
    if args.from_claude_hook:
        return _run_hook("claude", sessions_root)
    hosts = HOSTS if args.host == "auto" else (args.host,)
    current = os.getenv("ANTIGRAVITY_CONVERSATION_ID") or os.getenv("CODEX_THREAD_ID") or os.getenv("CLAUDE_SESSION_ID") or ""
    res = sync_deleted_conversations(sessions_root, set(), hosts=hosts, current_conversation_id=current, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False), flush=True)
    return 0
