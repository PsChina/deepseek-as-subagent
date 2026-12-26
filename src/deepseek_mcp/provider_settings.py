"""Provider-specific request settings shared by configuration and API children."""
from __future__ import annotations

from urllib.parse import urlsplit

DEFAULT_MAX_OUTPUT_TOKENS = 16_384
HARD_MAX_OUTPUT_TOKENS = 65_536
DEFAULT_MAX_TOTAL_TOKENS = 1_000_000
HARD_MAX_TOTAL_TOKENS = 10_000_000


def is_deepseek_endpoint(value: str) -> bool:
    try:
        hostname = urlsplit(value).hostname
    except ValueError:
        return False
    return bool(hostname and (
        hostname.lower() == "deepseek.com" or hostname.lower().endswith(".deepseek.com")
    ))


def _validate_bounded_int(value: object, name: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError(f"{name} must be an integer")
    if not 1 <= value <= maximum:
        raise RuntimeError(f"{name} must be between 1 and {maximum}")
    return value


def validate_max_output_tokens(value: object) -> int:
    return _validate_bounded_int(value, "max_output_tokens", HARD_MAX_OUTPUT_TOKENS)


def validate_max_total_tokens(value: object) -> int:
    return _validate_bounded_int(value, "max_total_tokens", HARD_MAX_TOTAL_TOKENS)
