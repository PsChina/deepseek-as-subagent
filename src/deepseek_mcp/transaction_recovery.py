"""Workspace-leased recovery access for durable mutation intents."""
from __future__ import annotations

import json
import logging
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from . import session_io, transaction_journal as journal, windows_file_io
from .config import Config, _load_data, _load_workspace
from .execution_lock import (
    WorkspaceExecutionLease,
    WorkspaceLockBusy,
    WorkspaceLockError,
    acquire_workspace_lease,
)
from .private_logging import PrivateBoundedLogStream
from .transaction_lineage import ACKNOWLEDGEABLE
from .transaction_journal import (
    JournalAcknowledgementOutcomeUncertain,
    TransactionJournalError,
    acknowledge,
    pending_records,
)

logger = logging.getLogger(__name__)
MAX_DISCARDED_ARCHIVE_BYTES = 2 * 1024 * 1024


class TransactionRecoveryError(RuntimeError):
    """Recovery state is unavailable or has not been acknowledged."""


def load_recovery_config() -> Config:
    """Load only the workspace boundary; provider credentials are unnecessary."""
    data = _load_data()
    return Config(api_key="", workspace=_load_workspace(data), allowed_tools=[])


def _clear_records(config: Config, ids: list[str], *, force: bool) -> None:
    if not ids:
        return
    try:
        acknowledge(config, ids, force=force)
    except (TransactionJournalError, JournalAcknowledgementOutcomeUncertain) as error:
        logger.warning(
            "journal cleanup failed force=%s count=%d category=%s",
            force, len(ids), type(error).__name__,
        )
        raise TransactionRecoveryError(
            "transaction recovery cleanup failed safely; call get_deepseek_recovery before retrying"
        ) from None


def _protect_interrupted_session_evidence(config: Config, records: list[dict]) -> None:
    # Called while the workspace execution lease is held. Do not allow normal
    # delegation cleanup (including superseded-file cascades) to remove evidence
    # for a recoverable session before reconciliation.
    from . import session_store
    ids = {record.get("transaction_id") for record in records}
    for meta in session_store.list_meta(config.workspace, 0):
        pending = meta.get("pending_effect")
        if meta.get("contract_bound") or not isinstance(pending, dict):
            continue
        if pending.get("transaction_id") in ids:
            raise TransactionRecoveryError(
                "interrupted session has pending journal evidence; reconcile_deepseek_session before another delegation"
            )


def require_no_pending(config: Config, *, strict_resume: bool = False) -> None:
    """Clear prior mutation records unless a recoverable session still needs them.

    Consistent/superseded records are pruned; unexplained (`uncertain`) records
    are first durably archived to `discarded-mutations.jsonl` and only cleared
    once archival succeeds. Archival or journal failures remain fail-closed.
    """
    records = _pending(config)
    if not records:
        return
    _protect_interrupted_session_evidence(config, records)
    ack_ids = [str(r["transaction_id"]) for r in records if r["status"] in ACKNOWLEDGEABLE]
    unexplained = [r for r in records if r["status"] not in ACKNOWLEDGEABLE]
    if strict_resume and unexplained:
        raise TransactionRecoveryError("unexplained mutation journal entries block session resume; inspect get_deepseek_recovery")
    _clear_records(config, ack_ids, force=False)
    if not unexplained:
        return
    if not _archive_unexplained(unexplained):
        raise TransactionRecoveryError("failed to archive unexplained mutation records before clearing")
    _clear_records(config, [str(r["transaction_id"]) for r in unexplained], force=True)


def _archive_posix(archive: Path, records: list[dict[str, object]], stamp: str) -> bool:
    if session_io.ensure_private_dir(archive.parent, create=True) is None:
        return False
    stream = PrivateBoundedLogStream(archive, rotate_on_full=True, max_bytes=MAX_DISCARDED_ARCHIVE_BYTES)
    try:
        for record in records:
            line = json.dumps({"discarded_at": stamp, **record}) + "\n"
            if stream.write(line) != len(line):
                return False
        return True
    finally:
        stream.close()


def _archive_windows(archive: Path, lines: str) -> bool:
    archive.parent.mkdir(parents=True, exist_ok=True)
    windows_file_io.validate_private_path(archive.parent, directory=True)
    try:
        info = os.lstat(archive)
        if not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode) and info.st_size >= MAX_DISCARDED_ARCHIVE_BYTES:
            os.replace(archive, archive.with_name(f"{archive.name}.1"))
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    descriptor = os.open(archive, flags, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(lines)
    return True


def _archive_unexplained(records: list[dict[str, object]]) -> bool:
    if not records:
        return True
    archive = Path(journal.JOURNAL_DIRECTORY).parent / "discarded-mutations.jsonl"
    stamp = datetime.now(timezone.utc).isoformat()
    try:
        if os.name == "nt":
            lines = "".join(json.dumps({"discarded_at": stamp, **record}) + "\n" for record in records)
            return _archive_windows(archive, lines)
        return _archive_posix(archive, records, stamp)
    except (OSError, ValueError, windows_file_io.WindowsPathError) as error:
        logger.warning("discarded mutation archive failed category=%s", type(error).__name__)
        return False


def query_with_lease(
    config: Config, lock_directory: Path | None = None,
) -> list[dict[str, object]]:
    lease = _acquire(config, lock_directory)
    try:
        return _pending(config)
    finally:
        _release(lease)


def acknowledge_with_lease(
    config: Config, transaction_ids: list[str], lock_directory: Path | None = None,
) -> tuple[list[str], list[dict[str, object]]]:
    lease = _acquire(config, lock_directory)
    try:
        try:
            removed = acknowledge(config, transaction_ids)
        except JournalAcknowledgementOutcomeUncertain:
            raise TransactionRecoveryError(
                "transaction acknowledgement outcome is uncertain; call get_deepseek_recovery before retrying"
            ) from None
        except TransactionJournalError:
            raise TransactionRecoveryError(
                "transaction acknowledgement failed safely"
            ) from None
        return removed, _pending(config)
    finally:
        _release(lease)


def _pending(config: Config) -> list[dict[str, object]]:
    try:
        return pending_records(config)
    except TransactionJournalError:
        raise TransactionRecoveryError(
            "transaction recovery journal is unavailable; DO NOT RETRY"
        ) from None


def _acquire(
    config: Config, lock_directory: Path | None,
) -> WorkspaceExecutionLease:
    try:
        assert config.expected_workspace_identity is not None
        return acquire_workspace_lease(
            config.workspace,
            lock_directory,
            expected_identity=bytes.fromhex(config.expected_workspace_identity),
        )
    except WorkspaceLockBusy:
        raise TransactionRecoveryError(
            "workspace recovery is busy while a DeepSeek delegation is active"
        ) from None
    except (ValueError, WorkspaceLockError):
        raise TransactionRecoveryError(
            "workspace recovery lease is unavailable"
        ) from None


def _release(lease: WorkspaceExecutionLease) -> None:
    try:
        lease.release()
    except WorkspaceLockError:
        raise TransactionRecoveryError(
            "workspace recovery lease could not be released"
        ) from None
