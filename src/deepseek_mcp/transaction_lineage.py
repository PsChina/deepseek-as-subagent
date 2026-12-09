"""Edit-chain reasoning over journal records of the same workspace file."""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import Any

from .transaction_records import TransactionJournalError, _StoredRecord

# `superseded`: a later edit of the same file began from this record's result.
ACKNOWLEDGEABLE = frozenset({"committed", "not_committed", "superseded"})


def _baseline_index(records: list[_StoredRecord], path: str) -> dict[str, list[_StoredRecord]]:
    by_baseline: dict[str, list[_StoredRecord]] = {}
    for other in records:
        if other.path == path and other.baseline_state == "present" and other.baseline_sha256:
            by_baseline.setdefault(other.baseline_sha256, []).append(other)
    return by_baseline


def _outgoing(node: _StoredRecord, by_baseline: dict[str, list[_StoredRecord]]) -> list[_StoredRecord]:
    return [cand for cand in by_baseline.get(node.sha256, ()) if cand.transaction_id != node.transaction_id]


def is_superseded(record: _StoredRecord, records: list[_StoredRecord]) -> bool:
    """True when any edit chain from `record` reaches a non-cyclic terminal node."""
    by_baseline = _baseline_index(records, record.path)
    queue: deque[_StoredRecord] = deque(_outgoing(record, by_baseline))
    visited: set[str] = {record.transaction_id}
    while queue:
        current = queue.popleft()
        if current.transaction_id in visited:
            continue
        visited.add(current.transaction_id)
        nexts = _outgoing(current, by_baseline)
        if not nexts:
            return True
        queue.extend(nexts)
    return False


def mark_superseded(payloads: list[dict[str, object]], records: list[_StoredRecord]) -> None:
    for record, payload in zip(records, payloads):
        if payload["status"] == "uncertain" and is_superseded(record, records):
            payload["status"] = "superseded"


def acknowledgement_targets(
    records: list[_StoredRecord], statuses: dict[str, object], identifiers: Iterable[str],
    force: bool = False,
) -> set[str]:
    """Requested records plus superseded edits of the same files, all verified."""
    chosen = {identifier for identifier in identifiers if identifier in statuses}
    if not force and any(statuses[identifier] not in ACKNOWLEDGEABLE for identifier in chosen):
        raise TransactionJournalError(
            "cannot acknowledge a mutation whose current file matches neither "
            "its committed nor original baseline state"
        )
    paths = {record.path for record in records if record.transaction_id in chosen}
    cascade = {
        record.transaction_id for record in records
        if record.path in paths and statuses[record.transaction_id] == "superseded"
    }
    return chosen | cascade


def select_ack_entries(
    loaded: list[tuple[_StoredRecord, Any]],
    payloads: list[dict[str, object]],
    identifiers: Iterable[str],
    force: bool = False,
) -> list[tuple[str, Any]]:
    """Return `(transaction_id, version)` pairs approved for acknowledgement deletion."""
    statuses = {payload["transaction_id"]: payload["status"] for payload in payloads}
    records = [record for record, _version in loaded]
    targets = acknowledgement_targets(records, statuses, identifiers, force)
    return [(record.transaction_id, version) for record, version in loaded if record.transaction_id in targets]
