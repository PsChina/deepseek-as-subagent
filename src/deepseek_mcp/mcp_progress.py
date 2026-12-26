"""Best-effort live progress tracking for sync MCP and background jobs."""
from __future__ import annotations

import asyncio
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

PROGRESS_INTERVAL_SECONDS = 2.0


@dataclass
class ProgressReporter:
    """Thread-safe progress snapshot shared between an agent worker and callers."""

    max_turns: int
    turns: int = 0
    tool_calls: int = 0
    tokens: int = 0
    phase: str = "starting"
    reasoning_chars: int = 0
    content_chars: int = 0
    stream_tool_calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update(self, *, turns: int, tool_calls: int, tokens: int) -> None:
        with self._lock:
            self.turns = max(self.turns, turns)
            self.tool_calls = max(self.tool_calls, tool_calls)
            self.tokens = max(self.tokens, tokens)
            self.phase = "running"
            self.reasoning_chars = 0
            self.content_chars = 0
            self.stream_tool_calls = 0

    def update_stream(self, event: dict[str, Any]) -> None:
        with self._lock:
            phase = event.get("phase")
            if isinstance(phase, str) and phase in {"thinking", "responding", "tool_calls"}:
                self.phase = phase
            self.reasoning_chars = max(0, int(event.get("reasoning_chars", 0)))
            self.content_chars = max(0, int(event.get("content_chars", 0)))
            self.stream_tool_calls = max(0, int(event.get("tool_calls", 0)))

    def snapshot(self) -> tuple[int, int, int, str, int, int]:
        with self._lock:
            return (
                self.turns, self.tool_calls, self.tokens,
                self.phase, self.reasoning_chars, self.content_chars,
            )

    def public_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "turns": self.turns,
                "max_turns": self.max_turns,
                "tool_calls": self.tool_calls,
                "tokens": self.tokens,
                "phase": self.phase,
                "reasoning_chars": self.reasoning_chars,
                "content_chars": self.content_chars,
            }


PROGRESS_REPORTER: ContextVar[ProgressReporter | None] = ContextVar(
    "deepseek_mcp_progress", default=None,
)


def report_agent_progress(state: Any, turns: int) -> None:
    """Publish turn/tool progress when a live reporter is bound."""
    reporter = PROGRESS_REPORTER.get()
    if reporter is None:
        return
    tokens = int(getattr(state, "prompt_tokens", 0)) + int(getattr(state, "completion_tokens", 0))
    reporter.update(turns=turns, tool_calls=int(getattr(state, "tool_calls", 0)), tokens=tokens)


def report_stream_progress(event: dict[str, Any]) -> None:
    """Publish SSE stream phase/character counters when a live reporter is bound."""
    reporter = PROGRESS_REPORTER.get()
    if reporter is not None:
        reporter.update_stream(event)


def has_progress_token(ctx: object | None) -> bool:
    """True when an MCP request context carries a non-null progressToken."""
    if ctx is None:
        return False
    try:
        meta = ctx.request_context.meta  # type: ignore[attr-defined]
        return bool(meta is not None and meta.progressToken is not None)
    except (AttributeError, LookupError, TypeError, ValueError):
        return False


def _format_progress_message(reporter: ProgressReporter, state: tuple[int, int, int, str, int, int]) -> str:
    turns, tool_calls, tokens, phase, reasoning_chars, content_chars = state
    detail = ""
    if phase == "thinking" and reasoning_chars:
        detail = f" [thinking {reasoning_chars} chars]"
    elif phase == "responding" and content_chars:
        detail = f" [responding {content_chars} chars]"
    elif phase == "tool_calls":
        detail = " [planning tool calls]"
    return f"turn {turns}/{reporter.max_turns}{detail}, {tool_calls} tools, {tokens} tokens"


async def _emit_progress(ctx: Any, reporter: ProgressReporter, state: tuple[int, int, int, str, int, int]) -> None:
    turns = state[0]
    message = _format_progress_message(reporter, state)
    try:
        await ctx.report_progress(progress=float(turns), total=float(reporter.max_turns), message=message)
    except Exception:
        pass


async def wait_with_progress(worker: asyncio.Task, ctx: Any, reporter: ProgressReporter) -> dict:
    """Await a worker task while emitting changed progress snapshots safely."""
    last_sent: tuple[int, int, int, str, int, int] | None = None
    while True:
        done, _ = await asyncio.wait({worker}, timeout=PROGRESS_INTERVAL_SECONDS)
        if done:
            return worker.result()
        current = reporter.snapshot()
        if current != last_sent:
            last_sent = current
            await _emit_progress(ctx, reporter, current)
