"""Crash/restart acceptance with the real tool child, journal and recorder.

Only provider responses and the precise kill boundary are injected. No network
or API credentials are needed, and all runtime storage is under a temp HOME.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deepseek_mcp import (agent_loop, execution_lock, session_recovery,
                          session_runner, session_store, transaction_journal)
from deepseek_mcp.config import Config
from deepseek_mcp.provider_response import ProviderResponse

SID = "abc123def456"
CRASH_CODE = 79
CHILD = r"""
import os, sys
from pathlib import Path
from unittest.mock import patch
from deepseek_mcp import agent_loop, execution_lock, session_runner, session_store
from deepseek_mcp.config import Config
from deepseek_mcp.provider_response import ProviderResponse

workspace, phase = Path(sys.argv[1]), sys.argv[2]
config = Config("test-only", workspace, allowed_tools=["Edit"], max_turns=2)
session_store.enable()
payload = ProviderResponse.from_payload({"choices": [{
    "finish_reason": "tool_calls",
    "message": {"role": "assistant", "content": "", "tool_calls": [{
        "id": "edit-once", "type": "function", "function": {
            "name": "Edit",
            "arguments": '{"path":"target.txt","old_string":"START","new_string":"START!"}'
        }
    }]}
}]})
real_tool = agent_loop._execute_one_tool
real_checkpoint = session_runner.SessionRecorder.checkpoint

def kill_at_tool(*args, **kwargs):
    if phase == "before":
        os._exit(79)
    result = real_tool(*args, **kwargs)
    if not result.startswith("OK:"):
        raise RuntimeError(result)
    if phase == "after_effect":
        os._exit(79)
    return result

def kill_after_checkpoint(self, *, pending_effect=None):
    real_checkpoint(self, pending_effect=pending_effect)
    if phase == "after_checkpoint" and pending_effect is None and any(
            m.get("tool_call_id") == "edit-once" for m in self.messages):
        os._exit(79)

with patch.object(agent_loop, "_call_with_retry", return_value=payload), \
     patch.object(agent_loop, "_execute_one_tool", side_effect=kill_at_tool), \
     patch.object(session_runner.SessionRecorder, "checkpoint", kill_after_checkpoint):
    lease = execution_lock.acquire_workspace_lease(workspace)
    try:
        session_runner.run_agent("edit the file", config, session_id="abc123def456",
                                 execution_lease_fd=lease.fileno())
    finally:
        lease.release()
"""


class CrashRestartAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "home"
        self.home.mkdir(mode=0o700)
        self.workspace = root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.target = self.workspace / "target.txt"
        self.target.write_text("START", encoding="utf-8")
        self.runtime = self.home / ".deepseek-mcp"
        self.config = Config("test-only", self.workspace, allowed_tools=["Edit"], max_turns=2)
        for module, name, value in (
            (session_store, "SESSIONS_DIRECTORY", self.runtime / "sessions"),
            (transaction_journal, "JOURNAL_DIRECTORY", self.runtime / "transactions"),
            (execution_lock, "DEFAULT_LOCK_DIRECTORY", self.runtime / "locks"),
        ):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        was_enabled = session_store.enabled()
        self.addCleanup(session_store.enable if was_enabled else session_store.disable)
        patcher = patch.dict(os.environ, {"DEEPSEEK_SESSIONS": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        session_store.enable()

    def _crash(self, phase):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   DEEPSEEK_SESSIONS="on", DEEPSEEK_SESSION_AUTO_DELETE="off")
        proc = subprocess.run([sys.executable, "-c", CHILD, str(self.workspace), phase],
                              env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, CRASH_CODE, proc.stderr.decode(errors="replace"))
        meta, history, live = session_store.load_snapshot(self.workspace, SID)
        self.assertFalse(live)
        self.assertIsNotNone(meta)
        self.assertIsNotNone(history)
        return meta, history

    def _resume_without_tools(self, meta, history):
        request = session_runner.ResumeRequest(
            meta, tuple(session_store.sanitize_history_for_resume(history)))
        final = ProviderResponse.from_payload({"choices": [{
            "finish_reason": "stop", "message": {"role": "assistant", "content": "done"}
        }]})
        token = session_runner.RESUME.set(request)
        try:
            with patch.object(agent_loop, "_call_with_retry", return_value=final), \
                 patch.object(agent_loop, "_execute_one_tool") as tool:
                result = session_runner.run_agent("inspect previous result", self.config)
                tool.assert_not_called()
            self.assertEqual(result["session_id"], SID)
        finally:
            session_runner.RESUME.reset(token)

    def test_kill_before_tool_dispatch_requires_review(self):
        meta, _ = self._crash("before")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "START")
        self.assertEqual(meta["pending_effect"]["tool"], "Edit")
        self.assertEqual(transaction_journal.pending_records(self.config), [])
        with self.assertRaises(session_recovery.RecoveryBlocked):
            session_recovery.recover(self.config, SID, meta["revision"], "", True, "test")
        result = session_recovery.recover(self.config, SID, meta["revision"], "", True,
                                          "test", external_review=True)
        self.assertFalse(result["replayed"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "START")

    def test_kill_after_real_commit_reconciles_exact_transaction(self):
        meta, _ = self._crash("after_effect")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "START!")
        records = transaction_journal.pending_records(self.config)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["transaction_id"], meta["pending_effect"]["transaction_id"])
        self.assertEqual(records[0]["status"], "committed")
        result = session_recovery.recover(self.config, SID, meta["revision"], "", True, "test")
        self.assertFalse(result["replayed"])
        self.assertIn("journal-verified committed", result["evidence"])
        current, history, _ = session_store.load_snapshot(self.workspace, SID)
        self.assertIsNone(current["pending_effect"])
        self._resume_without_tools(current, history)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "START!")

    def test_kill_after_checkpoint_keeps_real_tool_response(self):
        meta, history = self._crash("after_checkpoint")
        self.assertIsNone(meta["pending_effect"])
        output = [m for m in history if m.get("tool_call_id") == "edit-once"]
        self.assertEqual(len(output), 1)
        self.assertTrue(output[0]["content"].startswith("OK:"))
        self._resume_without_tools(meta, history)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "START!")


if __name__ == "__main__":
    unittest.main()
