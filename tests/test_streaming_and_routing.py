from __future__ import annotations

import datetime
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from deepseek_mcp import provider_routing, provider_sse, result_format, server
from deepseek_mcp.agent_loop import run_agent
from deepseek_mcp.config import Config
from deepseek_mcp.job_manager import DeepSeekJobManager
from deepseek_mcp.mcp_progress import PROGRESS_REPORTER, ProgressReporter
from deepseek_mcp.provider_routing import (
    SlotProviderConfig,
    apply_slot_routing,
    estimate_run_cost,
    is_deepseek_peak_utc,
)


def _sse_frame(payload: dict | str) -> bytes:
    if isinstance(payload, str):
        return f"data: {payload}\n\n".encode("utf-8")
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")


class _FakeSSEHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    mode: str = "sse"

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        self.requests.append(body)
        turn = len(self.requests) - 1
        if self.mode == "json_fallback":
            payload = {
                "id": "chatcmpl-fallback",
                "model": body.get("model", "local"),
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "plain json fallback ok"},
                    "finish_reason": "stop",
                }],
            }
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return

        if self.mode == "truncated_sse":
            frames = [
                _sse_frame({
                    "id": "chatcmpl-trunc",
                    "choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}],
                }),
                _sse_frame("[DONE]"),
            ]
        elif turn == 0:
            frames = [
                _sse_frame({
                    "id": "chatcmpl-sse-1",
                    "model": body.get("model", "deepseek-flash"),
                    "choices": [{"index": 0, "delta": {"reasoning_content": "Inspecting target file. "}, "finish_reason": None}],
                }),
                _sse_frame({
                    "choices": [{"index": 0, "delta": {"reasoning_content": "Will call Read."}, "finish_reason": None}],
                }),
                _sse_frame({
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call-sse-0",
                                "type": "function",
                                "function": {"name": "Read", "arguments": '{"path":'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                }),
                _sse_frame({
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": '"hello.txt"}'},
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }),
                _sse_frame({
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 200,
                        "completion_tokens": 40,
                        "prompt_cache_hit_tokens": 120,
                    },
                }),
                _sse_frame("[DONE]"),
            ]
        else:
            frames = [
                _sse_frame({
                    "id": "chatcmpl-sse-2",
                    "model": body.get("model", "deepseek-flash"),
                    "choices": [{"index": 0, "delta": {"reasoning_content": "Formatting answer."}, "finish_reason": None}],
                }),
                _sse_frame({
                    "choices": [{"index": 0, "delta": {"content": "SSE read ok: "}, "finish_reason": None}],
                }),
                _sse_frame({
                    "choices": [{"index": 0, "delta": {"content": "hello sse"}, "finish_reason": "stop"}],
                }),
                _sse_frame({
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 300,
                        "completion_tokens": 25,
                        "prompt_cache_hit_tokens": 200,
                    },
                }),
                _sse_frame("[DONE]"),
            ]

        raw = b"".join(frames)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        for frame in frames:
            self.wfile.write(frame)
            self.wfile.flush()

    def log_message(self, _format: str, *_args) -> None:
        pass


class _MockResponse:
    def __init__(self, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.headers = headers
        self._chunks = chunks

    def iter_bytes(self):
        yield from self._chunks


class StreamingAndProgressTests(unittest.TestCase):
    def _start_server(self, mode: str = "sse") -> str:
        _FakeSSEHandler.requests = []
        _FakeSSEHandler.mode = mode
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeSSEHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/v1"

    def test_sse_stream_end_to_end_with_reasoning_tools_usage_and_live_progress(self) -> None:
        base_url = self._start_server("sse")
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "hello.txt").write_text("hello sse", encoding="utf-8")
            config = Config(
                api_key="local-no-auth",
                workspace=workspace,
                model="deepseek-flash",
                base_url=base_url,
                allowed_tools=["Read"],
                delegation_capability="readonly",
                stream=True,
            )
            events: list[dict] = []

            class RecordingReporter(ProgressReporter):
                def update_stream(self, event):
                    events.append(dict(event))
                    super().update_stream(event)

            reporter = RecordingReporter(config.max_turns)
            token = PROGRESS_REPORTER.set(reporter)
            try:
                result = run_agent("Read hello.txt", config)
            finally:
                PROGRESS_REPORTER.reset(token)

        self.assertEqual(result["final_message"], "SSE read ok: hello sse")
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(result["tokens"]["prompt"], 500)
        self.assertEqual(result["tokens"]["completion"], 65)
        self.assertEqual(result["tokens"]["cache_hit"], 320)
        self.assertEqual(len(_FakeSSEHandler.requests), 2)
        self.assertTrue(_FakeSSEHandler.requests[0].get("stream"))
        self.assertEqual(_FakeSSEHandler.requests[0].get("stream_options"), {"include_usage": True})
        # Verify reasoning_content from Turn 1 was preserved in Turn 2 history.
        turn2_assistants = [
            m for m in _FakeSSEHandler.requests[1]["messages"] if m.get("role") == "assistant"
        ]
        self.assertEqual(len(turn2_assistants), 1)
        self.assertEqual(turn2_assistants[0]["reasoning_content"], "Inspecting target file. Will call Read.")
        # Verify live NDJSON progress events crossed provider_child -> provider_process -> reporter!
        self.assertGreaterEqual(len(events), 2)
        self.assertTrue(any(e.get("reasoning_chars", 0) > 0 for e in events))
        self.assertTrue(any(e.get("content_chars", 0) > 0 for e in events))
        self.assertTrue(any(e.get("tool_calls", 0) > 0 for e in events))

    def test_sse_json_fallback_when_server_ignores_stream_true(self) -> None:
        base_url = self._start_server("json_fallback")
        with tempfile.TemporaryDirectory() as tmpdir:
            config = Config(
                api_key="local-no-auth",
                workspace=Path(tmpdir),
                model="local-model",
                base_url=base_url,
                allowed_tools=["Read"],
                delegation_capability="readonly",
                stream=True,
            )
            result = run_agent("Say hi", config)
        self.assertEqual(result["final_message"], "plain json fallback ok")

    def test_sse_unit_rejects_truncated_encoded_and_oversized_responses(self) -> None:
        truncated = _MockResponse(
            {"content-type": "text/event-stream"},
            [_sse_frame({"choices": [{"index": 0, "delta": {"content": "hi"}}]}), _sse_frame("[DONE]")],
        )
        with self.assertRaisesRegex(ValueError, "finish_reason"):
            provider_sse.read_completion_response(truncated, max_bytes=1024)

        encoded = _MockResponse(
            {"content-type": "text/event-stream", "content-encoding": "gzip"},
            [b"data: [DONE]\n\n"],
        )
        with self.assertRaisesRegex(ValueError, "encoded"):
            provider_sse.read_completion_response(encoded, max_bytes=1024)

        oversized = _MockResponse(
            {"content-type": "text/event-stream"},
            [b"data: " + b"a" * 200 + b"\n\n"],
        )
        with self.assertRaisesRegex(ValueError, "hard limit"):
            provider_sse.read_completion_response(oversized, max_bytes=64)

    def test_background_job_exposes_live_progress_snapshot(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def fake_run_agent(_task, _config, **_kwargs):
            rep = PROGRESS_REPORTER.get()
            assert rep is not None
            rep.update(turns=1, tool_calls=0, tokens=0)
            rep.update_stream({"phase": "thinking", "reasoning_chars": 420, "content_chars": 0, "tool_calls": 0})
            started.set()
            release.wait(5.0)
            return {
                "final_message": "done",
                "turns_used": 1,
                "tool_calls": 0,
                "tokens": {"prompt": 10, "completion": 5, "total": 15},
                "duration_seconds": 0.1,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = Config("sk-test", root, allowed_tools=["Read"], delegation_capability="readonly")
            manager = DeepSeekJobManager(lock_directory=root / "locks")
            with (
                patch("deepseek_mcp.transaction_journal.JOURNAL_DIRECTORY", root / "journal"),
                patch("deepseek_mcp.job_manager.run_agent", side_effect=fake_run_agent),
            ):
                job = manager.start("inspect", "", config)
                self.assertTrue(started.wait(5.0))
                status = manager.status(job["job_id"])
                release.set()
                self.assertTrue(manager.wait_for_terminal(job["job_id"], timeout=5.0))

        self.assertIn("live_progress", status)
        self.assertEqual(status["live_progress"]["phase"], "thinking")
        self.assertEqual(status["live_progress"]["reasoning_chars"], 420)


class SlotRoutingAndCostLedgerTests(unittest.TestCase):
    def test_hybrid_slot_routing_local_flash_and_cloud_pro_zero_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            data = {
                "workspace": str(workspace),
                "flash": "qwen3-coder-local",
                "flash_base_url": "http://127.0.0.1:11434/v1",
                "pro": "deepseek-v4-pro",
                "pro_base_url": "https://api.deepseek.com",
                "pro_api_key_env": "MY_PRO_DEEPSEEK_KEY",
                "allowed_tools": ["Read"],
            }
            with patch.dict(
                os.environ,
                {"DEEPSEEK_API_KEY": "sk-must-not-leak-to-local", "MY_PRO_DEEPSEEK_KEY": "sk-pro-secret"},
                clear=False,
            ):
                os.environ.pop("OPENAI_API_KEY", None)
                flash_cfg = Config._from_data(data, "sk-must-not-leak-to-local")
                apply_slot_routing(flash_cfg, "flash")
                self.assertEqual(flash_cfg.base_url, "http://127.0.0.1:11434/v1")
                self.assertEqual(flash_cfg.api_key, "local-no-auth")
                self.assertFalse(flash_cfg.stream)

                pro_cfg = Config._from_data(data, "sk-must-not-leak-to-local")
                apply_slot_routing(pro_cfg, "pro")
                self.assertEqual(pro_cfg.base_url, "https://api.deepseek.com")
                self.assertEqual(pro_cfg.api_key, "sk-pro-secret")
                self.assertTrue(pro_cfg.stream)

    def test_windows_rejects_stored_slot_api_keys(self) -> None:
        with patch.object(provider_routing.os, "name", "nt"):
            with self.assertRaisesRegex(RuntimeError, "flash_api_key"):
                provider_routing.validate_slot_credential_storage({"flash_api_key": "sk-win-secret"})
            with self.assertRaisesRegex(RuntimeError, "pro_api_key"):
                provider_routing.validate_slot_credential_storage({"pro_api_key": "sk-win-secret"})

    def test_cost_ledger_peak_off_peak_cache_savings_and_formatting(self) -> None:
        # Wed 02:00 UTC -> peak; Wed 12:00 UTC -> off_peak; Sat 02:00 UTC -> off_peak.
        peak_dt = datetime.datetime(2026, 12, 16, 2, 0, tzinfo=datetime.timezone.utc)
        off_weekday = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc)
        weekend = datetime.datetime(2026, 12, 19, 2, 0, tzinfo=datetime.timezone.utc)
        self.assertTrue(is_deepseek_peak_utc(peak_dt))
        self.assertFalse(is_deepseek_peak_utc(off_weekday))
        self.assertFalse(is_deepseek_peak_utc(weekend))

        flash_peak = estimate_run_cost(
            "https://api.deepseek.com", "deepseek-flash",
            prompt_tokens=1_000_000, completion_tokens=500_000, cache_hit_tokens=500_000, now=peak_dt,
        )
        assert flash_peak is not None
        self.assertEqual(flash_peak["pricing_tier"], "peak")
        # 0.5M*0.006 + 0.5M*0.30 + 0.5M*1.20 = 0.003 + 0.15 + 0.60 = 0.753
        self.assertAlmostEqual(flash_peak["estimated_usd"], 0.753, places=6)
        # saved: 0.5M*(0.30 - 0.006) = 0.147
        self.assertAlmostEqual(flash_peak["cache_saved_usd"], 0.147, places=6)

        flash_off = estimate_run_cost(
            "https://api.deepseek.com", "deepseek-flash",
            prompt_tokens=1_000_000, completion_tokens=500_000, cache_hit_tokens=500_000, now=off_weekday,
        )
        assert flash_off is not None
        self.assertEqual(flash_off["pricing_tier"], "off_peak")
        self.assertAlmostEqual(flash_off["estimated_usd"], 0.753 / 2, places=6)

        pro_peak = estimate_run_cost(
            "https://api.deepseek.com", "deepseek-v4-pro",
            prompt_tokens=1_000_000, completion_tokens=1_000_000, cache_hit_tokens=0, now=peak_dt,
        )
        assert pro_peak is not None
        self.assertAlmostEqual(pro_peak["estimated_usd"], 1.32 + 3.96, places=6)

        self.assertIsNone(
            estimate_run_cost(
                "http://127.0.0.1:8080/v1", "deepseek-flash",
                prompt_tokens=1000, completion_tokens=100, now=peak_dt,
            )
        )

        formatted = result_format.format_sync_result({
            "final_message": "done",
            "turns_used": 2,
            "tool_calls": 1,
            "tokens": {"prompt": 1000, "completion": 200, "total": 1200, "cache_hit": 500},
            "duration_seconds": 1.5,
            "cost": flash_peak,
            "workspace_diff": {"mutated_files": ["a.py"], "diff_stat": "a.py | 2 +-"},
            "worktree": {"worktree_id": "abcdef123456", "branch": "deepseek/abcdef123456", "path": "/tmp/wt"},
        })
        self.assertIn("~$0.7530 peak, saved $0.1470 via cache", formatted)
        self.assertIn("[deepseek-mcp diff]", formatted)
        self.assertIn("[deepseek-mcp worktree]", formatted)

    def test_explicit_slot_provider_requires_credential_for_non_loopback_https(self) -> None:
        slot = SlotProviderConfig(base_url="https://custom.example/v1")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "API key not configured"):
                provider_routing.resolve_slot_credential(
                    "https://custom.example/v1", slot, "", "https://api.deepseek.com",
                )


if __name__ == "__main__":
    unittest.main()
