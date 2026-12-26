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


def parse_base_url(value: object):
    if not isinstance(value, str) or not value:
        raise RuntimeError("base_url must be a non-empty string")
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise RuntimeError("base_url must not contain whitespace or control characters")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise RuntimeError(f"base_url is invalid: {exc}") from exc
    return value, parsed, hostname


def validate_url_authority(parsed, hostname: str | None) -> None:
    if not hostname or parsed.username is not None or parsed.password is not None:
        raise RuntimeError("base_url must contain a host and no user credentials")
    if parsed.query or parsed.fragment:
        raise RuntimeError("base_url must not contain a query or fragment")


def validate_base_url(value: object) -> str:
    value, parsed, hostname = parse_base_url(value)
    validate_url_authority(parsed, hostname)
    if parsed.scheme.lower() in {"http", "https"}:
        return value
    raise RuntimeError("base_url must use HTTP or HTTPS")


def is_http_endpoint(value: object) -> bool:
    try:
        _value, parsed, _hostname = parse_base_url(value)
    except RuntimeError:
        return False
    return parsed.scheme.lower() == "http"


def is_loopback_endpoint(value: object) -> bool:
    try:
        _value, parsed, hostname = parse_base_url(value)
    except RuntimeError:
        return False
    return bool(
        parsed.scheme.lower() in {"http", "https"}
        and hostname
        and hostname.lower() in {"localhost", "127.0.0.1", "::1"}
    )
