"""Tests for traceable, resumable, and lifecycle-managed DeepSeek sessions."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from deepseek_mcp import (
    agent_loop,
    server,
    session_api,
    session_gc,
    session_host_sync,
    session_runner,
    session_store,
    session_trace,
    transaction_journal,
    transaction_recovery,
)
from deepseek_mcp.config import Config
from deepseek_mcp.job_manager import DeepSeekJobManager
from deepseek_mcp.provider_response import ProviderResponse
from deepseek_mcp.provider_retry import AgentBudgetExceeded
from deepseek_mcp.result_format import format_sync_result


def _call_mcp(name: str, arguments: dict | None = None) -> str:
    content, _structured = asyncio.run(server.mcp.call_tool(name, arguments or {}))
    return content[0].text


def _fake_result(
    reply: str = "done", *, turns: int = 2, tool_calls: int = 1,
    tokens: int = 42, cache_hit: int = 0,
) -> dict:
    token_dict = {"prompt": tokens - 10, "completion": 10, "total": tokens}
    if cache_hit > 0:
        token_dict["cache_hit"] = cache_hit
    return {
        "final_message": reply,
        "turns_used": turns,
        "tokens": token_dict,
        "tool_calls": tool_calls,
        "mutation_bytes_reserved": 0,
        "bash": {},
        "duration_seconds": 0.25,
        "mutations": [],
    }


class SessionStoreAndGcTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        patch_dir = patch.object(session_store, "SESSIONS_DIRECTORY", self.sessions)
        patch_dir.start()
        self.addCleanup(patch_dir.stop)
        was_enabled = session_store.enabled()
        self.addCleanup(lambda: session_store.enable() if was_enabled else session_store.disable())
        session_gc._last_global_gc = 0.0

    def test_sanitize_history_closes_unanswered_trailing_tool_calls(self) -> None:
        history = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "check"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call-1", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
                    {"id": "call-2", "type": "function", "function": {"name": "Grep", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "ok"},
        ]

        cleaned = session_store.sanitize_history_for_resume(history)

        self.assertEqual(len(cleaned), 5)
        self.assertEqual(cleaned[-1]["role"], "tool")
        self.assertEqual(cleaned[-1]["tool_call_id"], "call-2")
        self.assertIn("stopped", cleaned[-1]["content"])

    def test_sanitize_history_rejects_missing_system_prompt(self) -> None:
        self.assertEqual(session_store.sanitize_history_for_resume([]), [])
        self.assertEqual(session_store.sanitize_history_for_resume([{"role": "user", "content": "hi"}]), [])
        self.assertEqual(session_store.sanitize_history_for_resume(["bad"]), [])  # type: ignore[list-item]

    @unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
    def test_read_queries_do_not_create_sessions_directory(self) -> None:
        session_store.enable()
        self.assertFalse(self.sessions.exists())

        self.assertEqual(session_store.list_meta(self.workspace, 20), [])
        self.assertIsNone(session_store.load_meta(self.workspace, "a" * 12))
        self.assertIsNone(session_store.load_messages(self.workspace, "a" * 12))
        stats = session_store.workspace_storage_stats(self.workspace)
        self.assertEqual(stats["bytes"], 0)
        self.assertEqual(stats["archived_count"], 0)
        self.assertFalse(stats["over_soft_limit"])
        self.assertFalse(self.sessions.exists())

    @unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
    def test_oversized_content_is_truncated_and_marked(self) -> None:
        session_store.enable()
        huge = "x" * (session_store.MAX_STORED_CONTENT_CHARS + 500)
        config = Config("sk-test", self.workspace, allowed_tools=["Read"])

        def fake_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": task},
                    {"role": "tool", "tool_call_id": "c1", "content": huge}]
            recorder.bind(msgs)
            return _fake_result("ok")

        with patch.object(agent_loop, "run_agent", side_effect=fake_run):
            result = session_runner.run_agent("read big file", config)

        sid = result["session_id"]
        meta = session_store.load_meta(self.workspace, sid)
        messages = session_store.load_messages(self.workspace, sid)
        assert meta is not None and messages is not None
        self.assertTrue(meta["truncated"])
        self.assertIn("500 characters omitted", messages[2]["content"])

    @unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
    def test_pruning_enforces_max_sessions_per_workspace(self) -> None:
        session_store.enable()
        base = time.time() - 100
        with patch.object(session_store, "MAX_SESSIONS_PER_WORKSPACE", 3):
            for idx in range(5):
                sid = f"{idx + 1:012x}"
                session_store.save(
                    self.workspace,
                    {"session_id": sid, "updated_at": base + idx},
                    [{"role": "system", "content": "sys"}],
                )
            self.assertEqual(len(session_store.list_meta(self.workspace, 0)), 5)

            with patch.dict(os.environ, {"DEEPSEEK_SESSION_AUTO_DELETE": "on"}):
                session_store.save(
                    self.workspace,
                    {"session_id": f"{6:012x}", "updated_at": base + 6},
                    [{"role": "system", "content": "sys"}],
                )

        listed = session_store.list_meta(self.workspace, 0)
        self.assertEqual(len(listed), 3)
        self.assertEqual([item["session_id"] for item in listed], [f"{6:012x}", f"{5:012x}", f"{4:012x}"])

    def test_disabled_recording_writes_no_files(self) -> None:
        session_store.disable()
        config = Config("sk-test", self.workspace, allowed_tools=["Read"])
        with patch.object(agent_loop, "run_agent", return_value=_fake_result("ok")):
            result = session_runner.run_agent("task", config)

        self.assertNotIn("session_id", result)
        self.assertFalse(self.sessions.exists())

    @unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
    def test_warm_gzip_archival_transparent_load_and_cold_expiry(self) -> None:
        session_store.enable()
        t0 = time.time()
        warm_id = "111111111111"
        cold_id = "222222222222"
        live_id = "333333333333"
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello " * 200}]
        session_store.save(self.workspace, {"session_id": warm_id, "updated_at": t0 + 22 * 86_400}, msgs)
        session_store.save(self.workspace, {"session_id": cold_id, "updated_at": t0}, msgs)
        session_store.save(self.workspace, {"session_id": live_id, "updated_at": t0}, msgs)

        scope = session_store.scope_directory(self.workspace, create=False)
        assert scope is not None
        # Default: lossless compression only (9-day and 31-day sessions are both compressed, 0 deleted).
        summary_default = session_gc.enforce_workspace_limits(scope, {live_id}, now=t0 + 31 * 86_400)
        self.assertEqual(summary_default["archived"], 2)
        self.assertEqual(summary_default["deleted"], 0)
        self.assertFalse((scope / f"{warm_id}.messages.json").exists())
        self.assertTrue((scope / f"{warm_id}.messages.json.gz").is_file())
        self.assertTrue(session_store.load_meta(self.workspace, warm_id)["archived"])  # type: ignore[index]
        self.assertEqual(session_store.load_messages(self.workspace, warm_id), msgs)
        self.assertEqual(session_store.load_messages(self.workspace, cold_id), msgs)
        self.assertEqual(session_store.workspace_storage_stats(self.workspace)["archived_count"], 2)

        # Opt-in TTL deletes the 31-day session while still protecting live_id.
        with patch.dict(os.environ, {"DEEPSEEK_SESSION_TTL_DAYS": "30"}):
            summary_ttl = session_gc.enforce_workspace_limits(scope, {live_id}, now=t0 + 31 * 86_400)
        self.assertEqual(summary_ttl["deleted"], 1)
        self.assertIsNone(session_store.load_meta(self.workspace, cold_id))
        self.assertIsNotNone(session_store.load_meta(self.workspace, warm_id))
        self.assertIsNotNone(session_store.load_meta(self.workspace, live_id))

        # Re-saving (e.g., on resume) rehydrates to hot JSON and deletes stale .gz.
        session_store.save(self.workspace, {"session_id": warm_id, "updated_at": t0 + 31 * 86_400}, msgs)
        self.assertTrue((scope / f"{warm_id}.messages.json").is_file())
        self.assertFalse((scope / f"{warm_id}.messages.json.gz").exists())
        self.assertFalse(session_store.load_meta(self.workspace, warm_id)["archived"])  # type: ignore[index]

    @unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
    def test_workspace_and_global_byte_caps_compress_then_delete(self) -> None:
        session_store.enable()
        now = time.time()
        ws2 = self.root / "ws2"
        ws2.mkdir()
        big_msgs = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "".join(chr(65 + (i % 26)) for i in range(6000))}]
        for idx in range(3):
            session_store.save(self.workspace, {"session_id": f"{idx + 1:012x}", "updated_at": now - 100 + idx}, big_msgs)
        session_store.save(ws2, {"session_id": "aaaaaaaaaaaa", "updated_at": now - 50}, big_msgs)

        # Default under tiny cap compresses without deleting anything.
        res_lossless = session_gc.run_global_gc(self.sessions, None, set(), force=True, now=now, max_bytes=350)
        self.assertEqual(res_lossless["deleted"], 0)
        self.assertEqual(len(session_store.list_meta(self.workspace, 0)) + len(session_store.list_meta(ws2, 0)), 4)
        scope1 = session_store.scope_directory(self.workspace, create=False)
        assert scope1 is not None
        self.assertTrue((scope1 / f"{1:012x}.messages.json.gz").is_file())

        # Opt-in deletion evicts oldest-first across scopes.
        session_gc.run_global_gc(self.sessions, None, set(), force=True, now=now, max_bytes=350, allow_delete=True)
        remaining = len(session_store.list_meta(self.workspace, 0)) + len(session_store.list_meta(ws2, 0))
        self.assertLessEqual(remaining, 1)

    @unittest.skipIf(os.name == "nt", "POSIX transaction dir tests")
    def test_prune_empty_tx_dirs_and_rotate_discarded_archive(self) -> None:
        tx_root = self.root / "transactions"
        tx_root.mkdir(mode=0o700)
        old_empty = tx_root / "old_empty"
        fresh_empty = tx_root / "fresh_empty"
        non_empty = tx_root / "non_empty"
        for d in (old_empty, fresh_empty, non_empty):
            d.mkdir()
        (non_empty / "rec.json").write_text("{}")
        now = time.time()
        os.utime(old_empty, (now - 100_000, now - 100_000))
        os.utime(non_empty, (now - 100_000, now - 100_000))

        removed = session_gc.prune_empty_transaction_dirs(tx_root, now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(old_empty.exists())
        self.assertTrue(fresh_empty.exists())
        self.assertTrue(non_empty.exists())

        with patch.object(transaction_journal, "JOURNAL_DIRECTORY", tx_root), \
             patch.object(transaction_recovery, "MAX_DISCARDED_ARCHIVE_BYTES", 512):
            archive = self.root / "discarded-mutations.jsonl"
            archive.write_text("x" * 600, encoding="utf-8")
            self.assertTrue(transaction_recovery._archive_unexplained([{"transaction_id": "a" * 32, "status": "uncertain"}]))
            self.assertTrue((self.root / "discarded-mutations.jsonl.1").is_file())
            self.assertIn("a" * 32, archive.read_text(encoding="utf-8"))

    def test_cache_hit_tokens_parsed_and_formatted(self) -> None:
        raw_ds = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "prompt_cache_hit_tokens": 800},
        }
        parsed_ds = ProviderResponse.from_payload(raw_ds)
        assert parsed_ds.usage is not None
        self.assertEqual(parsed_ds.usage.cache_hit_tokens, 800)

        raw_oai = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 250}},
        }
        parsed_oai = ProviderResponse.from_payload(raw_oai)
        assert parsed_oai.usage is not None
        self.assertEqual(parsed_oai.usage.cache_hit_tokens, 250)

        formatted = format_sync_result({
            "final_message": "ok", "turns_used": 1, "tool_calls": 0,
            "tokens": {"prompt": 1000, "completion": 50, "total": 1050, "cache_hit": 800},
            "duration_seconds": 1.0, "bash": {}, "session_id": "abc123def456", "context_health": "heavy",
        })
        self.assertIn("1050 tokens (cache hit 80%)", formatted)
        self.assertIn("[deepseek-mcp context] heavy", formatted)


@unittest.skipIf(os.name == "nt", "session persistence is disabled on Windows")
class SessionMcpToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        self.journal = self.root / "journal"
        self.locks = self.root / "locks"
        self.config = Config("sk-test", self.workspace, allowed_tools=["Read", "Edit", "Glob", "Grep", "Bash"])
        self.manager = DeepSeekJobManager(lock_directory=self.locks)
        patches = (
            patch.dict(os.environ, {
                "ANTIGRAVITY_CONVERSATION_ID": "", "ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "",
                "CODEX_THREAD_ID": "", "CLAUDE_SESSION_ID": "",
                "CODEX_HOME": str(self.root / "no_codex"), "CLAUDE_CONFIG_DIR": str(self.root / "no_claude"),
            }),
            patch.object(session_store, "SESSIONS_DIRECTORY", self.sessions),
            patch.object(transaction_journal, "JOURNAL_DIRECTORY", self.journal),
            patch.object(server, "job_manager", self.manager),
            patch.object(server.Config, "load", return_value=self.config),
            patch.object(server, "load_recovery_config", return_value=self.config),
            patch.object(session_api, "load_recovery_config", return_value=self.config),
            patch("deepseek_mcp.config.runtime_is_within_workspace", return_value=False),
            patch.object(server, "_record_usage", return_value=True),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        session_gc._last_global_gc = 0.0
        was_enabled = session_store.enabled()
        session_store.enable()
        self.addCleanup(lambda: session_store.enable() if was_enabled else session_store.disable())

    def test_conversation_isolation_trace_view_activity_and_cross_conv_guard(self) -> None:
        seen: list[dict] = []

        def fake_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            seen.append({"task": task, "capability": cfg.delegation_capability,
                         "model": cfg.model, "history": history})
            base = list(history) if history else [{"role": "system", "content": "sys"}]
            msgs = [*base, {"role": "user", "content": task}]
            recorder.bind(msgs)
            if history is None:
                msgs.extend([
                    {"role": "assistant", "content": "reading", "tool_calls": [
                        {"id": "call-1", "type": "function", "function": {"name": "Read", "arguments": '{"path":"a.py"}'}}
                    ]},
                    {"role": "tool", "tool_call_id": "call-1", "content": "SECRET=123"},
                    {"role": "assistant", "content": "found secret"},
                ])
                return _fake_result("found secret", turns=2, tool_calls=1, tokens=100, cache_hit=30)
            msgs.append({"role": "assistant", "content": "repeated 123"})
            return _fake_result("repeated 123", turns=1, tool_calls=0, tokens=40, cache_hit=25)

        fake_ctx = SimpleNamespace(session=SimpleNamespace(
            client_params=SimpleNamespace(clientInfo=SimpleNamespace(name="Antigravity"))
        ))
        with patch.object(agent_loop, "run_agent", side_effect=fake_run):
            first_out = asyncio.run(server.delegate_to_deepseek_readonly(
                "inspect a.py", conversation_id="conv-alpha", label="ios/tutorial", ctx=fake_ctx,
            ))
            sid = first_out.split("[deepseek-mcp session] ", 1)[1].split()[0]

            # Another conversation sees 0 by default, and reports other_conversations_count=1.
            beta_list = json.loads(_call_mcp("list_deepseek_sessions", {"conversation_id": "conv-beta"}))
            self.assertEqual(beta_list["count"], 0)
            self.assertEqual(beta_list["other_conversations_count"], 1)
            self.assertIn("hint", beta_list)

            # Matching conversation + label sees it, with ownership & extracted files.
            alpha_list = json.loads(_call_mcp(
                "list_deepseek_sessions", {"conversation_id": "conv-alpha", "label": "tutorial"},
            ))
            self.assertEqual(alpha_list["count"], 1)
            self.assertEqual(alpha_list["sessions"][0]["ownership"], "current_conversation")
            self.assertEqual(alpha_list["sessions"][0]["client_name"], "Antigravity")
            self.assertEqual(alpha_list["sessions"][0]["files_read"], ["a.py"])
            self.assertIn("storage", alpha_list)

            # Compact trace view + legacy include_messages=True compatibility (protected across conversations).
            traced = json.loads(_call_mcp("get_deepseek_session", {
                "session_id": sid, "view": "trace", "conversation_id": "conv-alpha",
            }))
            self.assertEqual(traced["session"]["ownership"], "current_conversation")
            self.assertEqual(traced["trace"][1]["actions"][0]["tool"], "Read")
            self.assertEqual(traced["trace"][1]["actions"][0]["target"], "a.py")
            raw_view = json.loads(_call_mcp("get_deepseek_session", {
                "session_id": sid, "include_messages": True, "conversation_id": "conv-alpha",
            }))
            self.assertEqual(raw_view["messages"][3]["tool_call_id"], "call-1")
            denied_get = json.loads(_call_mcp("get_deepseek_session", {
                "session_id": sid, "view": "messages", "conversation_id": "conv-beta",
            }))
            self.assertFalse(denied_get["ok"])
            self.assertIn("another conversation", denied_get["error"])

            # Cross-conversation & cross-capability resume are refused unless allowed & matched.
            wrong_cap = _call_mcp("resume_deepseek", {
                "session_id": sid, "message": "hi", "conversation_id": "conv-alpha",
            })
            self.assertIn("resume_deepseek_readonly", wrong_cap)
            blocked = _call_mcp("resume_deepseek_readonly", {
                "session_id": sid, "message": "hi", "conversation_id": "conv-beta",
            })
            self.assertIn("belongs to conversation 'conv-alpha'", blocked)

            resumed_out = _call_mcp("resume_deepseek_readonly", {
                "session_id": sid, "message": "repeat it", "model": "pro", "conversation_id": "conv-alpha",
            })

        self.assertIn("repeated 123", resumed_out)
        self.assertEqual(seen[1]["capability"], "readonly")
        self.assertEqual(seen[1]["model"], self.config.pro_model)
        after = json.loads(_call_mcp("get_deepseek_session", {"session_id": sid, "conversation_id": "conv-alpha"}))
        self.assertEqual(after["session"]["runs"], 2)
        self.assertEqual(after["session"]["cache_hit_tokens"], 55)

        # Explicit cross-conversation override works too.
        with patch.object(agent_loop, "run_agent", side_effect=fake_run):
            ok_cross = _call_mcp("resume_deepseek_readonly", {
                "session_id": sid, "message": "handover", "conversation_id": "conv-beta",
                "allow_cross_conversation": True,
            })
        self.assertIn("repeated 123", ok_cross)

    def test_sync_failure_attaches_session_id_for_post_mortem(self) -> None:
        def fail_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": task}]
            recorder.bind(msgs)
            raise AgentBudgetExceeded("run token budget exceeded")

        with patch.object(agent_loop, "run_agent", side_effect=fail_run), \
             self.assertLogs("deepseek_mcp.server", level="ERROR"):
            err = _call_mcp("delegate_to_deepseek_readonly", {"task": "too huge", "conversation_id": "conv-err"})

        self.assertIn("run token budget exceeded", err)
        self.assertIn("[deepseek-mcp session] ", err)
        sid = err.split("[deepseek-mcp session] ", 1)[1].split()[0]
        traced = json.loads(_call_mcp("get_deepseek_session", {"session_id": sid, "view": "trace", "conversation_id": "conv-err"}))
        self.assertEqual(traced["session"]["status"], "failed")

    def test_background_job_inherits_origin_and_is_traceable_while_live(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def fake_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": task}]
            recorder.bind(msgs)
            entered.set()
            release.wait(timeout=5)
            msgs.append({"role": "assistant", "content": "bg done"})
            return _fake_result("bg done")

        with patch.object(agent_loop, "run_agent", side_effect=fake_run):
            started = json.loads(_call_mcp("start_deepseek", {
                "task": "bg task", "conversation_id": "conv-bg", "label": "bg-mod",
            }))
            job_id = started["job_id"]
            self.assertTrue(entered.wait(timeout=5))

            live = json.loads(_call_mcp("get_deepseek_session", {
                "session_id": job_id, "view": "trace", "conversation_id": "conv-bg",
            }))
            self.assertTrue(live["session"]["live"])
            self.assertEqual(live["session"]["conversation_id"], "conv-bg")
            self.assertEqual(live["session"]["label"], "bg-mod")

            release.set()
            self.assertTrue(self.manager.wait_for_terminal(job_id, timeout=5))

        finished = json.loads(_call_mcp("get_deepseek_session", {"session_id": job_id, "conversation_id": "conv-bg"}))
        self.assertEqual(finished["session"]["status"], "completed")

    def test_contract_session_is_traceable_but_cannot_be_resumed(self) -> None:
        def fake_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": task},
                    {"role": "assistant", "content": "contract ok"}]
            recorder.bind(msgs)
            return _fake_result("contract ok")

        with patch.object(agent_loop, "run_agent", side_effect=fake_run):
            out = _call_mcp(
                "delegate_to_deepseek_readonly_with_contract",
                {"task": "read", "contract": {"intent": "readonly_scan", "permissions": {"read_paths": ["**/*"], "write_paths": []}}},
            )
        sid = out.split("[deepseek-mcp session] ", 1)[1].split()[0]
        self.assertTrue(json.loads(_call_mcp("get_deepseek_session", {"session_id": sid}))["session"]["contract_bound"])
        self.assertIn("contract-bound", _call_mcp("resume_deepseek_readonly", {"session_id": sid, "message": "continue"}))

    def test_delete_deepseek_sessions_filters_dry_run_and_protects_live(self) -> None:
        # Empty filter must be rejected.
        rejected = json.loads(_call_mcp("delete_deepseek_sessions", {}))
        self.assertFalse(rejected["ok"])
        self.assertIn("filter", rejected["error"])

        now = time.time()
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        records = [
            ("111111111111", "conv-1", "ios/perf", now - 20 * 86_400, True),
            ("222222222222", "conv-1", "android/ui", now - 1 * 86_400, False),
            ("333333333333", "conv-2", "ios/login", now - 5 * 86_400, False),
            ("444444444444", "conv-3", "backend/auth", now - 1 * 86_400, False),
        ]
        for sid, conv, lbl, ts in [(s, c, l, t) for s, c, l, t, _ in records]:
            session_store.save(self.workspace, {
                "session_id": sid, "conversation_id": conv, "label": lbl, "updated_at": ts, "status": "completed",
            }, msgs)
        scope = session_store.scope_directory(self.workspace, create=False)
        assert scope is not None
        session_gc._compress_session(scope, "111111111111")

        # Invalid filter inputs must fail cleanly.
        self.assertFalse(json.loads(_call_mcp("delete_deepseek_sessions", {"session_ids": ["  "], "conversation_id": "conv-1"}))["ok"])
        self.assertFalse(json.loads(_call_mcp("delete_deepseek_sessions", {"older_than_days": -1}))["ok"])

        # Cross-conversation delete blocked by default.
        denied_del = json.loads(_call_mcp("delete_deepseek_sessions", {"session_ids": ["111111111111"], "conversation_id": "conv-2"}))
        self.assertEqual(denied_del["deleted_count"], 0)
        self.assertIsNotNone(session_store.load_meta(self.workspace, "111111111111"))

        # dry_run previews without deleting.
        preview = json.loads(_call_mcp("delete_deepseek_sessions", {"conversation_id": "conv-1", "dry_run": True}))
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(set(preview["deleted_ids"]), {"111111111111", "222222222222"})
        self.assertGreater(preview["freed_bytes"], 0)
        self.assertEqual(len(session_store.list_meta(self.workspace, 0)), 4)

        # Delete archived_only=True -> deletes only 1111...
        del_arch = json.loads(_call_mcp("delete_deepseek_sessions", {"archived_only": True, "allow_cross_conversation": True}))
        self.assertEqual(del_arch["deleted_ids"], ["111111111111"])
        self.assertIsNone(session_store.load_meta(self.workspace, "111111111111"))

        # Delete older_than_days=3 -> deletes 3333... (5 days old), keeps 2222 and 4444.
        del_old = json.loads(_call_mcp("delete_deepseek_sessions", {"older_than_days": 3, "allow_cross_conversation": True}))
        self.assertEqual(del_old["deleted_ids"], ["333333333333"])

        # Delete by label -> deletes 2222...
        del_lbl = json.loads(_call_mcp("delete_deepseek_sessions", {"label": "android", "conversation_id": "conv-1"}))
        self.assertEqual(del_lbl["deleted_ids"], ["222222222222"])

        # Live session skipped only when filter matches; deleted once inactive.
        with patch.object(session_api, "active_session_ids", return_value={"444444444444"}), \
             patch.object(session_api, "active_recorder", return_value=SimpleNamespace(meta_snapshot=lambda: {
                 "session_id": "444444444444", "conversation_id": "conv-3", "label": "backend/auth", "updated_at": now,
             })):
            skipped = json.loads(_call_mcp("delete_deepseek_sessions", {"session_ids": ["444444444444"], "conversation_id": "conv-3"}))
        self.assertEqual(skipped["deleted_count"], 0)
        self.assertEqual(skipped["skipped_live"], ["444444444444"])
        self.assertIsNotNone(session_store.load_meta(self.workspace, "444444444444"))

        final_del = json.loads(_call_mcp("delete_deepseek_sessions", {"session_ids": ["444444444444"], "conversation_id": "conv-3"}))
        self.assertEqual(final_del["deleted_ids"], ["444444444444"])
        self.assertEqual(session_store.list_meta(self.workspace, 0), [])

    def test_codex_thread_id_end_to_end_and_anti_spoofing(self) -> None:
        def fake_run(task: str, cfg: Config, *, recorder=None, history=None, **_kw):
            base = list(history) if history else [{"role": "system", "content": "sys"}]
            msgs = [*base, {"role": "user", "content": task}, {"role": "assistant", "content": "ok"}]
            recorder.bind(msgs)
            return _fake_result("ok")

        tid = "019d0000-0000-7000-8000-000000000321"
        with patch.dict(os.environ, {"CODEX_THREAD_ID": tid}), patch.object(agent_loop, "run_agent", side_effect=fake_run):
            out = _call_mcp("delegate_to_deepseek", {"task": "coding work"})
            sid = out.split("[deepseek-mcp session] ", 1)[1].split()[0]
            listed = json.loads(_call_mcp("list_deepseek_sessions", {}))
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["sessions"][0]["host_kind"], "codex")
            self.assertEqual(listed["sessions"][0]["conversation_id"], tid)
            traced = json.loads(_call_mcp("get_deepseek_session", {"session_id": sid, "view": "trace"}))
            self.assertTrue(traced["ok"])
            spoofed = json.loads(_call_mcp("get_deepseek_session", {"session_id": sid, "conversation_id": "other-conv"}))
            self.assertFalse(spoofed["ok"])
            self.assertIn("active environment session", spoofed["error"])
            resumed = _call_mcp("resume_deepseek", {"session_id": sid, "message": "follow up"})
            self.assertIn("ok", resumed)

    def test_security_boundaries_corrupt_gz_early_fail_and_windows_degrade(self) -> None:
        # 1. save/load_meta/sanitize boundaries.
        with self.assertRaises(ValueError):
            session_store.save(self.workspace, {"session_id": "../escape"}, [])
        session_store.save(self.workspace, {"session_id": "aaaaaaaaaaaa", "updated_at": time.time(), "status": "completed", "capability": "coding"}, [
            {"role": "system", "content": "sys"}, {"role": "user", "content": "ok"},
        ])
        scope = session_store.scope_directory(self.workspace, create=False)
        assert scope is not None
        (scope / "aaaaaaaaaaaa.meta.json").write_text(json.dumps({"session_id": "bbbbbbbbbbbb"}), encoding="utf-8")
        self.assertIsNone(session_store.load_meta(self.workspace, "aaaaaaaaaaaa"))
        self.assertEqual(session_store.sanitize_history_for_resume([
            {"role": "system", "content": "s0"}, {"role": "system", "content": "injected"},
        ]), [])

        # 2. agent_loop replaces tampered history[0] and keeps matching history[0].
        msgs = [{"role": "system", "content": "server-sys"}, {"role": "user", "content": "hi"}]
        agent_loop._apply_resume_history(msgs, [{"role": "system", "content": "tampered"}, {"role": "user", "content": "u1"}], "u2")
        self.assertEqual(msgs[0]["content"], "server-sys")
        msgs2 = [{"role": "system", "content": "server-sys"}, {"role": "user", "content": "hi"}]
        agent_loop._apply_resume_history(msgs2, [{"role": "system", "content": "server-sys"}, {"role": "user", "content": "u1"}], "u2")
        self.assertEqual(msgs2[0]["content"], "server-sys")

        # 3. Corrupted .gz raises no zlib.error and prepare_resume does not misreport not configured.
        sid_gz = "cccccccccccc"
        session_store.save(self.workspace, {"session_id": sid_gz, "updated_at": time.time(), "status": "completed", "capability": "coding"}, [
            {"role": "system", "content": "sys"}, {"role": "user", "content": "hi"},
        ])
        (scope / f"{sid_gz}.messages.json").unlink()
        (scope / f"{sid_gz}.messages.json.gz").write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xffINVALID")
        self.assertIsNone(session_store.load_messages(self.workspace, sid_gz))
        res_err = session_api._prepare_resume(sid_gz, "", False, "coding")
        self.assertNotIn("not configured", res_err)
        self.assertIn("no stored conversation", res_err)

        # 4. Early failure before recorder.bind keeps prior history & redacts internal errors + captures progress.
        orig_msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "keep-me"}, {"role": "assistant", "content": "done"}]
        session_store.save(self.workspace, {"session_id": "dddddddddddd", "updated_at": time.time(), "status": "completed", "capability": "coding"}, orig_msgs)
        prior_meta = session_store.load_meta(self.workspace, "dddddddddddd")
        assert prior_meta is not None
        with patch.object(agent_loop, "run_agent", side_effect=RuntimeError("secret=/abs/path/token")):
            with self.assertRaises(RuntimeError):
                tok = session_runner.RESUME.set(session_runner.ResumeRequest(prior_meta, tuple(orig_msgs)))
                try:
                    session_runner.run_agent("retry", self.config)
                finally:
                    session_runner.RESUME.reset(tok)
        self.assertEqual(session_store.load_messages(self.workspace, "dddddddddddd"), orig_msgs)
        after_err = session_store.load_meta(self.workspace, "dddddddddddd")
        assert after_err is not None
        self.assertEqual(after_err["error"], "RuntimeError")
        self.assertNotIn("secret", after_err["error"])

        # 5. Late cancellation syncs disk session status, extract_activity ignores ERROR/SKIPPED, model="pro" honored.
        session_store.save(self.workspace, {"session_id": "eeeeeeeeeeee", "updated_at": time.time(), "status": "completed", "capability": "coding"}, orig_msgs)
        session_runner.mark_session_cancelled(self.workspace, "eeeeeeeeeeee")
        self.assertEqual(session_store.load_meta(self.workspace, "eeeeeeeeeeee")["status"], "cancelled")  # type: ignore[index]
        act = session_trace.extract_activity([
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "Edit", "arguments": '{"file_path":"bad.py"}'}},
                {"id": "c2", "function": {"name": "Edit", "arguments": '{"file_path":"skip.py"}'}},
                {"id": "c3", "function": {"name": "Edit", "arguments": '{"file_path":"good.py"}'}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "ERROR: failed"},
            {"role": "tool", "tool_call_id": "c2", "content": "SKIPPED: cancelled"},
            {"role": "tool", "tool_call_id": "c3", "content": "ok"},
        ])
        self.assertEqual(act["files_modified"], ["good.py"])
        same_slot_cfg = Config("sk-test", self.workspace, flash_model="ds-shared", pro_model="ds-shared")
        self.assertEqual(session_runner._model_choice(same_slot_cfg, "pro"), "pro")
        with patch.object(os, "name", "nt"):
            self.assertEqual(session_gc.prune_empty_transaction_dirs(self.root), 0)
            self.assertIsNone(session_store.scope_directory(self.workspace, create=False))
            self.assertEqual(session_host_sync.sync_deleted_conversations(self.sessions, set())["skipped"], "windows")


if __name__ == "__main__":
    unittest.main()
