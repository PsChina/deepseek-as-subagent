"""Synthetic-data evaluation of SQLite session consistency (not production I/O)."""
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deepseek_mcp.experimental_session_index import Conflict, ExperimentalSessionIndex


class SessionIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "index.sqlite"
        self.a = ExperimentalSessionIndex(self.path)
        self.addCleanup(self.a.close)
        self.b = ExperimentalSessionIndex(self.path)
        self.addCleanup(self.b.close)
        self.a.create("workspace", "session")

    def test_stale_resume_and_live_delete_are_rejected(self):
        lease = self.a.claim("workspace", "session", 0)
        with self.assertRaises(Conflict):
            self.b.claim("workspace", "session", 0)
        with self.assertRaises(Conflict):
            self.b.delete("workspace", "session", lease.revision)
        self.a.release(lease)
        with self.assertRaises(Conflict):
            self.b.claim("workspace", "session", 0)
        current = self.b.snapshot("workspace", "session")
        next_lease = self.b.claim("workspace", "session", current["revision"])
        with self.assertRaises(Conflict):
            self.a.release(lease)
        self.b.release(next_lease)

    def test_checkpoint_fences_older_writer(self):
        lease = self.a.claim("workspace", "session", 0)
        newer = self.a.checkpoint(lease, {"turn": 1})
        with self.assertRaises(Conflict):
            self.b.checkpoint(lease, {"turn": 0})
        self.assertEqual(self.b.snapshot("workspace", "session")["checkpoint"],
                         {"turn": 1})
        self.a.release(newer)

    def test_pending_effect_requires_explicit_reconciliation(self):
        lease = self.a.claim("workspace", "session", 0)
        lease = self.a.begin_effect(lease, "write-1")
        with self.assertRaises(Conflict):
            self.a.release(lease)
        with self.assertRaises(Conflict):
            self.b.recover_owner(lease)
        with self.assertRaises(Conflict):
            self.b.complete_effect(lease, "wrong-id", {"turn": 1})
        with self.assertRaises(ValueError):
            self.b.recover_owner(lease, resolved_operation_id="write-1")
        self.b.recover_owner(lease, resolved_operation_id="write-1",
                             verified_checkpoint={"turn": 1})
        snapshot = self.a.snapshot("workspace", "session")
        self.assertIsNone(snapshot["pending"])
        self.assertIsNone(snapshot["owner"])
        self.assertEqual(snapshot["checkpoint"], {"turn": 1})
        with self.assertRaises(Conflict):
            self.a.complete_effect(lease, "write-1", {"turn": 2})

    def test_completed_effect_is_atomic(self):
        lease = self.a.claim("workspace", "session", 0)
        lease = self.a.begin_effect(lease, "write-1")
        lease = self.a.complete_effect(lease, "write-1", {"turn": 1})
        snapshot = self.b.snapshot("workspace", "session")
        self.assertIsNone(snapshot["pending"])
        self.assertEqual(snapshot["checkpoint"], {"turn": 1})
        self.a.release(lease)

    def test_scope_and_tombstone(self):
        self.b.create("other", "session")
        self.a.delete("workspace", "session", 0)
        self.assertIsNone(self.a.snapshot("workspace", "session"))
        self.assertEqual(self.b.snapshot("other", "session")["revision"], 0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.create("workspace", "session")
        with self.assertRaises(Conflict):
            self.a.claim("workspace", "session", 1)

    def test_process_exit_preserves_committed_pending_effect(self):
        code = """
import os
import sys
from pathlib import Path
from deepseek_mcp.experimental_session_index import ExperimentalSessionIndex
index = ExperimentalSessionIndex(Path(sys.argv[1]))
lease = index.claim("workspace", "session", 0)
index.begin_effect(lease, "write-1")
os._exit(17)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.path)],
                                timeout=30, check=False)
        self.assertEqual(result.returncode, 17)
        snapshot = self.b.snapshot("workspace", "session")
        self.assertEqual(snapshot["pending"], "write-1")
        with self.assertRaises(Conflict):
            self.b.delete("workspace", "session", snapshot["revision"])
        with self.assertRaises(Conflict):
            self.b.claim("workspace", "session", snapshot["revision"])

    def test_abrupt_exit_rolls_back_uncommitted_transaction(self):
        code = """
import os
import sqlite3
import sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE sessions SET revision=99")
os._exit(18)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.path)],
                                timeout=30, check=False)
        self.assertEqual(result.returncode, 18)
        self.assertEqual(self.b.snapshot("workspace", "session")["revision"], 0)

    def test_invalid_checkpoint_does_not_advance_revision(self):
        lease = self.a.claim("workspace", "session", 0)
        with self.assertRaises(ValueError):
            self.a.checkpoint(lease, {"value": "x" * (1024 * 1024)})
        self.assertEqual(self.b.snapshot("workspace", "session")["revision"],
                         lease.revision)
        self.a.release(lease)


if __name__ == "__main__":
    unittest.main()
