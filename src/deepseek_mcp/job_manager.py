"""In-memory background job manager supporting parallel isolated workspaces."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from contextvars import copy_context
from pathlib import Path
from typing import Any

from .agent_loop import AgentLoopCancelled, AgentLoopError, CancellationSignal
from .config import Config
from .execution_lock import (
    WorkspaceExecutionLease,
    WorkspaceLockBusy,
    WorkspaceLockError,
    acquire_workspace_lease,
)
from .handoff import build_handoff
from .job_records import (
    CANCELLED_ERROR,
    MAX_COMBINED_TASK_BYTES,
    MAX_CONTEXT_BYTES,
    MAX_QUEUED_MESSAGE_BYTES,
    MAX_QUEUED_MESSAGES,
    MAX_RETAINED_JOBS,
    MAX_STEERING_MESSAGE_BYTES,
    MAX_TASK_BYTES,
    TERMINAL_STATES,
    JobBusy,
    JobError,
    JobNotFound,
    JobOutcome,
    JobRecord,
    apply_cancelled_outcome,
    attach_worktree_summary,
    bounded_text_bytes as _bounded_text_bytes,
    validate_delegation_input,
)
from .mcp_progress import PROGRESS_REPORTER, ProgressReporter
from .provider_retry import MutationOutcomeError
from .session_runner import RESUME, mark_session_cancelled, run_agent
from .transaction_recovery import TransactionRecoveryError, require_no_pending

logger = logging.getLogger(__name__)


def _run_background_agent(
    task: str, config: Config, job: JobRecord, lease: WorkspaceExecutionLease,
) -> JobOutcome:
    reporter = job.live_reporter or ProgressReporter(config.max_turns)
    token = PROGRESS_REPORTER.set(reporter)
    extra = {"images": job.images} if job.images else {}
    try:
        result = run_agent(
            task, config,
            control_poll=lambda: job.drain_messages(),
            control_finalize=lambda: job.drain_messages(finalize_if_empty=True),
            cancel_signal=job.cancel_event, execution_lease_fd=lease.fileno(),
            session_id=job.job_id, **extra,
        )
    except MutationOutcomeError as error:
        status = "cancelled" if isinstance(error, AgentLoopCancelled) else "failed"
        return JobOutcome(status, None, str(error), True, getattr(error, "progress", None))
    except AgentLoopCancelled as error:
        return JobOutcome("cancelled", None, str(error), False, getattr(error, "progress", None))
    except AgentLoopError as error:
        return JobOutcome("failed", None, str(error), False, getattr(error, "progress", None))
    except Exception:
        logger.error("DeepSeek background job failed category=internal")
        return JobOutcome("failed", None, "unexpected internal failure")
    finally:
        PROGRESS_REPORTER.reset(token)
    attach_worktree_summary(result, job.worktree_info)
    return JobOutcome("completed", result, None)


class DeepSeekJobManager:
    """Thread-safe manager enforcing one active execution per canonical workspace."""

    def __init__(self, lock_directory: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._active_job_id: str | None = None
        self._sync_active = False
        self._active_by_workspace: dict[str, str] = {}
        self._lock_directory = lock_directory

    @staticmethod
    def _workspace_key(config: Config) -> str:
        return config.expected_workspace_identity or str(config.workspace.resolve())

    def run_sync(
        self, task: str, config: Config, cancel_signal: CancellationSignal | None = None,
        *, images: list[str] | None = None, worktree_info: Any = None,
    ) -> dict[str, Any]:
        """Run synchronous delegation while coordinating per-workspace exclusivity."""
        _bounded_text_bytes("task", task, MAX_COMBINED_TASK_BYTES, allow_empty=False)
        ws_key = self._workspace_key(config)
        with self._lock:
            self._ensure_slot_available_locked(ws_key)
            lease = self._acquire_ready_workspace_lease_locked(config)
            self._active_by_workspace[ws_key] = "sync"
            self._sync_active = True
        extra = {"images": images} if images else {}
        try:
            result = run_agent(
                task, config, cancel_signal=cancel_signal,
                execution_lease_fd=lease.fileno(), **extra,
            )
            attach_worktree_summary(result, worktree_info)
            return result
        finally:
            with self._lock:
                self._release_workspace_lease_locked(lease)
                if self._active_by_workspace.get(ws_key) == "sync":
                    self._active_by_workspace.pop(ws_key, None)
                self._sync_active = any(v == "sync" for v in self._active_by_workspace.values())

    def start(
        self, task: str, context: str, config: Config,
        *, images: list[str] | None = None, worktree_info: Any = None,
    ) -> dict[str, Any]:
        validate_delegation_input(task, context)
        ws_key = self._workspace_key(config)
        with self._lock:
            self._ensure_slot_available_locked(ws_key)
            lease = self._acquire_ready_workspace_lease_locked(config)
            job_id = uuid.uuid4().hex[:12]
            job = JobRecord(
                job_id=job_id, task=task, context=context, task_length=len(task),
                capability=config.delegation_capability,
                live_reporter=ProgressReporter(config.max_turns),
                worktree_info=worktree_info, images=images, workspace_key=ws_key,
            )
            self._jobs[job_id] = job
            self._active_by_workspace[ws_key] = job_id
            try:
                worker = threading.Thread(
                    target=copy_context().run, args=(self._run_job, job_id, config, lease),
                    name=f"deepseek-job-{job_id}", daemon=True,
                )
                worker.start()
            except Exception as error:
                self._jobs.pop(job_id, None)
                if self._active_by_workspace.get(ws_key) == job_id:
                    self._active_by_workspace.pop(ws_key, None)
                self._release_workspace_lease_locked(lease)
                raise JobError("failed to start DeepSeek worker thread") from error
            self._prune_locked()
            return job.snapshot()

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return self._get_locked(job_id).snapshot()

    def wait_for_terminal(self, job_id: str, timeout: float | None = None) -> bool:
        with self._lock:
            finished_event = self._get_locked(job_id).finished_event
        return finished_event.wait(timeout)

    def send_message(self, job_id: str, message: str) -> dict[str, Any]:
        with self._lock:
            job = self._get_locked(job_id)
            if job.status in TERMINAL_STATES:
                raise JobError(f"job {job_id} is already {job.status}")
            job.queue_message(message)
            snap = job.snapshot()
            snap["message_queued"] = True
            return snap

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._get_locked(job_id)
            if job.status in TERMINAL_STATES:
                payload = job.snapshot()
                payload["cancel_accepted"] = False
                return payload
            accepted = not job.cancel_event.is_set()
            if accepted:
                job.cancel_event.set()
                job.close_messages()
            payload = job.snapshot()
            payload["cancel_accepted"] = accepted
            return payload

    def result(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return self._result_payload_locked(self._get_locked(job_id))

    def result_with_usage_claim(
        self, job_id: str
    ) -> tuple[dict[str, Any], tuple[int, dict[str, Any]] | None]:
        with self._lock:
            job = self._get_locked(job_id)
            return self._result_payload_locked(job), self._claim_usage_locked(job)

    def claim_usage_record(self, job_id: str) -> tuple[int, dict[str, Any]] | None:
        with self._lock:
            return self._claim_usage_locked(self._get_locked(job_id))

    def finish_usage_record(self, job_id: str, persisted: bool) -> None:
        with self._lock:
            job = self._get_locked(job_id)
            if not job.usage_recording:
                return
            job.usage_recording = False
            if persisted:
                job.usage_recorded = True

    @staticmethod
    def _result_payload_locked(job: JobRecord) -> dict[str, Any]:
        payload = job.snapshot()
        payload["result"] = job.result if job.status == "completed" else None
        if job.progress and job.status != "completed":
            payload["partial_progress"] = job.progress
        payload["ready"] = job.status in TERMINAL_STATES
        if job.status == "completed" and job.result and (handoff := build_handoff(job.result)):
            payload["handoff"] = handoff
        return payload

    @staticmethod
    def _claim_usage_locked(job: JobRecord) -> tuple[int, dict[str, Any]] | None:
        if job.status != "completed" or not job.result or job.usage_recorded or job.usage_recording:
            return None
        job.usage_recording = True
        return job.task_length, job.result

    def _run_job(self, job_id: str, config: Config, lease: WorkspaceExecutionLease) -> None:
        with self._lock:
            job = self._get_locked(job_id)
            job.status = "running"
            job.started_at = time.time()
            full_task = f"{job.task}\n\n# Additional context\n{job.context}" if job.context else job.task
            job.task = ""
            job.context = ""
        outcome = _run_background_agent(full_task, config, job, lease)
        self._finish_job(
            job_id, desired_status=outcome.status, result=outcome.result, error=outcome.error,
            lease=lease, preserve_mutation_error=outcome.preserve_mutation_error,
            progress=outcome.progress, workspace=config.workspace,
        )

    def _finish_job(
        self, job_id: str, *, desired_status: str, result: dict[str, Any] | None,
        error: str | None, lease: WorkspaceExecutionLease, preserve_mutation_error: bool = False,
        progress: dict[str, Any] | None = None, workspace: Path | None = None,
    ) -> None:
        with self._lock:
            job = self._get_locked(job_id)
            cancellation_won = job.cancel_event.is_set() or desired_status == "cancelled"
            if cancellation_won:
                apply_cancelled_outcome(job, JobOutcome(desired_status, result, error, preserve_mutation_error))
            else:
                job.status = desired_status
                job.result = result if desired_status == "completed" else None
                job.error = error
            job.progress = None if desired_status == "completed" else progress
            job.finished_at = time.time()
            job.close_messages()
            if self._active_job_id == job_id:
                self._active_job_id = None
            if job.workspace_key and self._active_by_workspace.get(job.workspace_key) == job_id:
                self._active_by_workspace.pop(job.workspace_key, None)
            try:
                if cancellation_won and desired_status == "completed" and workspace is not None:
                    mark_session_cancelled(workspace, job_id)
            finally:
                self._release_workspace_lease_locked(lease)
                job.finished_event.set()

    def _acquire_workspace_lease_locked(self, config: Config) -> WorkspaceExecutionLease:
        try:
            assert config.expected_workspace_identity is not None
            return acquire_workspace_lease(
                config.workspace, self._lock_directory,
                expected_identity=bytes.fromhex(config.expected_workspace_identity),
            )
        except WorkspaceLockBusy as error:
            raise JobBusy(str(error)) from error
        except WorkspaceLockError as error:
            raise JobError(str(error)) from error

    def _acquire_ready_workspace_lease_locked(self, config: Config) -> WorkspaceExecutionLease:
        lease = self._acquire_workspace_lease_locked(config)
        try:
            require_no_pending(config, strict_resume=RESUME.get() is not None)
        except TransactionRecoveryError as error:
            self._release_workspace_lease_locked(lease)
            raise JobError(str(error)) from None
        return lease

    @staticmethod
    def _release_workspace_lease_locked(lease: WorkspaceExecutionLease) -> None:
        try:
            lease.release()
        except WorkspaceLockError:
            logger.exception("Failed to release workspace execution lease")

    def _ensure_slot_available_locked(self, workspace_key: str = "") -> None:
        if self._active_job_id is not None:
            active = self._jobs.get(self._active_job_id)
            if active and active.status not in TERMINAL_STATES:
                raise JobBusy(
                    f"DeepSeek job {active.job_id} is already {active.status}; "
                    "finish or cancel it before starting another DeepSeek execution"
                )
            self._active_job_id = None
        holder = self._active_by_workspace.get(workspace_key)
        if holder == "sync":
            raise JobBusy("a synchronous DeepSeek delegation is already running")
        if holder is None:
            return
        active = self._jobs.get(holder)
        if active and active.status not in TERMINAL_STATES:
            raise JobBusy(
                f"DeepSeek job {active.job_id} is already {active.status}; "
                "finish or cancel it before starting another DeepSeek execution"
            )
        self._active_by_workspace.pop(workspace_key, None)

    def _get_locked(self, job_id: str) -> JobRecord:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFound(f"unknown DeepSeek job: {job_id}")
        return job

    def _prune_locked(self) -> None:
        terminal = [
            job for job in self._jobs.values()
            if job.status in TERMINAL_STATES and not job.usage_recording
        ]
        if len(terminal) < MAX_RETAINED_JOBS:
            return
        terminal.sort(key=lambda j: j.finished_at or j.created_at)
        remove_count = len(terminal) - MAX_RETAINED_JOBS + 1
        for job in terminal[:remove_count]:
            self._jobs.pop(job.job_id, None)
