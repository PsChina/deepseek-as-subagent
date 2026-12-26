"""Job records, validation, and cancellation helpers for DeepSeekJobManager."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .mcp_progress import ProgressReporter
from .mutation_outcome import mutation_failure_message, records_from_result
from .worktree_manager import WorktreeError, inspect_worktree

TERMINAL_STATES = {"completed", "failed", "cancelled"}
MAX_RETAINED_JOBS = 20
MAX_TASK_BYTES = 256 * 1024
MAX_CONTEXT_BYTES = 256 * 1024
MAX_COMBINED_TASK_BYTES = MAX_TASK_BYTES + MAX_CONTEXT_BYTES + 64
MAX_STEERING_MESSAGE_BYTES = 64 * 1024
MAX_QUEUED_MESSAGES = 32
MAX_QUEUED_MESSAGE_BYTES = 256 * 1024
CANCELLED_ERROR = "DeepSeek job cancelled by parent agent"


class JobError(RuntimeError):
    """Base job-manager error."""


class JobNotFound(JobError):
    """Requested job id does not exist."""


class JobBusy(JobError):
    """Another DeepSeek execution owns the local slot or workspace lease."""


def bounded_text_bytes(
    label: str, value: str, limit: int, *, allow_empty: bool = True,
) -> int:
    if not isinstance(value, str):
        raise JobError(f"{label} must be a string")
    if not allow_empty and (not value or value.isspace()):
        raise JobError(f"{label} must not be empty")
    if len(value) > limit:
        raise JobError(f"{label} exceeds the {limit}-byte limit")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise JobError(f"{label} is not valid Unicode text") from None
    if size > limit:
        raise JobError(f"{label} exceeds the {limit}-byte limit")
    return size


def validate_delegation_input(task: str, context: str = "") -> None:
    bounded_text_bytes("task", task, MAX_TASK_BYTES, allow_empty=False)
    bounded_text_bytes("context", context, MAX_CONTEXT_BYTES)


@dataclass
class JobRecord:
    job_id: str
    task: str
    context: str
    task_length: int
    capability: str = "coding"
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    progress: dict[str, Any] | None = None
    usage_recorded: bool = False
    usage_recording: bool = False
    live_reporter: ProgressReporter | None = field(default=None, repr=False)
    worktree_info: Any = field(default=None, repr=False)
    images: list[str] | None = field(default=None, repr=False)
    workspace_key: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    finished_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _control_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _control_messages: deque[str] = field(default_factory=deque, repr=False)
    _queued_message_bytes: int = field(default=0, repr=False)
    _accepting_messages: bool = field(default=True, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self._control_lock:
            accepting_messages = self._accepting_messages
            queued_messages = len(self._control_messages)
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "capability": self.capability,
            "status": self.status,
            "cancel_requested": self.cancel_event.is_set(),
            "accepting_messages": accepting_messages,
            "queued_messages": queued_messages,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }
        if self.status == "running" and self.live_reporter is not None:
            payload["live_progress"] = self.live_reporter.public_dict()
        if self.worktree_info is not None:
            payload["worktree_id"] = self.worktree_info.worktree_id
            payload["worktree_branch"] = self.worktree_info.branch
        return payload

    def queue_message(self, message: str) -> None:
        """Atomically enqueue steering unless the agent has begun finalizing."""
        size = bounded_text_bytes("message", message, MAX_STEERING_MESSAGE_BYTES, allow_empty=False)
        with self._control_lock:
            if not self._accepting_messages:
                raise JobError(f"job {self.job_id} is no longer accepting steering messages")
            if len(self._control_messages) >= MAX_QUEUED_MESSAGES:
                raise JobError("job steering queue has too many messages")
            if self._queued_message_bytes + size > MAX_QUEUED_MESSAGE_BYTES:
                raise JobError("job steering queue exceeds its byte limit")
            self._control_messages.append(message)
            self._queued_message_bytes += size

    def drain_messages(self, *, finalize_if_empty: bool = False) -> list[str]:
        with self._control_lock:
            if self._control_messages:
                messages = list(self._control_messages)
                self._control_messages.clear()
                self._queued_message_bytes = 0
                return messages
            if finalize_if_empty:
                self._accepting_messages = False
            return []

    def close_messages(self) -> None:
        with self._control_lock:
            self._accepting_messages = False
            self._control_messages.clear()
            self._queued_message_bytes = 0


@dataclass(frozen=True)
class JobOutcome:
    status: str
    result: dict[str, Any] | None
    error: str | None
    preserve_mutation_error: bool = False
    progress: dict[str, Any] | None = None


def attach_worktree_summary(result: dict[str, Any], worktree_info: Any) -> None:
    if worktree_info is None:
        return
    try:
        result["worktree"] = inspect_worktree(worktree_info.repo_root, worktree_info.worktree_id)
    except WorktreeError:
        result["worktree"] = worktree_info.to_dict()


def apply_cancelled_outcome(job: JobRecord, outcome: JobOutcome) -> None:
    records = records_from_result(outcome.result)
    job.cancel_event.set()
    job.status = "cancelled"
    job.result = None
    if records:
        job.error = mutation_failure_message(records, CANCELLED_ERROR)
    elif outcome.preserve_mutation_error:
        job.error = outcome.error
    else:
        job.error = outcome.error if outcome.status == "cancelled" else CANCELLED_ERROR
