"""DeepSeek sub-agent loop with bounded tools, tokens, and wall-clock time."""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from .agent_prompt import SYSTEM_PROMPT_TEMPLATE
from .bash_outcome import BashOutcome, record_bash_result
from .config import Config
from .hard_deadline import Deadline, HardDeadline
from .mutation_outcome import (
    MutationAccumulator,
    MutationRecord,
    mutation_failure_message,
)
from .provider_process import MAX_OUTPUT_TOKENS_PER_REQUEST
from .provider_retry import (
    AgentBudgetExceeded,
    AgentLoopCancelled,
    AgentLoopError,
    CancellationSignal,
    call_with_retry as _call_with_retry,
    check_cancel as _check_cancel,
    remaining_seconds as _remaining_seconds,
    MutationOutcomeCancelled,
    MutationOutcomeError,
)
from .resource_budget import (
    MAX_TOOL_CALLS_PER_RUN, MAX_MUTATION_BYTES_PER_RUN,
    MAX_TOOL_CALLS_PER_TURN,
    MutationBudget,
    ResourceBudgetExceeded,
)
from .run_progress import attach_progress
from .tools import build_tool_schemas, execute_tool
from .tool_process import execute_in_subprocess
from .workspace_evidence import collect_workspace_evidence

logger = logging.getLogger(__name__)


class AgentIncompleteResponse(AgentLoopError):
    """A model stopped without producing a usable final answer."""


MAX_TOTAL_TOKENS_PER_RUN = 1_000_000
MAX_PROVIDER_HISTORY_BYTES = 12 * 1024 * 1024
ESTIMATED_BYTES_PER_TOKEN = 4


@dataclass(frozen=True)
class _AgentControls:
    poll: Callable[[], list[str]] | None
    finalize: Callable[[], list[str]] | None
    cancel: CancellationSignal | None


@dataclass
class _AgentState:
    config: Config
    tools: list[dict]
    controls: _AgentControls
    messages: list[dict]
    started: float
    deadline: Deadline
    execution_lease_fd: int | None = None
    recorder: object | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    budget_tokens: int = 0
    last_prompt_tokens: int = 0
    last_request_bytes: int = 0
    tool_calls: int = 0
    empty_final_attempts: int = 0
    bash_outcome: BashOutcome = field(default_factory=BashOutcome)
    mutation_budget: MutationBudget = field(default_factory=MutationBudget)
    mutations: MutationAccumulator = field(default_factory=MutationAccumulator)


def _apply_resume_history(messages: list[dict], history: list[dict], task: str) -> None:
    server_system = messages[0]
    rest = history[1:] if history[0].get("role") == "system" else history
    first = history[0] if history[0] == server_system else server_system
    messages[:] = [first, *rest, {"role": "user", "content": task}]


def run_agent(
    task: str,
    config: Config,
    *,
    control_poll: Callable[[], list[str]] | None = None,
    control_finalize: Callable[[], list[str]] | None = None,
    cancel_signal: CancellationSignal | None = None,
    execution_lease_fd: int | None = None,
    recorder=None,
    history: list[dict] | None = None,
) -> dict:
    """Run until a final response or a configured safety limit is reached.

    `history` continues a prior conversation: `task` becomes its next user turn.
    `recorder` receives the live message list so the host can trace the run.
    """
    controls = _AgentControls(control_poll, control_finalize, cancel_signal)
    state = _create_agent_state(
        task,
        config,
        build_tool_schemas(config.allowed_tools),
        controls,
        execution_lease_fd,
    )
    if history:
        _apply_resume_history(state.messages, history, task)
    if recorder is not None:
        recorder.bind(state.messages)
        state.recorder = recorder
    try:
        _checkpoint(state)
        for turn in range(config.max_turns):
            result = _run_turn(state, turn)
            if result is not None:
                return result
            _checkpoint(state)
        _raise_max_turns(state)
    except (AgentLoopCancelled, AgentLoopError) as error:
        _raise_with_mutation_records(state, error)
    except Exception as error:
        if state.mutations.records:
            _raise_with_mutation_records(state, error)
        attach_progress(error, state)
        raise


def _raise_with_mutation_records(
    state: _AgentState, error: BaseException,
) -> None:
    attach_progress(error, state)
    if not state.mutations.records:
        raise error
    reason = error if isinstance(error, AgentLoopError) else "unexpected internal failure"
    message = mutation_failure_message(state.mutations.records, reason)
    error_type = (
        MutationOutcomeCancelled
        if isinstance(error, AgentLoopCancelled)
        else MutationOutcomeError
    )
    stopped = error_type(message, tuple(state.mutations.records))
    attach_progress(stopped, state)
    raise stopped from None


def _create_agent_state(
    task: str,
    config: Config,
    tools: list[dict],
    controls: _AgentControls,
    execution_lease_fd: int | None,
) -> _AgentState:
    policy = getattr(config, "effective_policy", None)
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(tools=", ".join(config.allowed_tools), workspace=config.workspace, contract_rules=policy.prompt_instructions() if policy is not None else "")
    started = time.time()
    return _AgentState(
        config=config,
        tools=tools,
        controls=controls,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": task},
        ],
        started=started,
        deadline=HardDeadline.after(config.max_run_seconds),
        execution_lease_fd=execution_lease_fd,
        mutation_budget=MutationBudget(limit=policy.max_mutation_bytes if policy is not None else MAX_MUTATION_BYTES_PER_RUN),
    )


def _run_turn(state: _AgentState, turn: int) -> dict | None:
    _remaining_seconds(state.deadline)
    _ensure_token_budget_available(state)
    _check_cancel(state.controls.cancel)
    _append_control_messages(state.messages, state.controls.poll)
    _enforce_history_budget(state.messages)
    request_bytes = _encoded_size(
        {"messages": state.messages, "tools": state.tools}, ensure_ascii=False,
    )
    _ensure_request_budget(state, request_bytes)
    response = _call_with_retry(
        state.config,
        state.messages,
        state.tools,
        turn,
        cancel_signal=state.controls.cancel,
        deadline=state.deadline,
    )
    message = _record_response(state, response, request_bytes)
    _check_cancel(state.controls.cancel)
    if not message.tool_calls:
        return _finalize_or_steer(state, message, turn)
    _execute_planned_tools(state, message.tool_calls, turn)
    return None


def _record_response(state: _AgentState, response, request_bytes: int = 0):
    usage = response.usage
    message = response.choices[0].message
    raw = response.model_dump(exclude_none=True)
    assistant_message = raw["choices"][0]["message"]
    if assistant_message.get("content") is None:
        assistant_message["content"] = ""
    response_bytes = _encoded_size(assistant_message, ensure_ascii=False)
    prompt = _estimate_tokens(request_bytes)
    completion = _estimate_tokens(response_bytes)
    if usage is not None:
        prompt = max(prompt, usage.prompt_tokens)
        completion = max(completion, usage.completion_tokens)
        state.prompt_tokens += usage.prompt_tokens
        state.completion_tokens += usage.completion_tokens
        state.cache_hit_tokens = getattr(state, "cache_hit_tokens", 0) + getattr(usage, "cache_hit_tokens", 0)
    # Meter every request, including re-sent history. Byte-derived floors are
    # estimates, not exact token counts, and remain active without provider usage.
    state.budget_tokens = getattr(state, "budget_tokens", 0) + prompt + completion
    state.last_prompt_tokens = prompt
    state.last_request_bytes = request_bytes
    if max(
        state.prompt_tokens + state.completion_tokens, state.budget_tokens
    ) > MAX_TOTAL_TOKENS_PER_RUN:
        raise AgentBudgetExceeded("run token budget exceeded")
    state.messages.append(assistant_message)
    _enforce_history_budget(state.messages)
    return message


def _ensure_token_budget_available(state: _AgentState) -> None:
    metered = max(
        state.prompt_tokens + state.completion_tokens,
        getattr(state, "budget_tokens", 0),
    )
    if metered >= MAX_TOTAL_TOKENS_PER_RUN:
        raise AgentBudgetExceeded("run token budget exhausted")


def _ensure_request_budget(state: _AgentState, request_bytes: int) -> None:
    used = max(
        state.prompt_tokens + state.completion_tokens,
        getattr(state, "budget_tokens", 0),
    )
    growth = max(0, request_bytes - getattr(state, "last_request_bytes", 0))
    prompt = max(
        _estimate_tokens(request_bytes),
        getattr(state, "last_prompt_tokens", 0) + _estimate_tokens(growth),
    )
    reserved = prompt + getattr(state.config, "max_output_tokens", MAX_OUTPUT_TOKENS_PER_REQUEST)
    if reserved > MAX_TOTAL_TOKENS_PER_RUN - used:
        raise AgentBudgetExceeded("run token budget cannot cover another provider request")


def _estimate_tokens(byte_count: int) -> int:
    return (byte_count + ESTIMATED_BYTES_PER_TOKEN - 1) // ESTIMATED_BYTES_PER_TOKEN


def _encoded_size(value: object, *, ensure_ascii: bool = True) -> int:
    encoder = json.JSONEncoder(separators=(",", ":"), ensure_ascii=ensure_ascii)
    # Provider JSON can contain lone surrogates; count their escaped form.
    return sum(
        len(chunk.encode("utf-8", errors="backslashreplace"))
        for chunk in encoder.iterencode(value)
    )


def _enforce_history_budget(messages: list[dict]) -> int:
    size = _encoded_size(messages)
    if size > MAX_PROVIDER_HISTORY_BYTES:
        raise AgentBudgetExceeded("provider conversation history budget exceeded")
    return size


def _finalize_or_steer(state: _AgentState, message, turn: int) -> dict | None:
    if not message.content or not message.content.strip():
        # An empty reply is not final: keep background steering available.
        if state.empty_final_attempts or turn + 1 >= state.config.max_turns:
            raise AgentIncompleteResponse(
                "model returned an empty final response; delegation is incomplete"
            )
        state.empty_final_attempts += 1
        state.messages.append({
            "role": "user",
            "content": (
                "Your last final response was empty. Continue the original task "
                "and provide a non-empty final result, or explain what remains "
                "unfinished. Do not repeat already executed file mutations or "
                "other side-effectful tool calls without checking their effects."
            ),
        })
        _enforce_history_budget(state.messages)
        return None
    updates = _poll_control_messages(state.controls.finalize or state.controls.poll)
    if updates:
        _append_steering_update(state.messages, updates)
        _enforce_history_budget(state.messages)
        return None
    return _build_result(state, message.content, turn)


def _build_result(state: _AgentState, content: str | None, turn: int) -> dict:
    if not content or not content.strip():
        raise AgentIncompleteResponse("model returned an empty final response")
    policy = getattr(state.config, "effective_policy", None)
    total_tokens = state.prompt_tokens + state.completion_tokens
    final_message = content
    notices = filter(
        None,
        (state.mutations.recovery_notice(), state.mutations.warning_notice()),
    )
    final_message = "\n\n".join((*notices, final_message))
    return {
        "final_message": final_message,
        "turns_used": turn + 1,
        "tokens": {
            "prompt": state.prompt_tokens,
            "completion": state.completion_tokens,
            "total": total_tokens,
            **({"cache_hit": state.cache_hit_tokens} if state.cache_hit_tokens > 0 else {}),
        },
        "tool_calls": state.tool_calls,
        "mutation_bytes_reserved": state.mutation_budget.used,
        "bash": state.bash_outcome.payload(),
        "duration_seconds": round(max(0.0, time.time() - state.started), 2),
        "mutations": state.mutations.payload(),
        **({"workspace_evidence": collect_workspace_evidence(state.config, state.mutations.payload())} if policy is not None else {}),
        **({"task_contract": policy.to_dict()} if policy is not None else {}),
    }


def _execute_planned_tools(state: _AgentState, tool_calls, turn: int) -> None:
    _check_cancel(state.controls.cancel)
    _validate_tool_batch(state, tool_calls)
    updates = _poll_control_messages(state.controls.poll)
    if updates:
        _steer_before_tools(state, tool_calls, updates)
        return
    for index, tool_call in enumerate(tool_calls):
        _check_cancel(state.controls.cancel)
        updates = _poll_control_messages(state.controls.poll)
        if updates:
            _steer_before_tools(state, tool_calls[index:], updates)
            return
        _execute_and_record_tool(state, tool_call, turn)


def _steer_before_tools(state: _AgentState, tool_calls, updates: list[str]) -> None:
    _append_skipped_tool_responses(state.messages, tool_calls)
    _append_steering_update(state.messages, updates)
    _enforce_history_budget(state.messages)


def _checkpoint(state: _AgentState, *, pending_effect: dict | None = None) -> None:
    if state.recorder is not None:
        state.recorder.checkpoint(pending_effect=pending_effect)


def _execute_and_record_tool(state: _AgentState, tool_call, turn: int) -> None:
    transaction_id = None
    if state.recorder is not None and tool_call.function.name in {"Write", "Edit", "NotebookEdit", "Bash"}:
        transaction_id = uuid.uuid4().hex
        _checkpoint(state, pending_effect={"id": tool_call.id, "tool": tool_call.function.name,
                                          "transaction_id": transaction_id})
    remaining = _remaining_seconds(state.deadline)
    state.tool_calls += 1
    result = _execute_one_tool(
        state.config,
        tool_call,
        turn,
        execution_lease_fd=state.execution_lease_fd,
        mutation_budget=state.mutation_budget,
        max_bash_timeout=max(1, int(remaining)),
        cancel_signal=state.controls.cancel,
        deadline=state.deadline,
        outcome_reporter=state.mutations.add,
        **({"transaction_id": transaction_id} if transaction_id is not None else {}),
    )
    if tool_call.function.name == "Bash":
        record_bash_result(state.bash_outcome, result, turn)
    state.messages.append(
        {"role": "tool", "tool_call_id": tool_call.id, "content": result}
    )
    _enforce_history_budget(state.messages)
    _checkpoint(state)
    _check_cancel(state.controls.cancel)


def _execute_one_tool(
    config: Config,
    tool_call,
    turn: int,
    *,
    execution_lease_fd: int | None = None,
    mutation_budget: MutationBudget | None = None,
    max_bash_timeout: int | None = None,
    cancel_signal: CancellationSignal | None = None,
    deadline: Deadline | None = None,
    outcome_reporter: Callable[[MutationRecord], None] | None = None,
    transaction_id: str | None = None,
) -> str:
    tool_name = tool_call.function.name
    try:
        args = json.loads(tool_call.function.arguments)
    except json.JSONDecodeError as error:
        return f"ERROR: invalid JSON in tool arguments: {error}"
    if not isinstance(args, dict):
        return "ERROR: tool arguments must be a JSON object"
    logged_name = tool_name if tool_name in config.allowed_tools else "<unknown>"
    logger.info("Turn %d tool_call: %s arg_count=%d", turn, logged_name, len(args))
    kwargs = _tool_execution_options(
        execution_lease_fd, mutation_budget, max_bash_timeout
    )
    try:
        if deadline is not None:
            budget = mutation_budget or MutationBudget()
            return execute_in_subprocess(
                config,
                tool_name,
                args,
                budget,
                max_bash_timeout or max(1, int(_remaining_seconds(deadline))),
                execution_lease_fd,
                cancel_signal,
                deadline,
                outcome_reporter,
                **({"transaction_id": transaction_id} if transaction_id is not None else {}),
            )
        return execute_tool(tool_name, args, config, **kwargs)
    except ResourceBudgetExceeded as exc:
        raise AgentLoopError(str(exc)) from None


def _tool_execution_options(execution_lease_fd, mutation_budget, max_bash_timeout):
    options = {"execution_lease_fd": execution_lease_fd}
    if mutation_budget is not None:
        options["mutation_budget"] = mutation_budget
    if max_bash_timeout is not None:
        options["max_bash_timeout"] = max_bash_timeout
    return options


def _validate_tool_batch(state: _AgentState, tool_calls) -> None:
    planned = len(tool_calls)
    if planned > MAX_TOOL_CALLS_PER_TURN:
        raise AgentLoopError(
            f"tool call batch exceeds {MAX_TOOL_CALLS_PER_TURN} per turn"
        )
    policy_limit = getattr(getattr(state.config, "effective_policy", None), "max_tool_calls", MAX_TOOL_CALLS_PER_RUN)
    if state.tool_calls + planned > policy_limit: raise AgentLoopError(f"tool call budget exceeds {policy_limit} per run")


def _raise_max_turns(state: _AgentState) -> None:
    raise AgentLoopError(f"Agent loop exceeded max_turns ({state.config.max_turns})")


def _poll_control_messages(
    control_poll: Callable[[], list[str]] | None,
) -> list[str]:
    if control_poll is None:
        return []
    try:
        return [message.strip() for message in control_poll() if message.strip()]
    except Exception as error:
        raise AgentLoopError("control channel failed") from error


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
