"""Enhanced Read formatting, atomic MultiEdit with hints, and Grep context/modes."""
from __future__ import annotations

import difflib

from .file_identity import ToolInputError, bounded_integer

MAX_MULTI_EDITS = 64
MAX_GREP_CONTEXT_LINES = 10


def format_read_output(text: str, args: dict) -> str:
    """Slice lines and optionally attach 1-indexed line numbers + range summary."""
    numbered = args.get("numbered", False)
    if not isinstance(numbered, bool):
        raise ToolInputError("'numbered' must be a boolean")
    has_slice = "offset" in args or "limit" in args
    if not has_slice and not numbered:
        return text
    lines = text.splitlines()
    offset = bounded_integer(args.get("offset", 0), "offset", minimum=0) if "offset" in args else 0
    raw_limit = args.get("limit")
    limit = None if raw_limit is None else bounded_integer(raw_limit, "limit", minimum=0)
    end = min(len(lines), offset + limit) if limit is not None else len(lines)
    selected = lines[offset:end]
    if not numbered:
        return "\n".join(selected)
    width = max(4, len(str(max(end, 1))))
    formatted = [f"{idx:>{width}} | {line}" for idx, line in enumerate(selected, start=offset + 1)]
    header = f"[lines {offset + 1}-{end} of {len(lines)}]" if selected else f"[lines 0-0 of {len(lines)}]"
    return header + ("\n" + "\n".join(formatted) if formatted else "")


def find_near_match_hint(text: str, old_string: str) -> str:
    """Suggest likely line numbers when an exact Edit match fails due to whitespace/drift."""
    needle_lines = [line.strip() for line in old_string.splitlines() if line.strip()]
    if not needle_lines:
        return ""
    first = needle_lines[0]
    source_lines = text.splitlines()
    exact_trimmed = [
        idx for idx, line in enumerate(source_lines, start=1)
        if line.strip() == first
    ]
    if exact_trimmed:
        shown = ", ".join(str(num) for num in exact_trimmed[:5])
        return f" Hint: trimmed first line matched at line(s) {shown}; re-read with numbered=true and match exact indentation."
    best_ratio, best_line = 0.0, 0
    for idx, line in enumerate(source_lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        ratio = difflib.SequenceMatcher(None, first, stripped).ratio()
        if ratio > best_ratio:
            best_ratio, best_line = ratio, idx
    if best_ratio >= 0.65 and best_line:
        return f" Hint: closest match near line {best_line} (re-read with numbered=true)."
    return ""


def _parse_one_edit(item: object, index: int) -> tuple[str, str, bool]:
    if not isinstance(item, dict):
        raise ToolInputError(f"edits[{index}] must be an object")
    old = item.get("old_string", "")
    new = item.get("new_string", "")
    replace_all = item.get("replace_all", False)
    if not isinstance(old, str) or old == "":
        raise ToolInputError(f"edits[{index}] requires non-empty 'old_string'")
    if not isinstance(new, str):
        raise ToolInputError(f"edits[{index}] 'new_string' must be a string")
    if not isinstance(replace_all, bool):
        raise ToolInputError(f"edits[{index}] 'replace_all' must be a boolean")
    return old, new, replace_all


def apply_single_replacement(
    text: str, old: str, new: str, replace_all: bool, path: str, max_write_bytes: int,
) -> tuple[str, int]:
    count = text.count(old)
    if count == 0:
        raise ToolInputError(f"old_string not found in {path}.{find_near_match_hint(text, old)}")
    if count > 1 and not replace_all:
        raise ToolInputError(
            f"old_string appears {count} times in {path}. "
            "Use replace_all=true or provide more context to make it unique."
        )
    replacements = count if replace_all else 1
    new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    if len(new_text.encode("utf-8", errors="replace")) > max_write_bytes:
        raise ToolInputError(f"edited content exceeds {max_write_bytes} bytes")
    return new_text, replacements


def apply_multi_edit(
    text: str, raw_edits: object, path: str, max_write_bytes: int,
) -> tuple[str, int]:
    if not isinstance(raw_edits, list) or not 1 <= len(raw_edits) <= MAX_MULTI_EDITS:
        raise ToolInputError(f"'edits' must be a list of 1 to {MAX_MULTI_EDITS} edit objects")
    current = text
    total_replacements = 0
    for idx, item in enumerate(raw_edits):
        old, new, replace_all = _parse_one_edit(item, idx)
        current, count = apply_single_replacement(current, old, new, replace_all, path, max_write_bytes)
        total_replacements += count
    return current, total_replacements


def parse_grep_options(args: dict) -> tuple[bool, int, bool]:
    ignore_case = args.get("ignore_case", False)
    if not isinstance(ignore_case, bool):
        raise ToolInputError("'ignore_case' must be a boolean")
    files_only = args.get("files_only", False)
    if not isinstance(files_only, bool):
        raise ToolInputError("'files_only' must be a boolean")
    context_lines = bounded_integer(
        args.get("context_lines", 0), "context_lines", minimum=0, maximum=MAX_GREP_CONTEXT_LINES,
    )
    return ignore_case, context_lines, files_only


def _clip_line(line: str, max_chars: int) -> str:
    return line[:max_chars] + "... [line truncated]" if len(line) > max_chars else line


def grep_lines_enhanced(
    rel_path: str,
    lines: list[str],
    regex,
    limit: int,
    max_line_chars: int,
    *,
    context_lines: int = 0,
    files_only: bool = False,
) -> list[str]:
    matched_indices = [idx for idx, line in enumerate(lines) if regex.search(line)]
    if not matched_indices:
        return []
    if files_only:
        return [f"{rel_path}: {len(matched_indices)} match(es)"]
    selected = matched_indices[:limit]
    if context_lines <= 0:
        return [
            f"{rel_path}:{idx + 1}: {_clip_line(lines[idx], max_line_chars)}"
            for idx in selected
        ]
    matched_set = set(selected)
    emitted: list[str] = []
    seen_lines: set[int] = set()
    for idx in selected:
        start = max(0, idx - context_lines)
        end = min(len(lines), idx + context_lines + 1)
        if seen_lines and start > max(seen_lines) + 1:
            emitted.append("--")
        for cur in range(start, end):
            if cur in seen_lines:
                continue
            seen_lines.add(cur)
            sep = ":" if cur in matched_set else "-"
            emitted.append(f"{rel_path}{sep}{cur + 1}{sep} {_clip_line(lines[cur], max_line_chars)}")
    return emitted
