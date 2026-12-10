"""Conservative Windows host-store probes and persistent deletion evidence.

Local file absence is not authoritative on its own. Require an earlier
positive observation in the same local store, then two complete negative
scans separated by the grace interval. Never read host transcript contents.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from . import session_io, windows_file_io

_MIN_ABSENCE_SECONDS = 60
_MAX_WITNESSES = 4096


def _reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _safe_windows_path(path: Path, *, directory: bool) -> bool:
    try:
        info = os.lstat(path)
        if _reparse(info):
            return False
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            return False
        windows_file_io.validate_private_path(path, directory=directory)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def host_directory(path: Path) -> bool:
    if os.name != "nt":
        return session_io.is_owned_dir(path)
    return _safe_windows_path(path, directory=True)


def host_regular(path: Path) -> bool:
    if os.name != "nt":
        return session_io.is_owned_regular(path)
    return _safe_windows_path(path, directory=False)


def project_entry(path: Path) -> str:
    try:
        info = os.lstat(path)
        if _reparse(info):
            return "unsafe"
        if not stat.S_ISDIR(info.st_mode):
            return "other"
        return "directory" if host_directory(path) else "unsafe"
    except OSError:
        return "unsafe"


def safe_walk_dirs(root: Path, dirs: list[str]) -> bool:
    if not host_directory(root):
        dirs.clear()
        return False
    allowed = [name for name in dirs if host_directory(root / name)]
    complete = len(allowed) == len(dirs)
    dirs[:] = allowed
    return complete


def store_identity(host: str, root: Path) -> str | None:
    required = root / ("sessions" if host == "codex" else "projects")
    try:
        if not host_directory(root) or not host_directory(required):
            return None
        parts = []
        for path in (root, required):
            info = os.lstat(path)
            if not info.st_ino or _reparse(info):
                return None
            parts.append((os.path.normcase(str(path.absolute())), info.st_dev, info.st_ino))
        return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()
    except (OSError, ValueError):
        return None


def _witnesses(path: Path, identity: str) -> dict:
    data = session_io.read_private_json(path)
    if not isinstance(data, dict) or data.get("store") != identity:
        return {}
    seen = data.get("seen")
    return seen if isinstance(seen, dict) else {}


def _apply_one(seen: dict, cid: str, verdict: str, now: float) -> str:
    if verdict == "alive":
        seen[cid] = {"last_alive": now, "missing_since": None}
        return verdict
    prior = seen.get(cid)
    if not isinstance(prior, dict) or not isinstance(prior.get("last_alive"), (int, float)):
        return "unknown"
    if verdict != "deleted" or now < prior["last_alive"]:
        prior["missing_since"] = None
        return "unknown"
    missing = prior.get("missing_since")
    if not isinstance(missing, (int, float)) or missing < prior["last_alive"] or now < missing:
        prior["missing_since"] = now
        return "unknown"
    return "deleted" if now - missing >= _MIN_ABSENCE_SECONDS else "unknown"


def _filter(path: Path, identity: str, outcomes: dict[str, str], now: float, dry_run: bool) -> dict[str, str]:
    seen = _witnesses(path, identity)
    filtered = {cid: _apply_one(seen, cid, state, now) for cid, state in outcomes.items()}
    if not dry_run:
        # A bounded registry may forget older witnesses; forgotten means unknown.
        valid = [(cid, state) for cid, state in seen.items() if isinstance(state, dict)
                 and isinstance(state.get("last_alive"), (int, float))]
        bounded = dict(sorted(valid, key=lambda item: item[1]["last_alive"])[-_MAX_WITNESSES:])
        data = json.dumps({"store": identity, "seen": bounded}, separators=(",", ":")).encode("utf-8")
        session_io.atomic_write_bytes(path, data)
    return filtered


def filter_outcomes(sessions_root: Path, host: str, identity: str, outcomes: dict[str, str],
                    now: float, *, dry_run: bool) -> dict[str, str]:
    path = sessions_root / f"windows-{host}-witness.json"
    try:
        if dry_run:
            return _filter(path, identity, outcomes, now, True)
        with session_io.advisory_lock(path.with_suffix(".lock")):
            return _filter(path, identity, outcomes, now, False)
    except (OSError, ValueError, RuntimeError):
        return {cid: "alive" if state == "alive" else "unknown" for cid, state in outcomes.items()}
