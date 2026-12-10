"""Confidential session files on local Windows volumes.

New files and directories receive a protected DACL at creation, before any
transcript bytes are written. The owner, SYSTEM and administrators are trusted;
foreign read access is rejected even when foreign write access is absent.
"""
from __future__ import annotations

import os
import stat
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from . import windows_acl, windows_atomic_commit, windows_file_io as win

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = (
            ("length", wintypes.DWORD),
            ("descriptor", ctypes.c_void_p),
            ("inherit", wintypes.BOOL),
        )

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _sid_to_text = _advapi.ConvertSidToStringSidW
    _sid_to_text.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    _sid_to_text.restype = wintypes.BOOL
    _from_sddl = _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    _from_sddl.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                           ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    _from_sddl.restype = wintypes.BOOL
    _mkdir = _kernel.CreateDirectoryW
    _mkdir.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(_SecurityAttributes))
    _mkdir.restype = wintypes.BOOL


@contextmanager
def _security(*, directory: bool):
    buffer, sid = windows_acl._current_user_sid()
    text = ctypes.c_void_p()
    if not _sid_to_text(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        owner = ctypes.wstring_at(text.value)
    finally:
        windows_acl._LOCAL_FREE(text)
    flags = "OICI" if directory else ""
    sddl = f"O:{owner}D:P" + "".join(
        f"(A;{flags};FA;;;{principal})" for principal in (owner, "SY", "BA")
    )
    descriptor = ctypes.c_void_p()
    if not _from_sddl(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
    finally:
        windows_acl._LOCAL_FREE(descriptor)


@contextmanager
def _directory(path: Path, *, confidential: bool = True):
    opened = win._open_directory(path)
    try:
        if confidential:
            windows_acl.validate_private_handle(opened.handle, confidential=True)
        yield opened
    finally:
        win._close(opened.handle)


def validate_directory(path: Path) -> None:
    with _directory(path):
        pass


def ensure_directory(path: Path, *, create: bool) -> Path | None:
    try:
        validate_directory(path)
        return path
    except FileNotFoundError:
        if not create:
            return None
    # The containing directory need not hide names, but must prevent foreign
    # mutation. Only the new directory contains confidential session records.
    with _directory(path.parent, confidential=False) as parent:
        expected = win._normalized(os.path.join(parent.expected, path.name))
        with _security(directory=True) as attrs:
            if not _mkdir(expected, ctypes.byref(attrs)):
                error = ctypes.get_last_error()
                if error not in (80, 183):
                    raise ctypes.WinError(error)
        if win._final_path(parent.handle) != parent.expected:
            raise OSError("session parent changed during creation")
    validate_directory(path)
    return path


def _open_mutable(parent, name: str, *, creation: int, delete: bool = False) -> int:
    if not name or Path(name).name != name or name in {".", ".."}:
        raise OSError("invalid private session filename")
    expected = win._normalized(os.path.join(parent.expected, name))
    access = win._READ | win._WRITE | (0x10000 if delete else 0)
    with _security(directory=False) as attrs:
        opened = win._CREATE_FILE(expected, access, 0, ctypes.byref(attrs),
                                  creation, win._OPEN_REPARSE, None)
    if opened in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    handle = int(opened)
    fd = -1
    try:
        win._validate_handle(handle, expected, directory=False)
        windows_acl.validate_private_handle(handle, confidential=True)
        if win._final_path(parent.handle) != parent.expected:
            raise OSError("session parent changed while opening")
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        handle = -1
        os.set_inheritable(fd, False)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("session file is not uniquely regular")
        return fd
    except BaseException:
        if fd >= 0:
            os.close(fd)
        elif handle >= 0:
            win._close(handle)
        raise


def validate_regular(path: Path) -> None:
    with _directory(path.parent) as parent:
        handle = win._open_child(parent, path.name, confidential=True)
        fd = win._descriptor(handle)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("session file is not uniquely regular")
        finally:
            os.close(fd)


def read(path: Path, max_bytes: int) -> bytes:
    return win.read_regular(path, max_bytes=max_bytes, confidential=True)[0]


def write(path: Path, data: bytes) -> None:
    with _directory(path.parent) as parent:
        try:
            validate_regular(path)
            replace = True
        except FileNotFoundError:
            replace = False
        name = f".{path.name}.{uuid.uuid4().hex}.tmp"
        fd = _open_mutable(parent, name, creation=1, delete=True)
        published = False
        try:
            view = memoryview(data)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise OSError("session write made no progress")
                view = view[count:]
            os.fsync(fd)
            if win._final_path(parent.handle) != parent.expected:
                raise OSError("session parent changed before publication")
            windows_atomic_commit.rename(fd, parent.handle, path.name, replace=replace)
            published = True
        finally:
            if not published:
                with suppress(OSError):
                    windows_atomic_commit.mark_delete(fd)
            os.close(fd)
    validate_regular(path)


@contextmanager
def lock(path: Path, *, blocking: bool):
    deadline = time.monotonic() + 5
    with _directory(path.parent) as parent:
        while True:
            try:
                fd = _open_mutable(parent, path.name, creation=win._OPEN_ALWAYS)
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in (32, 33):
                    raise
                if not blocking or time.monotonic() >= deadline:
                    raise BlockingIOError("session lock is busy") from None
                time.sleep(0.025)
        try:
            yield
        finally:
            os.close(fd)
