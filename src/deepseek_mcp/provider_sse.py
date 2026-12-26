"""Bounded, strict OpenAI/DeepSeek SSE delta assembler for provider_child."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

MAX_SSE_LINE_BYTES = 512 * 1024
MAX_TOOL_CALL_SLOTS = 64
PROGRESS_EMIT_INTERVAL_SECONDS = 1.0


@dataclass
class _ToolAccumulator:
    identifier: str = ""
    call_type: str = "function"
    name: str = ""
    arguments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.identifier,
            "type": self.call_type or "function",
            "function": {"name": self.name, "arguments": "".join(self.arguments)},
        }


@dataclass
class _StreamState:
    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    tool_calls: dict[int, _ToolAccumulator] = field(default_factory=dict)
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    model: str | None = None
    response_id: str | None = None
    done: bool = False
    content_chars: int = 0
    reasoning_chars: int = 0
    last_emit: float = 0.0


def _merge_tool_delta(state: _StreamState, item: object) -> None:
    if not isinstance(item, dict):
        raise ValueError("stream tool call delta must be an object")
    idx = item.get("index", 0)
    if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < MAX_TOOL_CALL_SLOTS:
        raise ValueError("stream tool call index is invalid")
    acc = state.tool_calls.setdefault(idx, _ToolAccumulator())
    if isinstance(item.get("id"), str) and item["id"]:
        acc.identifier = item["id"]
    if isinstance(item.get("type"), str) and item["type"]:
        acc.call_type = item["type"]
    fn = item.get("function")
    if isinstance(fn, dict):
        if isinstance(fn.get("name"), str) and fn["name"]:
            acc.name += fn["name"]
        if isinstance(fn.get("arguments"), str) and fn["arguments"]:
            acc.arguments.append(fn["arguments"])


def _apply_delta(state: _StreamState, delta: object) -> None:
    if not isinstance(delta, dict):
        return
    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        state.reasoning.append(reasoning)
        state.reasoning_chars += len(reasoning)
    content = delta.get("content")
    if isinstance(content, str) and content:
        state.content.append(content)
        state.content_chars += len(content)
    tool_deltas = delta.get("tool_calls")
    if tool_deltas is not None:
        if not isinstance(tool_deltas, list):
            raise ValueError("stream tool_calls delta must be a list")
        for item in tool_deltas:
            _merge_tool_delta(state, item)


def _apply_chunk(state: _StreamState, payload: object) -> None:
    if not isinstance(payload, dict):
        raise ValueError("stream chunk must be an object")
    if isinstance(payload.get("id"), str) and not state.response_id:
        state.response_id = payload["id"]
    if isinstance(payload.get("model"), str) and not state.model:
        state.model = payload["model"]
    if isinstance(payload.get("usage"), dict):
        state.usage = payload["usage"]
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("stream choice must be an object")
    _apply_delta(state, first.get("delta"))
    if isinstance(first.get("finish_reason"), str) and first["finish_reason"]:
        state.finish_reason = first["finish_reason"]


def _maybe_emit_progress(
    state: _StreamState,
    on_progress: Callable[[dict[str, Any]], None] | None,
    *,
    force: bool = False,
) -> None:
    if on_progress is None:
        return
    now = time.monotonic()
    if not force and now - state.last_emit < PROGRESS_EMIT_INTERVAL_SECONDS:
        return
    if state.tool_calls:
        phase = "tool_calls"
    elif state.content_chars > 0:
        phase = "responding"
    elif state.reasoning_chars > 0:
        phase = "thinking"
    else:
        return
    state.last_emit = now
    on_progress({
        "kind": "progress",
        "phase": phase,
        "reasoning_chars": state.reasoning_chars,
        "content_chars": state.content_chars,
        "tool_calls": len(state.tool_calls),
    })


def _finalize_payload(state: _StreamState) -> dict[str, Any]:
    if state.finish_reason is None:
        raise ValueError("SSE stream ended without a finish_reason")
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(state.content) if state.content else (None if state.tool_calls else ""),
    }
    if state.reasoning:
        message["reasoning_content"] = "".join(state.reasoning)
    if state.tool_calls:
        ordered = [state.tool_calls[idx].to_dict() for idx in sorted(state.tool_calls)]
        message["tool_calls"] = ordered
    payload: dict[str, Any] = {
        "choices": [{"index": 0, "message": message, "finish_reason": state.finish_reason}],
    }
    if state.response_id:
        payload["id"] = state.response_id
    if state.model:
        payload["model"] = state.model
    if state.usage is not None:
        payload["usage"] = state.usage
    return payload


def _process_sse_line(
    raw_line: bytes,
    state: _StreamState,
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> None:
    line = raw_line.rstrip(b"\r\n")
    if not line or line.startswith(b":"):
        return
    if not line.startswith(b"data:"):
        return
    data = line[5:].strip()
    if not data:
        return
    if data == b"[DONE]":
        state.done = True
        return
    _apply_chunk(state, json.loads(data.decode("utf-8")))
    _maybe_emit_progress(state, on_progress)


def _consume_sse_stream(
    response: Any,
    max_bytes: int,
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    state = _StreamState()
    buf = bytearray()
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("provider response exceeded its hard limit")
        buf.extend(chunk)
        while True:
            newline = buf.find(b"\n")
            if newline < 0:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise ValueError("SSE line exceeded its hard limit")
                break
            line = bytes(buf[: newline + 1])
            del buf[: newline + 1]
            _process_sse_line(line, state, on_progress)
            if state.done:
                break
        if state.done:
            break
    if buf and not state.done:
        _process_sse_line(bytes(buf), state, on_progress)
    _maybe_emit_progress(state, on_progress, force=True)
    return _finalize_payload(state)


def read_completion_response(
    response: Any,
    max_bytes: int,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Read either a single JSON body or a text/event-stream SSE completion."""
    encoding = response.headers.get("content-encoding", "identity")
    if encoding.strip().lower() not in ("", "identity"):
        raise ValueError("encoded provider responses are not accepted")
    content_type = (response.headers.get("content-type", "") or "").lower()
    if "text/event-stream" in content_type:
        return _consume_sse_stream(response, max_bytes, on_progress)
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("provider response exceeded its hard limit")
        chunks.append(chunk)
    payload = json.loads(b"".join(chunks))
    if not isinstance(payload, dict):
        raise ValueError("provider response is not an object")
    return payload
