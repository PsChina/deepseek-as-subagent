"""Workspace-confined multimodal image loading for vision-capable models."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from . import file_io, windows_file_io
from .file_identity import ToolInputError, WorkspaceFileNotFound, validate_readable_file
from .policy_enforcement import bind_file_policy
from .safety import SandboxViolation
from .workspace_guard import bind_workspace_identity

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGES_PER_REQUEST = 4
IMAGE_MARKER_PREFIX = "__DEEPSEEK_IMAGE_REF__:"


def is_image_path(label: str) -> bool:
    return Path(label).suffix.lower() in IMAGE_EXTENSIONS


def detect_image_mime(data: bytes) -> str | None:
    """Validate actual image magic headers rather than trusting filename suffixes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _read_posix_bytes(root: Path, relative: Path, max_bytes: int) -> bytes:
    parent = file_io._open_posix_parent(root, relative, create=False)
    descriptor = -1
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(relative.name, flags, dir_fd=parent)
        except FileNotFoundError:
            raise WorkspaceFileNotFound("file not found") from None
        initial = os.fstat(descriptor)
        validate_readable_file(initial)
        if initial.st_size > max_bytes:
            raise ToolInputError(f"image exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(descriptor, min(262_144, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ToolInputError(f"image exceeds {max_bytes} bytes")
        final = os.fstat(descriptor)
        validate_readable_file(final, previous=initial)
        if len(data) != initial.st_size:
            raise ToolInputError("image changed while reading")
        return data
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent)


def read_workspace_image(
    workspace: Path,
    label: str,
    *,
    require_canonical: bool = False,
) -> tuple[str, str, bytes]:
    """Read and validate a workspace image under active workspace/contract policies."""
    root, relative = file_io._location(workspace, label, require_canonical=require_canonical)
    if os.name == "nt":
        try:
            data, _info = windows_file_io.read_regular(
                root / relative, max_bytes=MAX_IMAGE_BYTES,
            )
        except FileNotFoundError:
            raise WorkspaceFileNotFound("file not found") from None
        except windows_file_io.WindowsPathError as exc:
            raise SandboxViolation(str(exc)) from None
    else:
        data = _read_posix_bytes(root, relative, MAX_IMAGE_BYTES)
    mime = detect_image_mime(data)
    if mime is None:
        raise ToolInputError("file is not a valid PNG, JPEG, GIF, or WebP image")
    return relative.as_posix(), mime, data


def encode_image_block(mime: str, data: bytes) -> dict:
    encoded = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}


def format_image_tool_marker(relative_path: str, mime: str, size_bytes: int) -> str:
    payload = json.dumps(
        {"path": relative_path, "mime": mime, "bytes": size_bytes},
        separators=(",", ":"), ensure_ascii=True,
    )
    return (
        f"OK: loaded workspace image {relative_path} ({mime}, {size_bytes} bytes); "
        f"attached for visual inspection.\n{IMAGE_MARKER_PREFIX}{payload}"
    )


def extract_image_marker(tool_output: str) -> tuple[str, dict | None]:
    idx = tool_output.rfind(f"\n{IMAGE_MARKER_PREFIX}")
    if idx < 0:
        return tool_output, None
    raw = tool_output[idx + 1 + len(IMAGE_MARKER_PREFIX):].strip()
    try:
        parsed = json.loads(raw)
    except (ValueError, json.JSONDecodeError):
        return tool_output, None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("path"), str):
        return tool_output, None
    return tool_output[:idx], parsed


def build_image_attachment_message(config, relative_path: str) -> dict | None:
    """Re-verify policy on the parent process and build a vision user message."""
    policy = getattr(config, "effective_policy", None)
    identity = getattr(config, "expected_workspace_identity", None)
    try:
        with bind_workspace_identity(identity), bind_file_policy(policy, "Read"):
            canonical, mime, data = read_workspace_image(
                config.workspace, relative_path, require_canonical=True,
            )
    except (OSError, RuntimeError, SandboxViolation, ToolInputError, WorkspaceFileNotFound):
        return None
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"[Attached workspace image from Read: {canonical}]"},
            encode_image_block(mime, data),
        ],
    }


def build_initial_user_content(task: str, images: list[str] | None, config) -> str | list[dict]:
    """Return plain text when no images are supplied, or validated multimodal parts."""
    if not images:
        return task
    if not isinstance(images, list) or len(images) > MAX_IMAGES_PER_REQUEST:
        raise ValueError(f"images must be a list of at most {MAX_IMAGES_PER_REQUEST} workspace paths")
    parts: list[dict] = [{"type": "text", "text": task}]
    policy = getattr(config, "effective_policy", None)
    identity = getattr(config, "expected_workspace_identity", None)
    with bind_workspace_identity(identity), bind_file_policy(policy, "Read"):
        for item in images:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("each image path must be a non-empty workspace-relative string")
            try:
                canonical, mime, data = read_workspace_image(config.workspace, item.strip())
            except (OSError, SandboxViolation, ToolInputError, WorkspaceFileNotFound) as exc:
                raise ValueError(f"invalid image '{item}': {exc}") from None
            parts.append({"type": "text", "text": f"[Attached image: {canonical}]"})
            parts.append(encode_image_block(mime, data))
    return parts
