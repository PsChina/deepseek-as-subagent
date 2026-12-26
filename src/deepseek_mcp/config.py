"""Load ``~/.deepseek-mcp/config.json`` with safe production defaults."""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .child_runtime import ChildRuntimeError, runtime_is_within_workspace
from .policy_engine import EffectivePolicy
from . import windows_file_io
from .safety import is_unsafe_workspace_root
from .workspace_guard import configure_workspace_identity
from .provider_settings import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    is_deepseek_endpoint as _is_deepseek_endpoint,
    is_http_endpoint as _is_http_endpoint,
    is_loopback_endpoint as _is_loopback_endpoint,
    parse_base_url as _parse_base_url,
    validate_base_url as _validate_base_url,
    validate_max_output_tokens as _validate_max_output_tokens,
    validate_max_total_tokens as _validate_max_total_tokens,
    validate_url_authority as _validate_url_authority,
)
from .provider_routing import (
    SlotProviderConfig,
    load_slot_override as _load_slot_override,
    validate_bash_sandbox as _validate_bash_sandbox,
    validate_sandbox_docker_image as _validate_sandbox_docker_image,
    validate_slot_credential_storage as _validate_slot_credential_storage,
    validate_stream_flag as _validate_stream_flag,
)
CONFIG_PATH = Path.home() / ".deepseek-mcp" / "config.json"
MAX_CONFIG_BYTES = 1024 * 1024
DEFAULT_FLASH_MODEL = "deepseek-flash"
DEFAULT_PRO_MODEL = "deepseek-v4-pro"
DEFAULT_REASONING_EFFORT = "high"
PROVIDER_DEFAULT_REASONING_EFFORT = "provider-default"
REASONING_EFFORT_OPTIONS = (
    PROVIDER_DEFAULT_REASONING_EFFORT, "none", "low", "high", "max"
)
# Kept as the active-model default for internal/backward-compatible Config construction.
DEFAULT_MODEL = DEFAULT_FLASH_MODEL
DEFAULT_MAX_TURNS = 50
MAX_TURNS = 100
DEFAULT_MAX_RUN_SECONDS = 5 * 60 * 60
HARD_MAX_RUN_SECONDS = 48 * 60 * 60
DEFAULT_ALLOWED_TOOLS = ["Read", "Write", "Edit", "Bash", "Glob", "Grep", "NotebookEdit"]
KNOWN_TOOLS = frozenset(DEFAULT_ALLOWED_TOOLS)
MUTATION_TOOLS = frozenset({"Write", "Edit", "NotebookEdit"})
CONFIG_KEYS = frozenset({
    "api_key", "workspace",
    "model",  # legacy single-model config; accepted for upgrade compatibility
    "flash", "pro", "flash_reasoning_effort", "pro_reasoning_effort",
    "flash_base_url", "pro_base_url", "flash_api_key_env", "pro_api_key_env",
    "flash_api_key", "pro_api_key", "stream", "bash_sandbox", "sandbox_docker_image",
    "_reasoning_effort_options",  # installer hint only; ignored by runtime
    "max_turns", "max_output_tokens", "max_total_tokens", "max_run_seconds",
    "allowed_tools", "base_url",
})
logger = logging.getLogger(__name__)

def _validate_private_directory(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RuntimeError(f"Cannot inspect config directory {path}: {exc}") from exc
    if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
        raise RuntimeError(f"Config directory must be a real directory: {path}")
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise RuntimeError(
            f"Config directory must be owned by the current user with mode 0700: {path}"
        )


def _validate_private_file(descriptor: int) -> None:
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"Config must be a regular file: {CONFIG_PATH}")
    if os.name != "posix":
        return
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise RuntimeError(
            f"Config must be owned by the current user and private; "
            f"run: chmod 700 {CONFIG_PATH.parent} && chmod 600 {CONFIG_PATH}"
        )


def _read_config_text() -> str:
    if os.name == "nt":
        try:
            payload, _info = windows_file_io.read_regular(
                CONFIG_PATH, max_bytes=MAX_CONFIG_BYTES
            )
            return payload.decode("utf-8")
        except FileNotFoundError:
            raise
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"Config must be UTF-8: {CONFIG_PATH}") from exc
        except (OSError, windows_file_io.WindowsPathError) as exc:
            raise RuntimeError(f"Cannot safely read {CONFIG_PATH}: {exc}") from exc
    _validate_private_directory(CONFIG_PATH.parent)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(CONFIG_PATH, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RuntimeError(f"Cannot safely open {CONFIG_PATH}: {exc}") from exc
    try:
        _validate_private_file(descriptor)
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read(MAX_CONFIG_BYTES + 1)
        if len(payload) > MAX_CONFIG_BYTES:
            raise RuntimeError(f"Config is too large: {CONFIG_PATH}")
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"Config must be UTF-8: {CONFIG_PATH}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


class _DuplicateConfigKey(ValueError):
    pass


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for name, value in pairs:
        if name in result:
            raise _DuplicateConfigKey
        result[name] = value
    return result


def _load_data() -> dict:
    try:
        text = _read_config_text()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text, object_pairs_hook=_strict_json_object)
    except _DuplicateConfigKey:
        raise RuntimeError(f"Duplicate key in {CONFIG_PATH}") from None
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid JSON in {CONFIG_PATH} "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Top-level of {CONFIG_PATH} must be a JSON object")
    if not set(data).issubset(CONFIG_KEYS):
        raise RuntimeError(f"Unsupported key in {CONFIG_PATH}")
    return data


def _validate_credential_storage(data: dict) -> None:
    _validate_slot_credential_storage(data)
    configured = data.get("api_key", "")
    if (
        os.name == "nt"
        and isinstance(configured, str)
        and configured.strip()
        and configured.strip() != "PASTE_YOUR_DEEPSEEK_KEY_HERE"
    ):
        raise RuntimeError(
            "Windows config files cannot store API keys safely; remove api_key "
            "from config.json and set OPENAI_API_KEY or DEEPSEEK_API_KEY "
            "in the process environment"
        )


def _configured_api_key(data: dict) -> str:
    configured = data.get("api_key", "")
    if not isinstance(configured, str):
        raise RuntimeError("DeepSeek API key must be a string")
    configured = configured.strip()
    return "" if configured == "PASTE_YOUR_DEEPSEEK_KEY_HERE" else configured


def _provider_api_key(endpoint: object, configured: str) -> str:
    openai_key = os.getenv("OPENAI_API_KEY") or ""
    deepseek_key = os.getenv("DEEPSEEK_API_KEY") or ""
    if isinstance(endpoint, str) and _is_deepseek_endpoint(endpoint):
        return deepseek_key or openai_key or configured
    return openai_key or configured


def _load_api_key(data: dict, base_url: object | None = None) -> str:
    _validate_credential_storage(data)
    configured = _configured_api_key(data)
    endpoint = base_url if base_url is not None else data.get(
        "base_url", "https://api.deepseek.com"
    )
    if _is_http_endpoint(endpoint) or _is_loopback_endpoint(endpoint):
        # Plain HTTP may point to a LAN-hosted local model, and loopback HTTPS
        # is often a local gateway. Never forward a stored DeepSeek key or the
        # config api_key to a local/LAN endpoint just because the config holds
        # one; OPENAI_API_KEY is the explicit opt-in for authenticated local
        # servers.
        credential = (os.getenv("OPENAI_API_KEY") or "").strip()
        return credential or "local-no-auth"

    credential = _provider_api_key(endpoint, configured).strip()
    if not credential or credential == "PASTE_YOUR_DEEPSEEK_KEY_HERE":
        raise RuntimeError(
            f"Provider API key not configured. Set OPENAI_API_KEY or DEEPSEEK_API_KEY "
            f"or edit {CONFIG_PATH}"
        )
    if not credential.startswith("sk-"):
        logger.warning("Provider API key does not start with 'sk-'; verify the key")
    return credential


def _workspace_setting(data: dict) -> tuple[object | None, bool]:
    environment = os.getenv("DEEPSEEK_WORKSPACE")
    if environment is not None:
        return environment, True
    if "workspace" in data:
        return data["workspace"], True
    return None, False


def _load_workspace(data: dict) -> Path:
    configured, explicit = _workspace_setting(data)
    if explicit and (not isinstance(configured, str) or not configured.strip()):
        raise RuntimeError("workspace must be a non-empty path string")
    if explicit:
        assert isinstance(configured, str)
        try:
            candidate = Path(os.path.expanduser(configured)).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"Configured workspace is invalid: {exc}") from exc
    else:
        candidate = Path.cwd().resolve()
    if not candidate.exists():
        source = "Configured workspace" if configured else "Current workspace"
        raise RuntimeError(f"{source} does not exist: {candidate}")
    if not candidate.is_dir():
        raise RuntimeError(f"Workspace is not a directory: {candidate}")
    if is_unsafe_workspace_root(candidate):
        raise RuntimeError(
            "Workspace must be a project directory, not a home, credential, "
            "agent-control, or broad ancestor directory"
        )
    return candidate


def _validate_max_turns(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError("max_turns must be an integer")
    if not 1 <= value <= MAX_TURNS:
        raise RuntimeError(f"max_turns must be between 1 and {MAX_TURNS}")
    return value


def _load_max_turns(data: dict) -> int:
    return _validate_max_turns(data.get("max_turns", DEFAULT_MAX_TURNS))


def _validate_max_run_seconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError("max_run_seconds must be an integer")
    if not 1 <= value <= HARD_MAX_RUN_SECONDS:
        raise RuntimeError(
            f"max_run_seconds must be between 1 and {HARD_MAX_RUN_SECONDS}"
        )
    return value


def _load_allowed_tools(data: dict) -> list[str]:
    tools = data.get("allowed_tools", list(DEFAULT_ALLOWED_TOOLS))
    if not isinstance(tools, list):
        raise RuntimeError("allowed_tools must be a list of tool names")
    if not all(isinstance(tool, str) for tool in tools):
        raise RuntimeError("allowed_tools must be a list of tool names")
    unknown = sorted(set(tools) - KNOWN_TOOLS)
    if unknown:
        raise RuntimeError(f"Unknown allowed_tools: {', '.join(unknown)}")
    if len(tools) != len(set(tools)):
        raise RuntimeError("allowed_tools must not contain duplicates")
    return list(tools)


def _validate_model(value: object, field_name: str = "model") -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{field_name} must be a non-empty string")
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise RuntimeError(
            f"{field_name} must not contain surrounding or control whitespace"
        )
    return value


def _load_model_slots(data: dict) -> tuple[str, str]:
    """Load user-configurable provider model IDs for the public Flash/Pro slots."""
    if "model" in data:
        if "flash" in data or "pro" in data:
            raise RuntimeError("legacy model cannot be combined with flash/pro")
        legacy = _validate_model(data["model"], "model")
        # Preserve old single-model configs exactly across the routing upgrade.
        return legacy, legacy
    return (
        _validate_model(data.get("flash", DEFAULT_FLASH_MODEL), "flash"),
        _validate_model(data.get("pro", DEFAULT_PRO_MODEL), "pro"),
    )


def _validate_reasoning_effort(value: object, field_name: str) -> str:
    if not isinstance(value, str) or value not in REASONING_EFFORT_OPTIONS:
        allowed = ", ".join(REASONING_EFFORT_OPTIONS)
        raise RuntimeError(f"{field_name} must be one of: {allowed}")
    return value


def _validate_runtime_reasoning_effort(value: object, field_name: str) -> str:
    return _validate_reasoning_effort(value, field_name)


def _load_reasoning_effort(data: dict, field_name: str) -> str:
    if field_name not in data:
        return PROVIDER_DEFAULT_REASONING_EFFORT
    return _validate_runtime_reasoning_effort(data[field_name], field_name)


def _load_reasoning_efforts(data: dict) -> tuple[str, str]:
    return (
        _load_reasoning_effort(data, "flash_reasoning_effort"),
        _load_reasoning_effort(data, "pro_reasoning_effort"),
    )


@dataclass(repr=False)
class Config:
    api_key: str
    workspace: Path
    # Active provider model for this execution. Public hosts never set this directly.
    model: str = DEFAULT_MODEL
    max_turns: int = DEFAULT_MAX_TURNS
    allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    base_url: str = "https://api.deepseek.com"
    max_run_seconds: int = DEFAULT_MAX_RUN_SECONDS
    delegation_capability: str = field(default="coding", repr=False)
    expected_workspace_identity: str | None = field(default=None, repr=False)
    # User-configurable provider model IDs behind the stable public Flash/Pro slots.
    flash_model: str = DEFAULT_FLASH_MODEL
    pro_model: str = DEFAULT_PRO_MODEL
    # Active effort plus the user-configured effort attached to each public slot.
    reasoning_effort: str = PROVIDER_DEFAULT_REASONING_EFFORT
    flash_reasoning_effort: str = PROVIDER_DEFAULT_REASONING_EFFORT
    pro_reasoning_effort: str = PROVIDER_DEFAULT_REASONING_EFFORT
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    effective_policy: EffectivePolicy | None = field(default=None, repr=False)
    max_total_tokens: int | None = None
    stream: bool = False
    stream_explicit: bool = field(default=False, repr=False)
    flash_provider: SlotProviderConfig | None = field(default=None, repr=False)
    pro_provider: SlotProviderConfig | None = field(default=None, repr=False)
    bash_sandbox: str = "trusted_host"
    sandbox_docker_image: str | None = None

    def __post_init__(self) -> None:
        if is_unsafe_workspace_root(self.workspace):
            raise RuntimeError("workspace is a protected or overly broad host path")
        self.expected_workspace_identity = configure_workspace_identity(
            self.workspace, self.expected_workspace_identity
        )
        self.model = _validate_model(self.model)
        self.flash_model = _validate_model(self.flash_model, "flash")
        self.pro_model = _validate_model(self.pro_model, "pro")
        self.reasoning_effort = _validate_runtime_reasoning_effort(
            self.reasoning_effort, "reasoning_effort"
        )
        self.flash_reasoning_effort = _validate_runtime_reasoning_effort(
            self.flash_reasoning_effort, "flash_reasoning_effort"
        )
        self.pro_reasoning_effort = _validate_runtime_reasoning_effort(
            self.pro_reasoning_effort, "pro_reasoning_effort"
        )
        self.base_url = _validate_base_url(self.base_url)
        self.max_turns = _validate_max_turns(self.max_turns)
        self.max_output_tokens = _validate_max_output_tokens(self.max_output_tokens)
        if self.max_total_tokens is not None:
            self.max_total_tokens = _validate_max_total_tokens(self.max_total_tokens)
        self.stream = _validate_stream_flag(self.stream)
        self.bash_sandbox = _validate_bash_sandbox(self.bash_sandbox)
        if self.sandbox_docker_image is not None:
            self.sandbox_docker_image = _validate_sandbox_docker_image(self.sandbox_docker_image)
        self.max_run_seconds = _validate_max_run_seconds(self.max_run_seconds)
        if self.delegation_capability not in {"coding", "readonly"}: raise RuntimeError("invalid delegation capability")
        if self.effective_policy is not None:
            self.effective_policy = EffectivePolicy.from_dict(self.effective_policy) if isinstance(self.effective_policy, dict) else self.effective_policy
            if not isinstance(self.effective_policy, EffectivePolicy) or tuple(self.allowed_tools) != self.effective_policy.allowed_tools: raise RuntimeError("invalid or mismatched effective task policy")
        self._validate_mutation_runtime()

    def _validate_mutation_runtime(self) -> None:
        if not MUTATION_TOOLS.intersection(self.allowed_tools):
            return
        try:
            unsafe = runtime_is_within_workspace(self.workspace)
        except (ChildRuntimeError, OSError, RuntimeError):
            unsafe = True
        if unsafe:
            raise RuntimeError(
                "Mutation tools require a non-editable deepseek-mcp installation "
                "outside the delegated workspace; reinstall with the supported installer"
            )

    @classmethod
    def _from_data(cls, data: dict, credential: str) -> "Config":
        flash_model, pro_model = _load_model_slots(data)
        flash_effort, pro_effort = _load_reasoning_efforts(data)
        base_url = data.get("base_url", "https://api.deepseek.com")
        stream_explicit = "stream" in data
        stream = _validate_stream_flag(data["stream"]) if stream_explicit else _is_deepseek_endpoint(base_url)
        return cls(
            credential,
            workspace=_load_workspace(data),
            model=flash_model,
            max_turns=_load_max_turns(data),
            max_output_tokens=_validate_max_output_tokens(data.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)),
            max_run_seconds=_validate_max_run_seconds(data.get("max_run_seconds", DEFAULT_MAX_RUN_SECONDS)),
            allowed_tools=_load_allowed_tools(data),
            base_url=base_url,
            flash_model=flash_model,
            pro_model=pro_model,
            reasoning_effort=flash_effort,
            flash_reasoning_effort=flash_effort,
            pro_reasoning_effort=pro_effort,
            max_total_tokens=_validate_max_total_tokens(data["max_total_tokens"]) if "max_total_tokens" in data else None,
            stream=stream,
            stream_explicit=stream_explicit,
            flash_provider=_load_slot_override(data, "flash", _validate_base_url),
            pro_provider=_load_slot_override(data, "pro", _validate_base_url),
            bash_sandbox=_validate_bash_sandbox(data.get("bash_sandbox", "trusted_host")),
            sandbox_docker_image=_validate_sandbox_docker_image(data["sandbox_docker_image"]) if "sandbox_docker_image" in data else None,
        )

    @classmethod
    def validate_runtime_settings(cls) -> None:
        """Validate non-secret settings without requiring a configured API key."""
        data = _load_data()
        _validate_credential_storage(data)
        cls._from_data(data, "")

    @classmethod
    def load(cls) -> "Config":
        data = _load_data()
        base_url = _validate_base_url(data.get("base_url", "https://api.deepseek.com"))
        has_slot_url = "flash_base_url" in data or "pro_base_url" in data
        try:
            credential = _load_api_key(data, base_url)
        except RuntimeError:
            if not has_slot_url:
                raise
            credential = ""
        return cls._from_data(data, credential)
