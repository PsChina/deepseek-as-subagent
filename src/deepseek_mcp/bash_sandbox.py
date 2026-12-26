"""OS and container sandbox wrappers for bounded workspace command execution."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .provider_routing import BASH_SANDBOX_MODES

MAX_SANDBOX_STREAM_BYTES = 25_000
_SANDBOX_STOP_SECONDS = 5
_DOCKER_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]{0,255}@sha256:[0-9a-f]{64}$")
_SENSITIVE_HOME_SUBPATHS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".deepseek-mcp",
    ".docker", ".config/gcloud", ".config/gh", ".npmrc", ".pypirc", ".netrc",
)
_SAFE_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC")


class SandboxUnavailableError(RuntimeError):
    """Requested OS or container sandbox backend is unavailable or misconfigured."""


@dataclass(frozen=True)
class SandboxedCommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_total: int
    stderr_total: int
    timed_out: bool
    sandbox: str
    duration_ms: int


@dataclass
class _BoundedCapture:
    data: bytearray = field(default_factory=bytearray)
    total: int = 0
    error: BaseException | None = None

    def append(self, chunk: bytes) -> None:
        self.total += len(chunk)
        remaining = MAX_SANDBOX_STREAM_BYTES - len(self.data)
        if remaining > 0:
            self.data.extend(chunk[:remaining])


def _resolve_auto_sandbox() -> str:
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        return "sandbox_exec"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        return "bwrap"
    raise SandboxUnavailableError(
        "no OS sandbox backend available (requires macOS sandbox-exec or Linux bwrap); "
        "configure bash_sandbox='docker' or 'trusted_host' explicitly"
    )


def _require_docker_sandbox(docker_image: str | None) -> str:
    if not shutil.which("docker"):
        raise SandboxUnavailableError("docker sandbox requires the docker CLI")
    if not isinstance(docker_image, str) or _DOCKER_IMAGE.fullmatch(docker_image) is None:
        raise SandboxUnavailableError(
            "docker sandbox requires sandbox_docker_image pinned by @sha256:<64 hex>"
        )
    return "docker"


def resolve_sandbox_mode(requested: str, *, docker_image: str | None = None) -> str:
    """Resolve and validate the requested sandbox mode fail-closed."""
    if requested not in BASH_SANDBOX_MODES:
        raise SandboxUnavailableError(f"unsupported sandbox mode: {requested!r}")
    if requested == "trusted_host":
        return "trusted_host"
    if requested == "auto":
        return _resolve_auto_sandbox()
    if requested == "sandbox_exec":
        if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
            raise SandboxUnavailableError("sandbox_exec requires macOS /usr/bin/sandbox-exec")
        return "sandbox_exec"
    if requested == "bwrap":
        if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
            raise SandboxUnavailableError("bwrap sandbox requires Linux bubblewrap")
        return "bwrap"
    return _require_docker_sandbox(docker_image)


def _sbpl_quote(path: Path) -> str:
    raw = str(path.resolve())
    if any(ch in raw for ch in ('"', "\\", "\n", "\r", "\x00")):
        raise SandboxUnavailableError("path contains characters unsafe for sandbox-exec profile")
    return f'"{raw}"'


def _build_seatbelt_profile(workspace: Path, tmp_dir: Path) -> str:
    ws = _sbpl_quote(workspace)
    tmp = _sbpl_quote(tmp_dir)
    home = Path.home().resolve()
    deny_rules = [
        f"  (subpath {_sbpl_quote(home / sub)})"
        for sub in _SENSITIVE_HOME_SUBPATHS
    ]
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(deny file-write*)",
        "(allow file-write*",
        f"  (subpath {ws})",
        f"  (subpath {tmp})",
        '  (literal "/dev/null")',
        '  (literal "/dev/zero")',
        '  (literal "/dev/tty"))',
        "(deny file-read*",
        *deny_rules,
        ")",
    ])


def _bwrap_mask_entry(candidate: Path, workspace: Path, seen: set[Path]) -> list[str]:
    try:
        if not candidate.exists():
            return []
        resolved = candidate.resolve()
    except OSError:
        return []
    if resolved == workspace or workspace in resolved.parents or resolved in seen:
        return []
    seen.add(resolved)
    if resolved.is_dir():
        return ["--tmpfs", str(resolved)]
    if resolved.is_file():
        return ["--ro-bind", "/dev/null", str(resolved)]
    return []


def _bwrap_home_masks(home: Path, workspace: Path) -> list[str]:
    """Hide sensitive credential paths under $HOME without masking user toolchains."""
    try:
        if not home.is_dir():
            return []
    except OSError:
        return []
    args: list[str] = []
    seen: set[Path] = set()
    for sub in _SENSITIVE_HOME_SUBPATHS:
        args.extend(_bwrap_mask_entry(home / sub, workspace, seen))
    return args


def build_sandbox_argv(
    mode: str,
    command: str,
    workspace: Path,
    tmp_dir: Path,
    *,
    docker_image: str | None = None,
) -> list[str]:
    """Construct the hardened argv for a validated sandbox backend."""
    resolved_ws = workspace.resolve()
    if mode == "trusted_host":
        if os.name == "nt":
            return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/s", "/c", command]
        return ["/bin/sh", "-c", command]
    if mode == "sandbox_exec":
        profile = _build_seatbelt_profile(resolved_ws, tmp_dir)
        return ["/usr/bin/sandbox-exec", "-p", profile, "/bin/sh", "-c", command]
    if mode == "bwrap":
        bwrap = shutil.which("bwrap") or "bwrap"
        home = Path.home().resolve()
        return [
            bwrap, "--unshare-net", "--die-with-parent", "--new-session",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp",
            *_bwrap_home_masks(home, resolved_ws),
            "--bind", str(resolved_ws), str(resolved_ws),
            "--chdir", str(resolved_ws),
            "/bin/sh", "-c", command,
        ]
    assert docker_image is not None
    return [
        shutil.which("docker") or "docker",
        "run", "--rm", "--pull=never", "--network=none",
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=64", "--memory=512m", "--cpus=1",
        "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "-v", f"{resolved_ws}:/workspace:rw", "-w", "/workspace",
        "--user", "65534:65534", docker_image, "/bin/sh", "-c", command,
    ]


def _sandbox_env(workspace: Path, tmp_dir: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", os.defpath)
    home = str(workspace)
    env["HOME"] = home
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    if os.name == "nt":
        drive, path = os.path.splitdrive(home)
        env["USERPROFILE"] = home
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = path or os.sep
    return env


def _drain(stream, capture: _BoundedCapture) -> None:
    try:
        while chunk := stream.read(8192):
            capture.append(chunk)
    except BaseException as exc:
        capture.error = exc


def _attach_windows_job(process: subprocess.Popen[bytes]):
    if os.name != "nt":
        return None
    from .bash_tool import _create_windows_job
    return _create_windows_job(process)


def _stop_windows_tree(process: subprocess.Popen[bytes]) -> None:
    from .bash_tool import _stop_windows_process_tree
    _stop_windows_process_tree(process)


def _stop_tree(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            _stop_windows_tree(process)
        process.wait(timeout=_SANDBOX_STOP_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _close_sandbox_streams(process: subprocess.Popen[bytes], readers: list[threading.Thread]) -> None:
    for reader in readers:
        reader.join(_SANDBOX_STOP_SECONDS)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _run_process_bounded(
    argv: list[str], workspace: Path, env: dict[str, str], timeout: int,
) -> tuple[int, _BoundedCapture, _BoundedCapture, bool]:
    options: dict[str, object] = {"start_new_session": os.name == "posix"}
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen(
        argv, shell=False, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=workspace, env=env, close_fds=True, **options,
    )
    job = None
    try:
        job = _attach_windows_job(process)
    except BaseException:
        _stop_tree(process)
        _close_sandbox_streams(process, [])
        raise
    stdout, stderr = _BoundedCapture(), _BoundedCapture()
    assert process.stdout is not None and process.stderr is not None
    readers = [
        threading.Thread(target=_drain, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=_drain, args=(process.stderr, stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _stop_tree(process)
        if job is not None:
            job.close()
        _close_sandbox_streams(process, readers)
    return int(process.returncode if process.returncode is not None else -1), stdout, stderr, timed_out


def run_sandboxed_command(
    command: str,
    workspace: Path,
    *,
    requested_mode: str,
    timeout: int,
    docker_image: str | None = None,
) -> SandboxedCommandResult:
    """Execute one bounded command inside the resolved sandbox backend."""
    mode = resolve_sandbox_mode(requested_mode, docker_image=docker_image)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="deepseek-sbx-") as tmp:
        tmp_dir = Path(tmp).resolve()
        argv = build_sandbox_argv(mode, command, workspace, tmp_dir, docker_image=docker_image)
        returncode, stdout, stderr, timed_out = _run_process_bounded(
            argv, workspace, _sandbox_env(workspace, tmp_dir), timeout,
        )
    duration_ms = int((time.monotonic() - started) * 1000)
    return SandboxedCommandResult(
        returncode=returncode,
        stdout=bytes(stdout.data),
        stderr=bytes(stderr.data),
        stdout_total=stdout.total,
        stderr_total=stderr.total,
        timed_out=timed_out,
        sandbox=mode,
        duration_ms=duration_ms,
    )
