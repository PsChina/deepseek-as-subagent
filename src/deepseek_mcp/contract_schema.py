"""Strict MCP input models for the public Task Contract schema."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .resource_budget import MAX_MUTATION_BYTES_PER_RUN, MAX_TOOL_CALLS_PER_RUN
from .task_contract import (
    DEFAULT_DENY_PATHS,
    MAX_LIST_ITEMS,
    MAX_PATH_PATTERN_CHARS,
    MAX_TEXT_CHARS,
)

PathPattern = Annotated[str, Field(min_length=1, max_length=MAX_PATH_PATTERN_CHARS)]
ContractText = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
ContractTool = Literal["Read", "Write", "Edit", "Glob", "Grep", "NotebookEdit"]


class _StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContractPermissionsInput(_StrictInput):
    tools: list[ContractTool] | None = Field(
        default=None, max_length=6,
        description="Optional tool subset. Bash is intentionally unavailable in contract-bound runs.",
    )
    read_paths: list[PathPattern] = Field(
        default_factory=lambda: ["**/*"], max_length=MAX_LIST_ITEMS,
        description="Workspace-relative paths the agent may read.",
    )
    write_paths: list[PathPattern] = Field(
        default_factory=list, max_length=MAX_LIST_ITEMS,
        description="Workspace-relative paths the agent may create or modify.",
    )
    deny_paths: list[PathPattern] = Field(
        default_factory=list, max_length=MAX_LIST_ITEMS - len(DEFAULT_DENY_PATHS),
        description="Additional deny patterns. Built-in credential denies cannot be removed.",
    )


class ContractConstraintsInput(_StrictInput):
    must_not_change: list[ContractText] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)
    success_checks: list[ContractText] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)
    expected_outputs: list[ContractText] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)


class ContractLimitsInput(_StrictInput):
    max_tool_calls: int = Field(
        default=MAX_TOOL_CALLS_PER_RUN, ge=1, le=MAX_TOOL_CALLS_PER_RUN
    )
    max_mutation_bytes: int = Field(
        default=MAX_MUTATION_BYTES_PER_RUN, ge=1, le=MAX_MUTATION_BYTES_PER_RUN
    )


class ContractVerificationInput(_StrictInput):
    run_success_checks: bool = Field(
        default=False,
        description="Execute declared success_checks on the host after the agent finishes.",
    )
    sandbox: Literal["auto", "sandbox_exec", "bwrap", "docker", "trusted_host"] = Field(
        default="auto",
        description="Sandbox backend used by the host to execute success_checks.",
    )
    timeout_seconds: int = Field(default=60, ge=1, le=300)
    max_repair_attempts: int = Field(
        default=0, ge=0, le=3,
        description="Optional auto-repair rounds fed back to the agent when checks fail.",
    )


class TaskContractInput(_StrictInput):
    version: Literal[1] = Field(default=1, description="Task Contract schema version.")
    intent: Literal["implement", "readonly_scan", "audit", "review"] = Field(
        default="implement", description="The intended class of work."
    )
    permissions: ContractPermissionsInput = Field(default_factory=ContractPermissionsInput)
    constraints: ContractConstraintsInput = Field(default_factory=ContractConstraintsInput)
    limits: ContractLimitsInput = Field(default_factory=ContractLimitsInput)
    verification: ContractVerificationInput | None = Field(default=None)

    @field_validator("version", mode="before")
    @classmethod
    def _require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("version must be an integer")
        return value


def contract_payload(contract: TaskContractInput | dict) -> dict:
    """Convert validated MCP input to the strict runtime parser's plain mapping."""
    if isinstance(contract, dict):
        contract = TaskContractInput.model_validate(contract)
    if not isinstance(contract, TaskContractInput):
        raise TypeError("contract must be a TaskContractInput object")
    return contract.model_dump(exclude_unset=True, exclude_none=True)
