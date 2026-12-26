"""Bounded, read-only host-observed workspace change summary after coding runs."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 5.0
_MAX_OUTPUT_CHARS = 6_000
_SAFE_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")


def _git_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", os.defpath)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(workspace: Path, args: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=workspace,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    text = completed.stdout.decode("utf-8", errors="replace").strip()
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n... [diff summary truncated]"
    return text


def _mutated_paths(mutations: list[dict] | None) -> list[str]:
    paths: list[str] = []
    for item in mutations or ():
        path = item.get("path") if isinstance(item, dict) else None
        if isinstance(path, str) and path not in paths:
            paths.append(path)
    return paths


def _git_diff_stat(workspace: Path) -> str:
    staged = _run_git(workspace, ["diff", "--cached", "--stat"])
    unstaged = _run_git(workspace, ["diff", "--stat"])
    return "\n".join(part for part in (staged, unstaged) if part)


def collect_host_diff(
    workspace: Path,
    mutations: list[dict] | None,
    capability: str,
) -> dict[str, object] | None:
    """Return independently observed mutated files and git diff/status summary."""
    if capability != "coding":
        return None
    mutated = _mutated_paths(mutations)
    git_status = _run_git(workspace, ["status", "--porcelain", "--untracked-files=normal"])
    combined_stat = _git_diff_stat(workspace) if git_status is not None else ""
    if not mutated and not git_status and not combined_stat:
        return None
    payload: dict[str, object] = {}
    if mutated:
        payload["mutated_files"] = mutated
    if git_status:
        payload["git_status"] = git_status
    if combined_stat:
        payload["diff_stat"] = combined_stat
    return payload
