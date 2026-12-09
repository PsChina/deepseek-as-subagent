"""Fail-closed private file I/O, bounded reads, and POSIX advisory locks."""
from __future__ import annotations

import gzip
import io
import sys
import json
import os
import stat
import uuid
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from . import windows_acl, windows_file_io, windows_session_io

_WINDOWS_ERRORS = (OSError, windows_acl.WindowsAclError, windows_file_io.WindowsPathError)

MAX_META_BYTES = 1024 * 1024
MAX_MESSAGES_BYTES = 32 * 1024 * 1024
_POSIX_RO_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_POSIX_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def is_owned_dir(path: Path, *, require_private: bool = False) -> bool:
    """True when `path` is a non-symlink directory owned by the current user."""
    if os.name == "nt":
        if sys.platform != "win32":
            return False
        try:
            windows_session_io.validate_directory(path)
            return True
        except _WINDOWS_ERRORS:
            return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return False
    return not require_private or not (stat.S_IMODE(info.st_mode) & 0o077)


def is_owned_regular(path: Path) -> bool:
    """True when `path` is a non-symlink regular file owned by the current user."""
    if os.name == "nt":
        if sys.platform != "win32":
            return False
        try:
            windows_session_io.validate_regular(path)
            return True
        except _WINDOWS_ERRORS:
            return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()


def _verify_dir_fd(path: Path, *, tighten: bool) -> bool:
    descriptor = os.open(path, _POSIX_DIR_FLAGS)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        if stat.S_IMODE(info.st_mode) & 0o077:
            if not tighten:
                return False
            os.fchmod(descriptor, 0o700)
        return True
    finally:
        os.close(descriptor)


def _prepare_private_dirs(resolved_target: Path) -> None:
    base_root = Path.home() / ".deepseek-mcp"
    if resolved_target != base_root and base_root in resolved_target.parents:
        base_root.mkdir(mode=0o700, exist_ok=True)
        if not _verify_dir_fd(base_root, tighten=True):
            raise OSError("session base directory is unsafe")
    resolved_target.mkdir(parents=True, exist_ok=True, mode=0o700)


def ensure_private_dir(path: Path, *, create: bool = True) -> Path | None:
    """Ensure `path` (and ~/.deepseek-mcp when parented there) is an owned 0o700 dir."""
    if os.name == "nt":
        return _ensure_windows_directory(path, create=create)
    resolved_target = path.expanduser()
    if create:
        _prepare_private_dirs(resolved_target)
    try:
        if not _verify_dir_fd(resolved_target, tighten=create):
            if create:
                raise OSError("session directory is unsafe")
            return None
        return resolved_target
    except FileNotFoundError:
        if not create:
            return None
        raise
    except NotADirectoryError as error:
        raise OSError("session directory is not a plain directory") from error


def _ensure_windows_directory(path: Path, *, create: bool) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        target = path.expanduser()
        base = Path.home() / ".deepseek-mcp"
        if create and base in target.parents and not base.exists():
            windows_session_io.ensure_directory(base, create=True)
        return windows_session_io.ensure_directory(target, create=create)
    except _WINDOWS_ERRORS as error:
        if create:
            raise OSError("Windows session directory is unavailable or unsafe") from error
        return None


def _is_safe_regular_stat(info: os.stat_result, max_bytes: int | None) -> bool:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        return False
    return max_bytes is None or info.st_size <= max_bytes


def _open_private_regular(path: Path, max_bytes: int | None = None) -> int | None:
    if os.name == "nt":
        return None
    try:
        descriptor = os.open(path, _POSIX_RO_FLAGS)
    except OSError:
        return None
    try:
        if _is_safe_regular_stat(os.fstat(descriptor), max_bytes):
            return descriptor
    except OSError:
        pass
    os.close(descriptor)
    return None


def read_private_bytes(path: Path, max_bytes: int) -> bytes | None:
    """Safely read up to `max_bytes` from an owned non-symlink regular file."""
    if os.name == "nt":
        try:
            return windows_session_io.read(path, max_bytes)
        except _WINDOWS_ERRORS:
            return None
    descriptor = _open_private_regular(path, max_bytes=max_bytes)
    if descriptor is None:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(max_bytes + 1)
        return None if len(data) > max_bytes else data
    except OSError:
        return None


def read_private_json(path: Path, max_bytes: int = MAX_META_BYTES) -> object | None:
    raw = read_private_bytes(path, max_bytes)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def read_private_gzip_json(path: Path, max_bytes: int = MAX_MESSAGES_BYTES) -> object | None:
    if os.name == "nt":
        compressed = read_private_bytes(path, max_bytes + 1024 * 1024)
        if compressed is None:
            return None
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as handle:
                raw = handle.read(max_bytes + 1)
            return json.loads(raw.decode("utf-8")) if len(raw) <= max_bytes else None
        except (OSError, ValueError, zlib.error, EOFError):
            return None
    descriptor = _open_private_regular(path, max_bytes=max_bytes)
    if descriptor is None:
        return None
    try:
        with os.fdopen(descriptor, "rb") as raw_handle:
            with gzip.GzipFile(fileobj=raw_handle, mode="rb") as gz_handle:
                raw = gz_handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, zlib.error, EOFError):
        return None


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write a private 0o600 file via O_EXCL + O_NOFOLLOW + os.replace."""
    if os.name == "nt":
        try:
            windows_session_io.write(path, data)
            return
        except _WINDOWS_ERRORS as error:
            raise OSError("Windows session atomic write failed") from error
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temp, flags, 0o600)
    replaced = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        replaced = True
        parent = os.open(path.parent, _POSIX_DIR_FLAGS)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if not replaced:
            with suppress(OSError):
                temp.unlink()


@contextmanager
def advisory_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Cross-process exclusive POSIX flock on an owned non-symlink lock file."""
    if os.name == "nt":
        if ensure_private_dir(lock_path.parent, create=True) is None:
            raise OSError("Windows lock directory is unsafe")
        try:
            with windows_session_io.lock(lock_path, blocking=blocking):
                yield
        except (windows_acl.WindowsAclError, windows_file_io.WindowsPathError) as error:
            raise OSError("Windows session lock is unsafe") from error
        return
    import fcntl

    if ensure_private_dir(lock_path.parent, create=True) is None:
        raise OSError("lock directory is unsafe")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("lock file is unsafe")
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
