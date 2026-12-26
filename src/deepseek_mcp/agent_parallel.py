"""Bounded parallel execution for contiguous read-only tool calls."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from typing import Callable

from .provider_retry import AgentLoopCancelled

READONLY_PARALLEL_TOOLS = frozenset({"Read", "Glob", "Grep"})
MAX_PARALLEL_READONLY_TOOLS = 4


def readonly_chunk_end(tool_calls, start: int) -> int:
    """Return the exclusive end index of up to four contiguous read-only calls."""
    end = start
    limit = min(len(tool_calls), start + MAX_PARALLEL_READONLY_TOOLS)
    while end < limit and tool_calls[end].function.name in READONLY_PARALLEL_TOOLS:
        end += 1
    return end


def _collect_results(futures: list[Future[str]]) -> list[str]:
    """Wait for every in-flight worker so subprocesses never leak on failure."""
    wait_futures(futures)
    results: list[str] = []
    first_cancel: BaseException | None = None
    first_error: BaseException | None = None
    for future in futures:
        error = future.exception()
        if isinstance(error, AgentLoopCancelled):
            first_cancel = first_cancel or error
        elif error is not None:
            first_error = first_error or error
        else:
            results.append(future.result())
    if first_cancel is not None:
        raise first_cancel
    if first_error is not None:
        raise first_error
    return results


def execute_readonly_chunk(
    batch,
    turn: int,
    config,
    *,
    execute_one: Callable[..., str],
    execution_lease_fd: int | None,
    mutation_budget,
    max_bash_timeout: int,
    cancel_signal,
    deadline,
    outcome_reporter,
) -> list[str]:
    """Run a contiguous read-only tool batch concurrently and return ordered outputs."""
    with ThreadPoolExecutor(max_workers=len(batch), thread_name_prefix="deepseek-ro") as pool:
        futures = [
            pool.submit(
                execute_one,
                config,
                call,
                turn,
                execution_lease_fd=execution_lease_fd,
                mutation_budget=mutation_budget,
                max_bash_timeout=max_bash_timeout,
                cancel_signal=cancel_signal,
                deadline=deadline,
                outcome_reporter=outcome_reporter,
            )
            for call in batch
        ]
        return _collect_results(futures)
