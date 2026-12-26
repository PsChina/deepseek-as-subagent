"""Managed isolated Git worktrees for parallel same-repo DeepSeek delegations."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import execution_lock, session_io

WORKTREES_DIRECTORY: Path | None = None
_WORKTREE_ID = re.compile(r"^[0-9a-f]{12,32}$")
_REF_PATTERN = re.compile(r"^[A-Za-z0-9._/@~^][A-Za-z0-9._/@~^-]{0,127}$")
_SAFE_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
_GIT_TIMEOUT_SECONDS = 30.0
_MAX_DIFF_CHARS = 8_000


class WorktreeError(RuntimeError):
    """Managed Git worktree operation failed safely."""


@dataclass(frozen=True)
class WorktreeInfo:
    worktree_id: str
    repo_root: Path
    path: Path
    branch: str
    base_commit: str
    created_at: float

    def to_dict(self) -> dict[str, object]:
        return {
            "worktree_id": self.worktree_id,
            "repo_root": str(self.repo_root),
            "path": str(self.path),
            "branch": self.branch,
            "base_commit": self.base_commit,
            "created_at": self.created_at,
        }


def worktrees_root() -> Path:
    return WORKTREES_DIRECTORY or (Path.home() / ".deepseek-worktrees")


def _git_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", os.defpath)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    try:
        completed = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise WorktreeError("git executable is not available") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git command failed: {exc}") from None
    if check and completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip().splitlines()
        summary = detail[0][:240] if detail else f"exit {completed.returncode}"
        raise WorktreeError(f"git {args[0]} failed: {summary}")
    return completed


def resolve_repo_root(workspace: Path) -> Path:
    completed = _run_git(workspace, ["rev-parse", "--show-toplevel"])
    root = completed.stdout.decode("utf-8", errors="replace").strip()
    if not root:
        raise WorktreeError("workspace is not inside a Git repository")
    return Path(root).resolve()


def _scope_dir(repo_root: Path, *, create: bool) -> Path | None:
    base = session_io.ensure_private_dir(worktrees_root(), create=create)
    if base is None:
        return None
    digest = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:24]
    return session_io.ensure_private_dir(base / digest, create=create)


def _validate_worktree_id(worktree_id: str) -> str:
    if not isinstance(worktree_id, str) or _WORKTREE_ID.fullmatch(worktree_id) is None:
        raise WorktreeError("invalid worktree_id")
    return worktree_id


def _resolve_base_commit(repo_root: Path, base_ref: str) -> str:
    if not isinstance(base_ref, str) or _REF_PATTERN.fullmatch(base_ref) is None or base_ref.startswith("-"):
        raise WorktreeError("invalid base_ref")
    completed = _run_git(repo_root, ["rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"])
    commit = completed.stdout.decode("utf-8", errors="replace").strip()
    if not commit:
        raise WorktreeError(f"cannot resolve base_ref: {base_ref}")
    return commit


def create_worktree(
    workspace: Path,
    *,
    base_ref: str = "HEAD",
    worktree_id: str | None = None,
) -> WorktreeInfo:
    """Create a private managed Git worktree + branch for an isolated sub-agent run."""
    repo_root = resolve_repo_root(workspace)
    base_commit = _resolve_base_commit(repo_root, base_ref)
    wid = _validate_worktree_id(worktree_id) if worktree_id is not None else uuid.uuid4().hex[:12]
    scope = _scope_dir(repo_root, create=True)
    if scope is None:
        raise WorktreeError("private worktree storage is unavailable")
    wt_path = scope / wid
    if wt_path.exists():
        raise WorktreeError(f"worktree {wid} already exists")
    branch = f"deepseek/{wid}"
    _run_git(repo_root, ["worktree", "add", "-b", branch, str(wt_path), base_commit])
    info = WorktreeInfo(wid, repo_root, wt_path.resolve(), branch, base_commit, time.time())
    meta_bytes = json.dumps(info.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    session_io.atomic_write_bytes(scope / f"{wid}.meta.json", meta_bytes)
    return info


def _load_meta(scope: Path, wid: str) -> dict | None:
    data = session_io.read_private_json(scope / f"{wid}.meta.json", 65_536)
    if not isinstance(data, dict) or data.get("worktree_id") != wid:
        return None
    return data


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_DIFF_CHARS else text[:_MAX_DIFF_CHARS] + "\n... [truncated]"


def inspect_worktree(workspace: Path, worktree_id: str) -> dict[str, object]:
    """Return host-observed branch, commit, status, and diff summary for a managed worktree."""
    wid = _validate_worktree_id(worktree_id)
    repo_root = resolve_repo_root(workspace)
    scope = _scope_dir(repo_root, create=False)
    meta = _load_meta(scope, wid) if scope is not None else None
    if meta is None:
        raise WorktreeError(f"unknown managed worktree: {wid}")
    wt_path = Path(str(meta["path"]))
    if not wt_path.is_dir():
        return {**meta, "exists": False, "clean": True}
    base_commit = str(meta["base_commit"])
    head = _run_git(wt_path, ["rev-parse", "HEAD"], check=False).stdout.decode("utf-8", errors="replace").strip()
    ahead_raw = _run_git(wt_path, ["rev-list", "--count", f"{base_commit}..HEAD"], check=False).stdout.decode("utf-8", errors="replace").strip()
    status = _run_git(wt_path, ["status", "--porcelain", "--untracked-files=normal"], check=False).stdout.decode("utf-8", errors="replace").strip()
    diff_stat = _run_git(wt_path, ["diff", "--stat", base_commit], check=False).stdout.decode("utf-8", errors="replace").strip()
    return {
        **meta,
        "exists": True,
        "head_commit": head,
        "commits_ahead": int(ahead_raw) if ahead_raw.isdigit() else 0,
        "git_status": _clip(status),
        "diff_stat": _clip(diff_stat),
        "clean": not status and head == base_commit,
    }


def list_worktrees(workspace: Path) -> list[dict[str, object]]:
    """List every managed worktree created for this Git repository."""
    repo_root = resolve_repo_root(workspace)
    scope = _scope_dir(repo_root, create=False)
    if scope is None:
        return []
    items: list[dict[str, object]] = []
    for path in sorted(scope.glob("*.meta.json")):
        wid = path.name[: -len(".meta.json")]
        if _WORKTREE_ID.fullmatch(wid) is None:
            continue
        try:
            items.append(inspect_worktree(repo_root, wid))
        except WorktreeError:
            continue
    items.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
    return items


def _acquire_removal_lease(
    wt_path: Path, wid: str, lock_directory: Path | None,
) -> execution_lock.WorkspaceExecutionLease | None:
    if not wt_path.is_dir():
        return None
    try:
        return execution_lock.acquire_workspace_lease(wt_path, lock_directory=lock_directory)
    except execution_lock.WorkspaceLockBusy:
        raise WorktreeError(
            f"worktree {wid} is currently in use by an active DeepSeek execution"
        ) from None
    except execution_lock.WorkspaceLockError as exc:
        raise WorktreeError(f"cannot verify active lease for worktree {wid}: {exc}") from None


def remove_worktree(
    workspace: Path,
    worktree_id: str,
    *,
    delete_branch: bool = False,
    force: bool = False,
    lock_directory: Path | None = None,
) -> dict[str, object]:
    """Safely remove a managed worktree (and optionally its branch) for this repo."""
    wid = _validate_worktree_id(worktree_id)
    repo_root = resolve_repo_root(workspace)
    scope = _scope_dir(repo_root, create=False)
    meta = _load_meta(scope, wid) if scope is not None else None
    if meta is None or scope is None:
        raise WorktreeError(f"unknown managed worktree: {wid}")
    wt_path = Path(str(meta["path"])).resolve()
    if scope.resolve() not in wt_path.parents:
        raise WorktreeError("refusing to remove path outside managed worktree scope")
    lease = _acquire_removal_lease(wt_path, wid, lock_directory)
    try:
        if wt_path.exists():
            args = ["worktree", "remove", *(["--force"] if force else []), str(wt_path)]
            _run_git(repo_root, args)
        branch = str(meta.get("branch") or "")
        branch_deleted = False
        if delete_branch and branch.startswith("deepseek/"):
            completed = _run_git(repo_root, ["branch", "-D" if force else "-d", branch], check=False)
            branch_deleted = completed.returncode == 0
        meta_path = scope / f"{wid}.meta.json"
        if meta_path.exists():
            meta_path.unlink()
    finally:
        if lease is not None:
            lease.release()
    return {
        "worktree_id": wid,
        "branch": branch,
        "removed": True,
        "branch_deleted": branch_deleted,
    }
