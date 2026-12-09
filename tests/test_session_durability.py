"""Cross-platform session I/O, process exclusion, and crash-recovery regression tests."""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deepseek_mcp import session_gc, session_io, session_lease, session_recovery, session_store, transaction_recovery
from deepseek_mcp.session_runner import ResumeRequest, SessionRecorder, _validate_current_resume, _finish_success
from deepseek_mcp.config import Config
from deepseek_mcp.provider_retry import MutationOutcomeError
from deepseek_mcp.agent_loop import AgentLoopError

SID = "abcdef123456"
TX = "a" * 32
MESSAGES = [{"role": "system", "content": "system"},
            {"role": "user", "content": "task"}]
PENDING = {"id": "call-1", "tool": "Edit", "transaction_id": TX}
BATCH = {"role": "assistant", "content": "", "tool_calls": [
    {"id": "call-1", "type": "function",
     "function": {"name": "Edit", "arguments": "{}"}},
    {"id": "call-2", "type": "function",
     "function": {"name": "Read", "arguments": "{}"}},
]}


class SessionDurabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.root = root / "sessions"
        patcher = patch.object(session_store, "SESSIONS_DIRECTORY", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.meta = {"session_id": SID, "updated_at": time.time(),
                     "status": "completed", "capability": "coding",
                     "conversation_id": "conversation"}
        session_store.save(self.workspace, self.meta, MESSAGES, maintenance=False)
        self.scope = session_store.scope_directory(self.workspace, create=False)
        self.assertIsNotNone(self.scope)

    def test_previous_committed_snapshot_survives_metadata_failure(self):
        newer = MESSAGES + [{"role": "assistant", "content": "next"}]
        actual = session_io.atomic_write_bytes

        def fail_meta(path, data):
            if path.name.endswith(".meta.json"):
                raise OSError("injected metadata publication failure")
            return actual(path, data)

        old_revision = self.meta["revision"]
        with patch.object(session_io, "atomic_write_bytes", side_effect=fail_meta):
            with self.assertRaises(OSError):
                session_store.save(self.workspace, dict(self.meta), newer, maintenance=False)
        self.assertEqual(session_store.load_messages(self.workspace, SID), MESSAGES)
        self.assertEqual(session_store.load_meta(self.workspace, SID)["revision"], old_revision)
        session_store.save(self.workspace, dict(self.meta), newer, maintenance=False)
        self.assertEqual(session_store.load_messages(self.workspace, SID), newer)
        self.assertFalse((self.scope / f"{SID}.messages.prev.json").exists())

    def test_native_lock_protects_other_process_and_gc(self):
        code = """
import sys
from pathlib import Path
from deepseek_mcp import session_lease
with session_lease.acquire(Path(sys.argv[1]), sys.argv[2]):
    pass
"""
        with session_lease.acquire(self.scope, SID):
            result = subprocess.run([sys.executable, "-c", code, str(self.scope), SID],
                                    capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(session_store.load_snapshot(self.workspace, SID)[2])
            result = session_gc.delete_sessions(self.scope, [SID], set())
            self.assertEqual(result["skipped_live"], [SID])
            self.assertIsNotNone(session_store.load_meta(self.workspace, SID))
        result = subprocess.run([sys.executable, "-c", code, str(self.scope), SID],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(session_store.load_snapshot(self.workspace, SID)[2])

    def test_four_processes_contend_without_lost_updates(self):
        code = r"""
import sys, time
from pathlib import Path
from deepseek_mcp import session_lease
scope, sid, counter = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
for _ in range(20):
    until = time.monotonic() + 20
    while True:
        try:
            with session_lease.acquire(scope, sid):
                n = int(counter.read_text(encoding="ascii"))
                time.sleep(0.002)
                counter.write_text(str(n + 1), encoding="ascii")
            break
        except BlockingIOError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.005)
"""
        counter = self.scope / "contention-counter"
        counter.write_text("0", encoding="ascii")
        workers = []
        try:
            for _ in range(4):
                workers.append(subprocess.Popen(
                    [sys.executable, "-c", code, str(self.scope), SID, str(counter)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            for worker in workers:
                _, stderr = worker.communicate(timeout=60)
                self.assertEqual(worker.returncode, 0, stderr.decode(errors="replace"))
            self.assertEqual(counter.read_text(encoding="ascii"), "80")
            self.assertFalse(session_store.load_snapshot(self.workspace, SID)[2])
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=10)

    def test_os_releases_lease_after_abrupt_process_exit(self):
        code = """
import os, sys
from pathlib import Path
from deepseek_mcp import session_lease
with session_lease.acquire(Path(sys.argv[1]), sys.argv[2]):
    os._exit(23)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.scope), SID],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 23, result.stderr)
        with session_lease.acquire(self.scope, SID):
            pass

    def test_resume_snapshot_revalidated_after_other_writer(self):
        request = ResumeRequest(session_store.load_meta(self.workspace, SID), tuple(MESSAGES))
        session_store.save(self.workspace, dict(self.meta),
                           MESSAGES + [{"role": "assistant", "content": "changed"}],
                           maintenance=False)
        with session_lease.acquire(self.scope, SID):
            with self.assertRaisesRegex(AgentLoopError, "changed since resume"):
                _validate_current_resume(self.workspace, request, self.scope)

    def test_recovery_uses_exact_journal_and_closes_unrun_siblings(self):
        record = {"transaction_id": TX, "tool": "Edit", "status": "committed"}
        with patch.object(session_recovery.transaction_journal, "pending_records", return_value=[record]):
            evidence = session_recovery._evidence(object(), PENDING, False)
        recovered = session_recovery._recovery_history(MESSAGES + [BATCH], PENDING, evidence)
        self.assertEqual(recovered[-2]["tool_call_id"], "call-1")
        self.assertIn("journal-verified committed", recovered[-2]["content"])
        self.assertEqual(recovered[-1]["tool_call_id"], "call-2")
        self.assertIn("stopped", recovered[-1]["content"])

    def test_uncertain_or_unrelated_journal_cannot_be_replayed(self):
        record = {"transaction_id": TX, "tool": "Edit", "status": "uncertain"}
        with patch.object(session_recovery.transaction_journal, "pending_records", return_value=[record]):
            with self.assertRaises(session_recovery.RecoveryBlocked):
                session_recovery._evidence(object(), PENDING, True)
        with patch.object(session_recovery.transaction_journal, "pending_records", return_value=[]):
            with self.assertRaises(session_recovery.RecoveryBlocked):
                session_recovery._evidence(object(), PENDING, False)
            self.assertIn("not machine-verified", session_recovery._evidence(object(), PENDING, True))

    def test_legacy_hot_and_gzip_snapshots_upgrade_without_losing_history(self):
        for sid, compressed in (("111111111111", False), ("222222222222", True)):
            with self.subTest(compressed=compressed):
                meta = {"session_id": sid, "status": "completed", "capability": "coding",
                        "updated_at": time.time(), "version": 1, "archived": compressed}
                session_io.atomic_write_bytes(self.scope / f"{sid}.meta.json",
                                              json.dumps(meta).encode("utf-8"))
                old = json.dumps(MESSAGES, indent=2).encode("utf-8")
                suffix = ".messages.json.gz" if compressed else ".messages.json"
                session_io.atomic_write_bytes(self.scope / f"{sid}{suffix}",
                                              gzip.compress(old) if compressed else old)
                self.assertEqual(session_store.load_messages(self.workspace, sid), MESSAGES)
                newer = MESSAGES + [{"role": "assistant", "content": "updated"}]
                session_store.save(self.workspace, meta, newer, maintenance=False)
                self.assertEqual(meta["revision"], 1)
                self.assertEqual(meta["messages_sha256"], session_store.messages_digest(newer))
                self.assertEqual(session_store.load_messages(self.workspace, sid), newer)

    def test_duplicate_checkpoint_avoids_disk_writes_but_intent_does_not(self):
        config = Config("test-only", self.workspace, allowed_tools=[])
        recorder = SessionRecorder(config, "task", "333333333333", None)
        recorder.bind(list(MESSAGES))
        with patch.object(session_store, "save", wraps=session_store.save) as save:
            recorder.checkpoint()
            recorder.checkpoint()
            self.assertEqual(save.call_count, 1)
            recorder.checkpoint(pending_effect=PENDING)
            recorder.checkpoint(pending_effect=PENDING)
            self.assertEqual(save.call_count, 2)
            recorder.checkpoint()
            self.assertEqual(save.call_count, 3)
        self.assertIsNone(recorder.meta_snapshot()["pending_effect"])

    def test_terminal_persistence_failure_preserves_mutation_warning(self):
        config = Config("test-only", self.workspace, allowed_tools=[])
        recorder = SessionRecorder(config, "task", "444444444444", None)
        recorder.bind(list(MESSAGES))
        result = {"final_message": "done", "mutations": [
            {"transaction_id": TX, "tool": "Edit", "status": "committed"}]}
        with patch.object(session_store, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(MutationOutcomeError, "DO NOT RETRY") as cm:
                _finish_success(recorder, result)
        self.assertEqual(cm.exception.session_id, recorder.session_id)
        self.assertEqual(cm.exception.records[0].transaction_id, TX)

    def test_same_timestamp_changed_revision_cannot_be_deleted(self):
        old = dict(self.meta)
        session_store.save(self.workspace, dict(old), MESSAGES + [
            {"role": "assistant", "content": "changed"}], maintenance=False)
        result = session_gc.delete_sessions(
            self.scope, [SID], set(), expected_ages={SID: old["updated_at"]},
            expected_revisions={SID: old["revision"]})
        self.assertEqual(result["skipped_live"], [SID])
        self.assertIsNotNone(session_store.load_meta(self.workspace, SID))

    def test_empty_scope_retained_during_new_session_preparation(self):
        with session_lease.acquire(self.scope, "abcdef654321"):
            session_gc.delete_sessions(self.scope, [SID], set())
            session_gc.run_global_gc(self.root, None, set(), force=True)
            self.assertTrue(self.scope.is_dir())

    def test_pending_session_evidence_survives_automatic_cleanup(self):
        meta = dict(self.meta, pending_effect=PENDING, status="interrupted",
                    updated_at=time.time() - 100000)
        session_store.save(self.workspace, meta, MESSAGES + [BATCH], maintenance=False)
        with patch.dict(os.environ, {"DEEPSEEK_SESSION_TTL_DAYS": "1"}):
            session_gc.enforce_workspace_limits(self.scope, set(), max_sessions=0,
                                                max_bytes=1, allow_delete=True)
        self.assertIsNotNone(session_store.load_meta(self.workspace, SID))
        self.assertEqual(session_gc.delete_sessions(self.scope, [SID], set(),
                         preserve_recovery=True)["skipped_live"], [SID])
        record = {"transaction_id": TX, "status": "committed"}
        config = SimpleNamespace(workspace=self.workspace)
        with patch.object(transaction_recovery, "_pending", return_value=[record]), \
             patch.object(transaction_recovery, "_clear_records") as clear:
            with self.assertRaisesRegex(transaction_recovery.TransactionRecoveryError,
                                        "reconcile_deepseek_session"):
                transaction_recovery.require_no_pending(config)
            clear.assert_not_called()
        # An explicit, user-filtered deletion is still available.
        self.assertEqual(session_gc.delete_sessions(self.scope, [SID], set())["deleted_ids"], [SID])

    @unittest.skipUnless(os.name == "nt", "real Windows DACL validation")
    def test_windows_rejects_foreign_read_access(self):
        path = self.scope / "private.json"
        session_io.atomic_write_bytes(path, b"secret")
        self.assertEqual(session_io.read_private_bytes(path, 100), b"secret")
        result = subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(session_io.read_private_bytes(path, 100))
        with self.assertRaises(OSError):
            session_io.atomic_write_bytes(path, b"replacement")


if __name__ == "__main__":
    unittest.main()
