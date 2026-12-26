"""Finalization, vision tool-attachment, contract verification, and cost/diff assembly."""
from __future__ import annotations

import time
from typing import Any

from .contract_verifier import (
    all_checks_passed,
    build_repair_prompt,
    run_contract_success_checks,
)
from .host_diff import collect_host_diff
from .multimodal import (
    MAX_IMAGES_PER_REQUEST,
    build_image_attachment_message,
    extract_image_marker,
)
from .provider_routing import estimate_run_cost
from .workspace_evidence import collect_workspace_evidence


def append_tool_result_with_vision(state: Any, call_id: str, raw_result: str) -> None:
    """Append a tool message and attach validated workspace images when present."""
    clean_text, marker = extract_image_marker(raw_result)
    state.messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_text})
    if marker is None:
        return
    attached = int(getattr(state, "attached_images", 0))
    if attached >= MAX_IMAGES_PER_REQUEST:
        return
    vision_msg = build_image_attachment_message(state.config, marker["path"])
    if vision_msg is not None:
        state.pending_vision_messages.append(vision_msg)
        state.attached_images = attached + 1


def flush_pending_vision(state: Any) -> None:
    """Emit vision user messages after all tool responses for a turn are recorded."""
    pending = getattr(state, "pending_vision_messages", None)
    if not pending:
        return
    state.messages.extend(pending)
    pending.clear()


def maybe_verify_contract(state: Any, turn: int, remaining_seconds: float) -> bool:
    """Run opt-in contract success_checks; return True if agent should continue repairing."""
    policy = getattr(state.config, "effective_policy", None)
    ver = getattr(policy, "verification", None) if policy is not None else None
    if ver is None or not ver.run_success_checks or not policy.success_checks:
        return False
    results = run_contract_success_checks(
        state.config, policy, remaining_seconds=remaining_seconds,
    )
    state.check_results = results
    if all_checks_passed(results):
        return False
    if state.repair_attempts < ver.max_repair_attempts and turn + 1 < state.config.max_turns:
        state.repair_attempts += 1
        state.messages.append({
            "role": "user",
            "content": build_repair_prompt(results, state.repair_attempts, ver.max_repair_attempts),
        })
        return True
    return False


def build_final_result(state: Any, content: str, turn: int) -> dict[str, Any]:
    """Assemble final delegation payload with cost, host diff, checks, and evidence."""
    policy = getattr(state.config, "effective_policy", None)
    total_tokens = state.prompt_tokens + state.completion_tokens
    notices = filter(
        None,
        (state.mutations.recovery_notice(), state.mutations.warning_notice()),
    )
    final_message = "\n\n".join((*notices, content))
    mutations_payload = state.mutations.payload()
    cost = estimate_run_cost(
        getattr(state.config, "base_url", ""),
        getattr(state.config, "model", ""),
        prompt_tokens=state.prompt_tokens,
        completion_tokens=state.completion_tokens,
        cache_hit_tokens=getattr(state, "cache_hit_tokens", 0),
    )
    host_diff = collect_host_diff(
        state.config.workspace,
        mutations_payload,
        getattr(state.config, "delegation_capability", "coding"),
    )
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
        "mutations": mutations_payload,
        **({"cost": cost} if cost is not None else {}),
        **({"compactions": state.compactions} if getattr(state, "compactions", 0) > 0 else {}),
        **({"workspace_diff": host_diff} if host_diff is not None else {}),
        **({"check_results": state.check_results} if getattr(state, "check_results", None) else {}),
        **({"workspace_evidence": collect_workspace_evidence(state.config, mutations_payload)} if policy is not None else {}),
        **({"task_contract": policy.to_dict()} if policy is not None else {}),
    }
