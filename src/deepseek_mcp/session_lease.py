"""Persistent per-session native lock files; never unlink a lock inode."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from . import session_io


def lock_path(directory: Path, sid: str) -> Path:
    return directory.parent / f".{directory.name}.{sid}.run.lock"


@contextmanager
def acquire(directory: Path, sid: str):
    """Nonblocking: GC may hold a scope lock, so never wait for a run lock."""
    with session_io.advisory_lock(lock_path(directory, sid), blocking=False):
        yield


def is_busy(directory: Path, sid: str) -> bool:
    """Unknown or unavailable lock state is protected, not considered idle."""
    try:
        with acquire(directory, sid):
            return False
    except OSError:
        return True
