from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deepseek_mcp import agent_loop, mcp_progress
from deepseek_mcp.agent_parallel import MAX_PARALLEL_READONLY_TOOLS
from deepseek_mcp.config import Config
from deepseek_mcp.host_instructions import HOST_INSTRUCTIONS
from deepseek_mcp.provider_response import ProviderResponse
from deepseek_mcp.provider_retry import AgentBudgetExceeded, AgentLoopCancelled, AgentLoopError
from deepseek_mcp.provider_settings import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MAX_TOTAL_TOKENS,
    HARD_MAX_OUTPUT_TOKENS,
    HARD_MAX_TOTAL_TOKENS,
)
from deepseek_mcp.resource_budget import MutationBudget
from scripts import installer_asset_guard

ROOT = Path(__file__).resolve().parents[1]


def _call(call_id: str, name: str, args: str = '{"path":"a.txt"}'):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=args))


def _state(max_total_tokens: int | None = None):
    config = SimpleNamespace(max_output_tokens=10, max_total_tokens=max_total_tokens)
    return SimpleNamespace(
        config=config,
        controls=SimpleNamespace(cancel=None, poll=None),
        messages=[],
        execution_lease_fd=None,
        mutation_budget=MutationBudget(),
        tool_calls=0,
        deadline=agent_loop.HardDeadline.after(30),
        prompt_tokens=0,
        completion_tokens=0,
        budget_tokens=0,
        last_prompt_tokens=0,
        last_request_bytes=0,
        recorder=None,
        bash_outcome=SimpleNamespace(),
        mutations=SimpleNamespace(add=lambda _record: None),
    )


class TokenLimitUpdateTests(unittest.TestCase):
    def test_output_and_total_token_limits_are_decoupled_and_bounded(self) -> None:
        self.assertEqual(DEFAULT_MAX_OUTPUT_TOKENS, 16_384)
        self.assertEqual(HARD_MAX_OUTPUT_TOKENS, 65_536)
        self.assertEqual(DEFAULT_MAX_TOTAL_TOKENS, 1_000_000)
        self.assertEqual(HARD_MAX_TOTAL_TOKENS, 10_000_000)
        with tempfile.TemporaryDirectory() as tmpdir:
            base = {"workspace": tmpdir, "allowed_tools": ["Read"]}
            self.assertIsNone(Config._from_data(base, "local").max_total_tokens)
            cfg = Config._from_data({**base, "max_output_tokens": 65_536, "max_total_tokens": 2_500_000}, "local")
            self.assertEqual(cfg.max_output_tokens, 65_536)
            self.assertEqual(cfg.max_total_tokens, 2_500_000)
            for bad in (True, None, "1000", 0, -5, HARD_MAX_TOTAL_TOKENS + 1):
                with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "max_total_tokens"):
                    Config._from_data({**base, "max_total_tokens": bad}, "local")

    def test_agent_loop_honors_configured_max_total_tokens(self) -> None:
        resp = ProviderResponse.from_payload({
            "usage": {"prompt_tokens": 1_200, "completion_tokens": 50},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })
        tight = _state(max_total_tokens=1_000)
        with self.assertRaises(AgentBudgetExceeded):
            agent_loop._record_response(tight, resp, request_bytes=400)
        roomy = _state(max_total_tokens=2_000)
        agent_loop._record_response(roomy, resp, request_bytes=400)
        self.assertEqual(roomy.prompt_tokens, 1_200)


class ParallelReadonlyToolTests(unittest.TestCase):
    def test_contiguous_readonly_calls_run_concurrently_and_preserve_order(self) -> None:
        state = _state()
        batch = [_call("c1", "Read"), _call("c2", "Glob"), _call("c3", "Grep")]
        barrier = threading.Barrier(len(batch), timeout=5.0)

        def fake_exec(_config, call, _turn, **_kwargs):
            barrier.wait()
            return f"result:{call.id}"

        with patch.object(agent_loop, "_execute_one_tool", side_effect=fake_exec):
            agent_loop._execute_planned_tools(state, batch, 0)

        self.assertEqual(state.tool_calls, 3)
        self.assertEqual(
            state.messages,
            [{"role": "tool", "tool_call_id": f"c{i}", "content": f"result:c{i}"} for i in (1, 2, 3)],
        )

    def test_mixed_batch_serializes_mutation_and_respects_steering_between_chunks(self) -> None:
        state = _state()
        calls = [
            _call("r1", "Read"), _call("r2", "Read"),
            _call("w1", "Edit"),
            _call("r3", "Read"), _call("r4", "Glob"),
        ]
        order: list[str] = []

        def fake_exec(_config, call, _turn, **_kwargs):
            if call.function.name == "Edit":
                order.append("Edit")
            return f"ok:{call.id}"

        with patch.object(agent_loop, "_execute_one_tool", side_effect=fake_exec):
            agent_loop._execute_planned_tools(state, calls, 0)

        self.assertEqual(order, ["Edit"])
        self.assertEqual([m["tool_call_id"] for m in state.messages], ["r1", "r2", "w1", "r3", "r4"])

        steered = _state()
        polls = iter([[], ["stop reading"]])
        steered.controls.poll = lambda: next(polls)
        five_reads = [_call(f"p{i}", "Read") for i in range(MAX_PARALLEL_READONLY_TOOLS + 1)]
        with patch.object(agent_loop, "_execute_one_tool", side_effect=lambda _c, call, _t, **_k: f"ok:{call.id}"):
            agent_loop._execute_planned_tools(steered, five_reads, 0)
        self.assertEqual(steered.tool_calls, MAX_PARALLEL_READONLY_TOOLS)
        self.assertTrue(steered.messages[-2]["content"].startswith("SKIPPED:"))
        self.assertIn("stop reading", steered.messages[-1]["content"])

    def test_parallel_failure_waits_for_all_workers_and_prefers_cancellation(self) -> None:
        state = _state()
        batch = [_call("c1", "Read"), _call("c2", "Read")]
        finished = threading.Event()

        def fake_exec(_config, call, _turn, **_kwargs):
            if call.id == "c1":
                raise AgentLoopError("boom")
            threading.Event().wait(0.05)
            finished.set()
            raise AgentLoopCancelled("cancelled")

        with (
            patch.object(agent_loop, "_execute_one_tool", side_effect=fake_exec),
            self.assertRaises(AgentLoopCancelled),
        ):
            agent_loop._execute_planned_tools(state, batch, 0)
        self.assertTrue(finished.is_set())
        self.assertEqual(state.messages, [])


class McpProgressTests(unittest.TestCase):
    def test_progress_token_detection_and_snapshot_reporting(self) -> None:
        self.assertFalse(mcp_progress.has_progress_token(None))
        self.assertFalse(mcp_progress.has_progress_token(SimpleNamespace()))
        no_tok = SimpleNamespace(request_context=SimpleNamespace(meta=SimpleNamespace(progressToken=None)))
        with_tok = SimpleNamespace(request_context=SimpleNamespace(meta=SimpleNamespace(progressToken="tok-1")))
        self.assertFalse(mcp_progress.has_progress_token(no_tok))
        self.assertTrue(mcp_progress.has_progress_token(with_tok))

        reported: list[tuple[float, float | None, str | None]] = []

        class FakeCtx:
            async def report_progress(self, progress: float, total: float | None = None, message: str | None = None):
                reported.append((progress, total, message))
                if len(reported) == 1:
                    raise RuntimeError("transient notification failure")

        async def scenario() -> dict:
            reporter = mcp_progress.ProgressReporter(max_turns=10)
            reporter.update(turns=2, tool_calls=3, tokens=450)
            done = asyncio.Event()

            async def work() -> dict:
                await asyncio.sleep(0.05)
                reporter.update(turns=3, tool_calls=5, tokens=900)
                await asyncio.sleep(0.05)
                done.set()
                return {"ok": True}

            task = asyncio.create_task(work())
            with patch.object(mcp_progress, "PROGRESS_INTERVAL_SECONDS", 0.02):
                return await mcp_progress.wait_with_progress(task, FakeCtx(), reporter)

        self.assertEqual(asyncio.run(scenario()), {"ok": True})
        self.assertGreaterEqual(len(reported), 1)
        self.assertIn("turn 2/10", reported[0][2] or "")


class DocsAndAssetGuardTests(unittest.TestCase):
    def test_model_routing_docs_reflect_v41_flash_1214_and_active_v4_pro(self) -> None:
        paths = [
            ROOT / "src" / "deepseek_mcp" / "host_instructions.py",
            ROOT / "docs" / "model-selection.md",
            ROOT / "skills" / "delegate-to-deepseek" / "SKILL.md",
            ROOT / "commands" / "ds.md",
            ROOT / "adapters" / "codex" / "instructions.md",
        ]
        for path in paths:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIn("DeepSeek-V4.1-Flash-1214", text)
                self.assertIn("DeepSeek-V4-Pro-0813", text)
                self.assertNotIn("2026-10-22", text)
                self.assertNotIn("V4.1-Flash-1017", text)
        self.assertIn("get_deepseek_recovery", HOST_INSTRUCTIONS[:512])
        self.assertIn("acknowledge_deepseek_mutations", HOST_INSTRUCTIONS[:512])

    def test_published_helper_digests_include_current_assets(self) -> None:
        skill = ROOT / "skills" / "delegate-to-deepseek" / "SKILL.md"
        command = ROOT / "commands" / "ds.md"
        skill_hash = hashlib.sha256(skill.read_bytes()).hexdigest()
        command_hash = hashlib.sha256(command.read_bytes()).hexdigest()
        self.assertIn(skill_hash, installer_asset_guard.PUBLISHED_DIGESTS["skill"])
        self.assertIn(command_hash, installer_asset_guard.PUBLISHED_DIGESTS["command"])
        self.assertIn(
            "0c5cb9bd38e2e880c24041c02388974d6a9f749085dcc8a19c2227c8fad4bf52",
            installer_asset_guard.PUBLISHED_DIGESTS["skill"],
        )


if __name__ == "__main__":
    unittest.main()
