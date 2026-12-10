"""Experimental SQLite consistency model, NOT a live transcript backend.

Use only caller-owned disposable databases with synthetic data. The production
JSON store, MCP tools, and Windows persistence are deliberately unchanged.
The caller must own a separate OS-backed execution lease before it can
declare an interrupted owner dead. A clock or heartbeat alone is not proof.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path


class Conflict(RuntimeError):
    """A stale revision, active owner or unresolved operation blocks progress."""


@dataclass(frozen=True)
class Lease:
    scope: str
    session_id: str
    revision: int
    owner: str


class ExperimentalSessionIndex:
    """Transactional ownership, revision fencing and checkpoint metadata."""

    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        try:
            self.db.execute("PRAGMA journal_mode=DELETE")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    scope TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision >= 0),
                    owner TEXT,
                    checkpoint TEXT NOT NULL DEFAULT '{}',
                    pending TEXT,
                    deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)),
                    PRIMARY KEY(scope, sid)
                )
            """)
        except BaseException:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def create(self, scope: str, sid: str) -> None:
        self.db.execute(
            "INSERT INTO sessions(scope,sid,revision) VALUES(?,?,0)",
            (scope, sid),
        )

    def snapshot(self, scope: str, sid: str) -> dict | None:
        row = self.db.execute(
            "SELECT revision,owner,checkpoint,pending FROM sessions "
            "WHERE scope=? AND sid=? AND deleted=0", (scope, sid)
        ).fetchone()
        if row is None:
            return None
        return dict(revision=row[0], owner=row[1],
                    checkpoint=json.loads(row[2]), pending=row[3])

    def _change(self, sql: str, params: tuple) -> None:
        if self.db.execute(sql, params).rowcount != 1:
            raise Conflict("session state changed or operation is unsafe")

    def claim(self, scope: str, sid: str, expected_revision: int) -> Lease:
        owner = uuid.uuid4().hex
        self._change(
            "UPDATE sessions SET owner=?,revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? "
            "AND owner IS NULL AND pending IS NULL AND deleted=0",
            (owner, scope, sid, expected_revision),
        )
        return Lease(scope, sid, expected_revision + 1, owner)

    @staticmethod
    def _fence(lease: Lease) -> tuple:
        return lease.scope, lease.session_id, lease.revision, lease.owner

    @staticmethod
    def _encode(checkpoint: dict) -> str:
        data = json.dumps(checkpoint, allow_nan=False, separators=(",", ":"))
        if len(data.encode("utf-8")) > 1024 * 1024:
            raise ValueError("checkpoint exceeds the experimental size limit")
        return data

    def checkpoint(self, lease: Lease, checkpoint: dict) -> Lease:
        self._change(
            "UPDATE sessions SET checkpoint=?,revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? AND owner=? "
            "AND pending IS NULL",
            (self._encode(checkpoint), *self._fence(lease)),
        )
        return Lease(lease.scope, lease.session_id, lease.revision + 1, lease.owner)

    def begin_effect(self, lease: Lease, operation_id: str) -> Lease:
        if not operation_id or len(operation_id) > 128:
            raise ValueError("invalid operation id")
        self._change(
            "UPDATE sessions SET pending=?,revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? AND owner=? "
            "AND pending IS NULL",
            (operation_id, *self._fence(lease)),
        )
        return Lease(lease.scope, lease.session_id, lease.revision + 1, lease.owner)

    def complete_effect(self, lease: Lease, operation_id: str,
                        verified_checkpoint: dict) -> Lease:
        """Publish a host-verified result; this method does not verify side effects."""
        self._change(
            "UPDATE sessions SET checkpoint=?,pending=NULL,revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? AND owner=? AND pending=?",
            (self._encode(verified_checkpoint), *self._fence(lease), operation_id),
        )
        return Lease(lease.scope, lease.session_id, lease.revision + 1, lease.owner)

    def release(self, lease: Lease) -> None:
        self._change(
            "UPDATE sessions SET owner=NULL,revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? AND owner=? "
            "AND pending IS NULL", self._fence(lease),
        )

    def delete(self, scope: str, sid: str, expected_revision: int) -> None:
        self._change(
            "UPDATE sessions SET deleted=1,checkpoint='{}',revision=revision+1 "
            "WHERE scope=? AND sid=? AND revision=? "
            "AND owner IS NULL AND pending IS NULL AND deleted=0",
            (scope, sid, expected_revision),
        )

    def recover_owner(self, abandoned: Lease, *,
                      verified_checkpoint: dict | None = None,
                      resolved_operation_id: str | None = None) -> None:
        """Caller must prove owner death and independently reconcile pending work.

        A pending effect is never automatically replayed or discarded. Recovery
        without such an effect preserves the previous committed checkpoint.
        """
        if resolved_operation_id is None:
            if verified_checkpoint is not None:
                raise ValueError("unexpected recovery checkpoint")
            self.release(abandoned)
            return
        if verified_checkpoint is None:
            raise ValueError("pending operation requires reconciled evidence")
        self._change(
            "UPDATE sessions SET checkpoint=?,pending=NULL,owner=NULL,"
            "revision=revision+1 WHERE scope=? AND sid=? AND revision=? "
            "AND owner=? AND pending=?",
            (self._encode(verified_checkpoint), *self._fence(abandoned),
             resolved_operation_id),
        )
