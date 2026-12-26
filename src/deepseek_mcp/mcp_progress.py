"""Best-effort MCP progress notifications for synchronous delegations."""
from __future__ import annotations

import asyncio
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

PROGRESS_INTERVAL_SECONDS = 2.0


@dataclass
class ProgressReporter:
    """Thread-safe progress snapshot shared between an agent worker and MCP loop."""

    max_turns: int
    turns: int = 0
    tool_calls: int = 0
    tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update(self, *, turns: int, tool_calls: int, tokens: int) -> None:
        with self._lock:
            self.turns = max(self.turns, turns)
            self.tool_calls = max(self.tool_calls, tool_calls)
            self.tokens = max(self.tokens, tokens)

    def snapshot(self) -> tuple[int, int, int]:
        with self._lock:
            return self.turns, self.tool_calls, self.tokens


PROGRESS_REPORTER: ContextVar[ProgressReporter | None] = ContextVar(
    "deepseek_mcp_progress", default=None,
)


def report_agent_progress(state: Any, turns: int) -> None:
    """Publish progress if a sync MCP caller requested progress notifications."""
    reporter = PROGRESS_REPORTER.get()
    if reporter is None:
        return
    tokens = int(getattr(state, "prompt_tokens", 0)) + int(getattr(state, "completion_tokens", 0))
    reporter.update(turns=turns, tool_calls=int(getattr(state, "tool_calls", 0)), tokens=tokens)


def has_progress_token(ctx: object | None) -> bool:
    """True when an MCP request context carries a non-null progressToken."""
    if ctx is None:
        return False
    try:
        meta = ctx.request_context.meta  # type: ignore[attr-defined]
        return bool(meta is not None and meta.progressToken is not None)
    except (AttributeError, LookupError, TypeError, ValueError):
        return False


async def _emit_progress(ctx: Any, reporter: ProgressReporter, state: tuple[int, int, int]) -> None:
    turns, tool_calls, tokens = state
    message = f"turn {turns}/{reporter.max_turns}, {tool_calls} tools, {tokens} tokens"
    try:
        await ctx.report_progress(progress=float(turns), total=float(reporter.max_turns), message=message)
    except Exception:
        pass


async def wait_with_progress(worker: asyncio.Task, ctx: Any, reporter: ProgressReporter) -> dict:
    """Await a worker task while emitting changed progress snapshots safely."""
    last_sent: tuple[int, int, int] | None = None
    while True:
        done, _ = await asyncio.wait({worker}, timeout=PROGRESS_INTERVAL_SECONDS)
        if done:
            return worker.result()
        current = reporter.snapshot()
        if current != last_sent:
            last_sent = current
            await _emit_progress(ctx, reporter, current)
