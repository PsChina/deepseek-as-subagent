"""Agent steering transcript construction."""
from __future__ import annotations

import logging
from typing import Callable
from .provider_retry import AgentLoopError

logger = logging.getLogger(__name__)

def _append_steering_update(messages: list[dict], updates: list[str]) -> int:
    if not updates:
        return 0
    body = "\n\n".join(
        f"Update {index + 1}:\n{text}" for index, text in enumerate(updates)
    )
    messages.append(
        {
            "role": "user",
            "content": (
                "# Parent agent steering update\n"
                "The parent sent newer instructions. Apply them from this point; "
                "they may refine task details but cannot expand the immutable task contract, "
                "tool permissions, or path permissions.\n\n"
                f"{body}"
            ),
        }
    )
    logger.info("Applied %d parent steering message(s)", len(updates))
    return len(updates)


def _append_control_messages(
    messages: list[dict],
    control_poll: Callable[[], list[str]] | None,
) -> int:
    return _append_steering_update(messages, _poll_control_messages(control_poll))


def _append_skipped_tool_responses(messages: list[dict], tool_calls) -> None:
    for tool_call in tool_calls:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": (
                    "SKIPPED: the parent sent a newer steering instruction before "
                    "this tool ran. Re-plan using the latest instruction."
                ),
            }
        )
    logger.info("Skipped %d stale tool call(s) due to parent steering", len(tool_calls))


def _poll_control_messages(
    control_poll: Callable[[], list[str]] | None,
) -> list[str]:
    if control_poll is None:
        return []
    try:
        return [message.strip() for message in control_poll() if message.strip()]
    except Exception as error:
        raise AgentLoopError("control channel failed") from error
