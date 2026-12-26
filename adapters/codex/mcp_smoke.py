#!/usr/bin/env python3
"""Exercise the installed server through real MCP stdio protocol calls."""

from __future__ import annotations

import argparse
import asyncio
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "ping",
    "delegate_to_deepseek",
    "delegate_to_deepseek_readonly",
    "start_deepseek",
    "start_deepseek_readonly",
    "get_deepseek_status",
    "send_deepseek_message",
    "cancel_deepseek",
    "get_deepseek_result",
    "get_deepseek_recovery",
    "acknowledge_deepseek_mutations",
    "list_deepseek_sessions",
    "get_deepseek_session",
    "resume_deepseek",
    "resume_deepseek_readonly",
    "delete_deepseek_sessions",
    "reconcile_deepseek_session",
    "delegate_to_deepseek_with_contract",
    "delegate_to_deepseek_readonly_with_contract",
    "start_deepseek_with_contract",
    "start_deepseek_readonly_with_contract",
    "delegate_to_deepseek_in_worktree",
    "start_deepseek_in_worktree",
    "list_deepseek_worktrees",
    "remove_deepseek_worktree",
}


def _task_context_schema(schema: dict) -> bool:
    properties = schema.get("properties", {})
    return (
        schema.get("type") == "object"
        and schema.get("required") == ["task"]
        and properties.get("task", {}).get("type") == "string"
        and properties.get("context", {}).get("type") == "string"
        and properties.get("context", {}).get("default") == ""
        and "additionalProperties" not in schema
    )


def _check_legacy_schemas(tools: dict) -> None:
    ping = tools["ping"].inputSchema
    if ping.get("type") != "object" or ping.get("properties") != {}:
        raise RuntimeError("ping input schema is not backward compatible")
    if ping.get("required") not in (None, []):
        raise RuntimeError("ping unexpectedly requires arguments")
    if not _task_context_schema(tools["delegate_to_deepseek"].inputSchema):
        raise RuntimeError("delegate_to_deepseek schema is not backward compatible")
    readonly = tools["delegate_to_deepseek_readonly"].inputSchema
    if not _task_context_schema(readonly):
        raise RuntimeError("readonly delegation schema is not compatible")


async def smoke(command: Path) -> None:
    parameters = StdioServerParameters(command=str(command))
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            initialized = await session.initialize()
            if not initialized.serverInfo.name:
                raise RuntimeError("MCP initialize returned no server name")
            instructions = initialized.instructions or ""
            required = (
                "delegate_to_deepseek",
                "delegate_to_deepseek_readonly",
                "get_deepseek_recovery",
                "acknowledge_deepseek_mutations",
                "verify delegated output",
            )
            if any(fragment not in instructions for fragment in required):
                raise RuntimeError("MCP initialize returned incomplete host instructions")

            listed = await session.list_tools()
            tools = {tool.name: tool for tool in listed.tools}
            names = set(tools)
            if names != EXPECTED_TOOLS:
                raise RuntimeError(
                    f"unexpected MCP tools: missing={EXPECTED_TOOLS - names}, "
                    f"extra={names - EXPECTED_TOOLS}"
                )
            if any(tool.annotations is None for tool in listed.tools):
                raise RuntimeError("one or more MCP tools are missing annotations")
            _check_legacy_schemas(tools)

            result = await session.call_tool(
                "ping", {}, read_timeout_seconds=timedelta(seconds=10)
            )
            text = "\n".join(
                block.text for block in result.content if hasattr(block, "text")
            )
            if result.isError or "pong from deepseek-mcp" not in text:
                raise RuntimeError(f"ping failed: {text}")


def _sibling_hint(command: Path) -> str:
    """Name the real entries beside a missing command so an extension mismatch is obvious.

    Deliberately does not resolve the path itself: silently accepting a
    near-miss would hide the installer defect instead of reporting it.
    """
    parent = command.parent
    try:
        entries = list(parent.iterdir()) if parent.is_dir() else []
    except OSError:
        return ""
    found = sorted(
        entry.name for entry in entries
        if entry.name.startswith(command.name) and entry.is_file()
    )
    return f"; {parent} contains: {', '.join(found)}" if found else ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", type=Path)
    args = parser.parse_args()
    if not args.command.is_file():
        parser.error(
            f"MCP command does not exist: {args.command}{_sibling_hint(args.command)}"
        )
    asyncio.run(asyncio.wait_for(smoke(args.command), timeout=20))
    print("       MCP initialize/list_tools/ping OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
