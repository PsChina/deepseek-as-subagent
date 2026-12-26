"""Host-side execution of Task Contract success_checks with optional repair feedback."""
from __future__ import annotations

from dataclasses import dataclass

from .bash_sandbox import SandboxUnavailableError, run_sandboxed_command
from .safety import SandboxViolation, check_command

MAX_VERIFICATION_TIMEOUT = 300
MAX_REPAIR_ATTEMPTS = 3
_OUTPUT_TAIL_CHARS = 2_000


@dataclass(frozen=True)
class ContractVerificationConfig:
    run_success_checks: bool = False
    sandbox: str = "auto"
    timeout_seconds: int = 60
    max_repair_attempts: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "run_success_checks": self.run_success_checks,
            "sandbox": self.sandbox,
            "timeout_seconds": self.timeout_seconds,
            "max_repair_attempts": self.max_repair_attempts,
        }


def _tail_output(stdout: bytes, stderr: bytes) -> str:
    out = stdout.decode("utf-8", errors="replace").strip()
    err = stderr.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (out, err) if part)
    if len(combined) > _OUTPUT_TAIL_CHARS:
        return "... [truncated]\n" + combined[-_OUTPUT_TAIL_CHARS:]
    return combined


def _run_one_check(
    command: str,
    workspace,
    *,
    sandbox_mode: str,
    timeout_seconds: int,
    docker_image: str | None,
) -> dict[str, object]:
    try:
        check_command(command)
    except SandboxViolation as exc:
        return {
            "name": command,
            "status": "failed",
            "exit_code": None,
            "duration_ms": 0,
            "sandbox": sandbox_mode,
            "output_tail": f"command rejected by safety policy: {exc}",
        }
    try:
        res = run_sandboxed_command(
            command,
            workspace,
            requested_mode=sandbox_mode,
            timeout=timeout_seconds,
            docker_image=docker_image,
        )
    except SandboxUnavailableError as exc:
        return {
            "name": command,
            "status": "sandbox_unavailable",
            "exit_code": None,
            "duration_ms": 0,
            "sandbox": sandbox_mode,
            "output_tail": str(exc),
        }
    if res.timed_out:
        status = "timed_out"
    elif res.returncode == 0:
        status = "passed"
    else:
        status = "failed"
    return {
        "name": command,
        "status": status,
        "exit_code": None if res.timed_out else res.returncode,
        "duration_ms": res.duration_ms,
        "sandbox": res.sandbox,
        "output_tail": _tail_output(res.stdout, res.stderr),
    }


def run_contract_success_checks(
    config,
    policy,
    *,
    remaining_seconds: float | None = None,
) -> list[dict[str, object]]:
    """Run declared contract success_checks on the host inside the selected sandbox."""
    ver = getattr(policy, "verification", None)
    if ver is None or not ver.run_success_checks or not policy.success_checks:
        return []
    docker_image = getattr(config, "sandbox_docker_image", None)
    results: list[dict[str, object]] = []
    for command in policy.success_checks:
        timeout = ver.timeout_seconds
        if remaining_seconds is not None:
            timeout = max(1, min(timeout, int(remaining_seconds)))
        results.append(
            _run_one_check(
                command,
                config.workspace,
                sandbox_mode=ver.sandbox,
                timeout_seconds=timeout,
                docker_image=docker_image,
            )
        )
    return results


def all_checks_passed(results: list[dict[str, object]]) -> bool:
    return bool(results) and all(item.get("status") == "passed" for item in results)


def build_repair_prompt(results: list[dict[str, object]], attempt: int, max_attempts: int) -> str:
    """Build a bounded diagnostic prompt for an automatic contract self-heal round."""
    lines = [
        f"# Host verification failure (repair attempt {attempt}/{max_attempts})",
        "The host executed the declared task contract success_checks and observed failures.",
        "Fix the root cause strictly within your immutable task contract and summarize the fix:",
    ]
    for item in results:
        if item.get("status") == "passed":
            continue
        lines.append(
            f"- Check `{item['name']}` -> status={item['status']} exit_code={item['exit_code']}"
        )
        tail = item.get("output_tail")
        if isinstance(tail, str) and tail:
            lines.append(f"  Output tail:\n{tail}")
    return "\n".join(lines)
