"""OpenAI-compatible tool schemas kept separate from tool execution logic."""
from __future__ import annotations

from .bash_tool import DEFAULT_BASH_TIMEOUT, MAX_BASH_TIMEOUT

_TRUSTED_HOST_BASH = (
    "Run a bounded shell command on the trusted host in the workspace. "
    "The server freezes this backend before the task starts."
)

TOOL_SCHEMAS = {
    "Read": {
        "name": "Read",
        "description": (
            "Read a bounded UTF-8 text file or workspace image (PNG/JPEG/GIF/WebP). "
            "Pass numbered=true to include 1-indexed line numbers and total line counts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path within workspace."},
                "offset": {"type": "integer", "description": "Starting line, 0-indexed."},
                "limit": {"type": "integer", "description": "Number of lines to read."},
                "numbered": {"type": "boolean", "description": "Prefix lines with 1-indexed line numbers."},
            },
            "required": ["path"],
        },
    },
    "Write": {
        "name": "Write",
        "description": (
            "Create a new bounded UTF-8 file inside the workspace. "
            "Use Edit for an existing file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path within workspace."},
                "content": {"type": "string", "description": "Full file content."},
            },
            "required": ["path", "content"],
        },
    },
    "Edit": {
        "name": "Edit",
        "description": (
            "Atomically replace exact text in a bounded workspace file. "
            "Pass old_string/new_string for one edit, or edits=[{old_string, new_string, replace_all?}, ...] "
            "to apply multiple edits in one atomic commit."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string", "description": "Exact text to find (single edit)."},
                "new_string": {"type": "string", "description": "Replacement text (single edit)."},
                "replace_all": {"type": "boolean", "description": "Replace every match."},
                "edits": {
                    "type": "array",
                    "description": "Atomic batch of edits applied sequentially to this file.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old_string", "new_string"],
                    },
                },
            },
            "required": ["path"],
        },
    },
    "Bash": {
        "name": "Bash",
        "description": (
            "Run a bounded shell command on the trusted host in the workspace. "
            f"Timeout defaults to {DEFAULT_BASH_TIMEOUT}s and is capped at {MAX_BASH_TIMEOUT}s."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command."},
                "timeout": {"type": "integer", "description": "Timeout in seconds."},
            },
            "required": ["command"],
        },
    },
    "Glob": {
        "name": "Glob",
        "description": (
            "Find bounded workspace matches; external symlinks are hidden. "
            "'**' skips hidden, build, node_modules and __pycache__ directories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern."},
                "path": {"type": "string", "description": "Optional base directory."},
            },
            "required": ["pattern"],
        },
    },
    "Grep": {
        "name": "Grep",
        "description": (
            "Search bounded workspace text files with a safe RE2 expression. "
            "'**' skips hidden, build, node_modules and __pycache__ directories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "RE2 expression; look-around/backreferences are unsupported.",
                },
                "path": {"type": "string", "description": "Optional base directory."},
                "glob": {"type": "string", "description": "File glob filter."},
                "max_matches": {"type": "integer", "description": "Result limit."},
                "ignore_case": {"type": "boolean", "description": "Case-insensitive regex search."},
                "context_lines": {"type": "integer", "description": "Surrounding context lines (0-10)."},
                "files_only": {"type": "boolean", "description": "List matching file paths and counts only."},
            },
            "required": ["pattern"],
        },
    },
    "NotebookEdit": {
        "name": "NotebookEdit",
        "description": (
            "Edit a bounded Jupyter notebook cell-by-cell. Insert adds a new "
            "cell immediately after the target anchor, or appends when no valid "
            "anchor is supplied."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Notebook workspace path."},
                "edit_mode": {
                    "type": "string",
                    "enum": ["replace", "insert", "delete"],
                },
                "cell_id": {
                    "type": "string",
                    "description": "Stable target anchor; insert places the new cell after it.",
                },
                "cell_index": {
                    "type": "integer",
                    "description": "0-indexed target anchor; insert places the new cell after it.",
                },
                "new_source": {"type": "string", "description": "Replacement or new source."},
                "cell_type": {
                    "type": "string",
                    "enum": ["code", "markdown"],
                },
            },
            "required": ["path", "edit_mode"],
        },
    },
}


def build_tool_schemas(allowed: list[str]) -> list[dict]:
    """Return schemas in configured order, silently excluding unknown names."""
    return [
        {"type": "function", "function": TOOL_SCHEMAS[name]}
        for name in allowed
        if name in TOOL_SCHEMAS
    ]
