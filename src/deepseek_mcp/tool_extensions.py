"""Register every optional MCP tool group beyond the legacy delegation API."""
from __future__ import annotations

from .contract_api import register_contract_tools
from .session_api import register_session_tools


def register_extension_tools(mcp, delegate, start, coding_profile, readonly_profile, coding_annotations, readonly_annotations) -> None:
    register_contract_tools(
        mcp, delegate, start, coding_profile, readonly_profile, coding_annotations, readonly_annotations
    )
    register_session_tools(mcp, delegate, coding_profile, readonly_profile, coding_annotations, readonly_annotations)
