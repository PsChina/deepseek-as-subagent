"""MCP entrypoints for isolated Git worktree delegations and management."""
from __future__ import annotations

import json
from dataclasses import replace

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from . import worktree_manager
from .model_selection import ModelChoice
from .transaction_recovery import TransactionRecoveryError, load_recovery_config

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
)
_DESTRUCTIVE_LOCAL = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False,
)


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _rebind_workspace(config, worktree_path):
    return replace(config, workspace=worktree_path, expected_workspace_identity=None)


async def _run_sync_worktree(
    delegate_with_config, prepare_sync_request, origin_ctx, make_origin, coding_profile,
    task: str, context: str, model: ModelChoice, base_ref: str, keep_worktree: bool,
    conversation_id: str, label: str, images: list[str] | None, ctx: Context | None,
) -> str:
    try:
        config, full_task = prepare_sync_request(task, context, coding_profile, model)
        info = worktree_manager.create_worktree(config.workspace, base_ref=base_ref)
        wt_config = _rebind_workspace(config, info.path)
    except Exception as exc:
        return f"ERROR: worktree delegation failed: {exc}"
    token = origin_ctx.set(make_origin(conversation_id, label or info.branch, ctx, model_choice=model)) if origin_ctx.get() is None else None
    try:
        output = await delegate_with_config(full_task, wt_config, len(task), ctx, images=images, worktree_info=info)
    finally:
        if token is not None:
            origin_ctx.reset(token)
    if not keep_worktree:
        try:
            worktree_manager.remove_worktree(info.repo_root, info.worktree_id, delete_branch=False, force=True)
        except worktree_manager.WorktreeError:
            pass
    return output


def _start_bg_worktree(
    load_config, job_manager, origin_ctx, make_origin, coding_profile,
    task: str, context: str, model: ModelChoice, base_ref: str,
    conversation_id: str, label: str, images: list[str] | None, ctx: Context | None,
) -> str:
    try:
        config = load_config(coding_profile, model)
        info = worktree_manager.create_worktree(config.workspace, base_ref=base_ref)
        wt_config = _rebind_workspace(config, info.path)
    except Exception as exc:
        return _json({"ok": False, "error": str(exc)})
    token = origin_ctx.set(make_origin(conversation_id, label or info.branch, ctx, model_choice=model)) if origin_ctx.get() is None else None
    try:
        payload = job_manager.start(task, context, wt_config, images=images, worktree_info=info)
    except Exception as exc:
        try:
            worktree_manager.remove_worktree(info.repo_root, info.worktree_id, delete_branch=True, force=True)
        except worktree_manager.WorktreeError:
            pass
        return _json({"ok": False, "error": str(exc)})
    finally:
        if token is not None:
            origin_ctx.reset(token)
    return _json({"ok": True, **payload, "worktree": info.to_dict()})


def _list_worktrees() -> str:
    try:
        workspace = load_recovery_config().workspace
        items = worktree_manager.list_worktrees(workspace)
    except (RuntimeError, TransactionRecoveryError, worktree_manager.WorktreeError) as exc:
        return _json({"ok": False, "error": str(exc)})
    return _json({"ok": True, "count": len(items), "worktrees": items})


def _remove_worktree(
    worktree_id: str, delete_branch: bool, force: bool, lock_directory=None,
) -> str:
    try:
        workspace = load_recovery_config().workspace
        result = worktree_manager.remove_worktree(
            workspace, worktree_id, delete_branch=delete_branch, force=force,
            lock_directory=lock_directory,
        )
    except (RuntimeError, TransactionRecoveryError, worktree_manager.WorktreeError) as exc:
        return _json({"ok": False, "error": str(exc)})
    return _json({"ok": True, **result})


def register_worktree_tools(
    mcp, delegate_with_config, prepare_sync_request, load_config, job_manager,
    origin_ctx, make_origin, coding_profile, coding_annotations,
) -> None:
    @mcp.tool(annotations=coding_annotations)
    async def delegate_to_deepseek_in_worktree(
        task: str, context: str = "", model: ModelChoice = "flash", base_ref: str = "HEAD",
        keep_worktree: bool = True, conversation_id: str = "", label: str = "",
        images: list[str] | None = None, ctx: Context | None = None,
    ) -> str:
        """Run coding delegation inside an isolated Git worktree (enables parallel tasks)."""
        return await _run_sync_worktree(
            delegate_with_config, prepare_sync_request, origin_ctx, make_origin, coding_profile,
            task, context, model, base_ref, keep_worktree, conversation_id, label, images, ctx,
        )

    @mcp.tool(annotations=coding_annotations)
    def start_deepseek_in_worktree(
        task: str, context: str = "", model: ModelChoice = "flash", base_ref: str = "HEAD",
        conversation_id: str = "", label: str = "", images: list[str] | None = None,
        ctx: Context | None = None,
    ) -> str:
        """Start a parallel background coding job in an isolated Git worktree."""
        return _start_bg_worktree(
            load_config, job_manager, origin_ctx, make_origin, coding_profile,
            task, context, model, base_ref, conversation_id, label, images, ctx,
        )

    @mcp.tool(annotations=_READ_ONLY)
    def list_deepseek_worktrees() -> str:
        """List managed DeepSeek Git worktrees, branches, and diff summaries for this repo."""
        return _list_worktrees()

    @mcp.tool(annotations=_DESTRUCTIVE_LOCAL)
    def remove_deepseek_worktree(worktree_id: str, delete_branch: bool = False, force: bool = False) -> str:
        """Remove a managed DeepSeek Git worktree (and optionally delete its branch)."""
        return _remove_worktree(
            worktree_id, delete_branch, force, getattr(job_manager, "_lock_directory", None),
        )
