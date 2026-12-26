"""Register every optional MCP tool group beyond the legacy delegation API."""
from __future__ import annotations

from .contract_api import register_contract_tools
from .session_api import register_session_tools
from .worktree_api import register_worktree_tools


def register_extension_tools(
    mcp, delegate, start, coding_profile, readonly_profile, coding_annotations, readonly_annotations,
    *, delegate_with_config=None, prepare_sync_request=None, load_config=None,
    job_manager=None, origin_ctx=None, make_origin=None,
) -> None:
    register_contract_tools(
        mcp, delegate, start, coding_profile, readonly_profile, coding_annotations, readonly_annotations
    )
    register_session_tools(mcp, delegate, coding_profile, readonly_profile, coding_annotations, readonly_annotations)
    if delegate_with_config is not None:
        register_worktree_tools(
            mcp, delegate_with_config, prepare_sync_request, load_config, job_manager,
            origin_ctx, make_origin, coding_profile, coding_annotations,
        )
