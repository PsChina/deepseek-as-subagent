"""Per-slot provider routing (endpoint/credentials/streaming) and DeepSeek cost ledger."""
from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .provider_settings import is_deepseek_endpoint

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_PLACEHOLDER_KEY = "PASTE_YOUR_DEEPSEEK_KEY_HERE"
_SANDBOX_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]{0,255}@sha256:[0-9a-f]{64}$")
BASH_SANDBOX_MODES = ("trusted_host", "auto", "sandbox_exec", "bwrap", "docker")

# Official DeepSeek API Peak rates (USD per 1M tokens, 2026-12); off-peak is 50%.
_DEEPSEEK_PEAK_RATES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.006, 0.30, 1.20),
    "deepseek-v4-flash": (0.006, 0.30, 1.20),
    "deepseek-v4.1-flash": (0.006, 0.30, 1.20),
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
    "deepseek-v4-pro-0813": (0.044, 1.32, 3.96),
}


@dataclass(frozen=True)
class SlotProviderConfig:
    """Optional per-slot provider overrides for hybrid local + cloud routing."""

    base_url: str | None = None
    api_key_env: str | None = None
    api_key: str = ""


def validate_env_var_name(value: object, field_name: str) -> str:
    if not isinstance(value, str) or _ENV_NAME.fullmatch(value) is None:
        raise RuntimeError(f"{field_name} must be an uppercase environment variable name")
    return value


def validate_stream_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise RuntimeError("stream must be a boolean")
    return value


def validate_bash_sandbox(value: object) -> str:
    if not isinstance(value, str) or value not in BASH_SANDBOX_MODES:
        allowed = ", ".join(BASH_SANDBOX_MODES)
        raise RuntimeError(f"bash_sandbox must be one of: {allowed}")
    return value


def validate_sandbox_docker_image(value: object) -> str:
    if not isinstance(value, str) or _SANDBOX_IMAGE.fullmatch(value) is None:
        raise RuntimeError(
            "sandbox_docker_image must be pinned by an immutable SHA-256 digest"
        )
    return value


def validate_slot_credential_storage(data: dict) -> None:
    if os.name != "nt":
        return
    for field_name in ("flash_api_key", "pro_api_key"):
        raw = data.get(field_name, "")
        if isinstance(raw, str) and raw.strip() and raw.strip() != _PLACEHOLDER_KEY:
            raise RuntimeError(
                f"Windows config files cannot store {field_name} safely; "
                f"remove it from config.json and use {field_name}_env instead"
            )


def _clean_stored_key(data: dict, field_name: str) -> str:
    value = data.get(field_name, "")
    if not isinstance(value, str):
        raise RuntimeError(f"{field_name} must be a string")
    cleaned = value.strip()
    return "" if cleaned == _PLACEHOLDER_KEY else cleaned


def load_slot_override(data: dict, prefix: str, url_validator) -> SlotProviderConfig:
    url_key, env_key, raw_key = f"{prefix}_base_url", f"{prefix}_api_key_env", f"{prefix}_api_key"
    base_url = url_validator(data[url_key]) if url_key in data else None
    api_key_env = validate_env_var_name(data[env_key], env_key) if env_key in data else None
    api_key = _clean_stored_key(data, raw_key) if raw_key in data else ""
    return SlotProviderConfig(base_url=base_url, api_key_env=api_key_env, api_key=api_key)


def _is_http_or_loopback(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme.lower() == "http":
        return True
    return parsed.scheme.lower() == "https" and host in {"localhost", "127.0.0.1", "::1"}


def _hosted_env_credential(endpoint: str) -> str:
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if is_deepseek_endpoint(endpoint):
        deepseek_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
        return deepseek_key or openai_key
    return openai_key


def _fallback_credential(endpoint: str, fallback: str, fallback_base_url: str) -> str:
    if not fallback or fallback == "local-no-auth":
        return ""
    if endpoint == fallback_base_url:
        return fallback
    if is_deepseek_endpoint(endpoint) == is_deepseek_endpoint(fallback_base_url):
        return fallback
    return ""


def resolve_slot_credential(
    endpoint: str,
    slot: SlotProviderConfig,
    fallback_credential: str,
    fallback_base_url: str,
) -> str:
    """Resolve slot credential without leaking hosted secrets to local/HTTP endpoints."""
    explicit_env = (os.getenv(slot.api_key_env) or "").strip() if slot.api_key_env else ""
    if _is_http_or_loopback(endpoint):
        return explicit_env or (os.getenv("OPENAI_API_KEY") or "").strip() or "local-no-auth"
    resolved = (
        explicit_env
        or slot.api_key
        or _hosted_env_credential(endpoint)
        or _fallback_credential(endpoint, fallback_credential, fallback_base_url)
    )
    if resolved:
        return resolved
    raise RuntimeError(
        f"Provider API key not configured for endpoint {endpoint}. "
        "Set DEEPSEEK_API_KEY, OPENAI_API_KEY, or the slot's *_api_key_env."
    )


def apply_slot_routing(config, choice: str) -> None:
    """Apply per-slot base_url, credentials, and automatic SSE stream setting."""
    slot: SlotProviderConfig | None = (
        getattr(config, "flash_provider", None)
        if choice == "flash"
        else getattr(config, "pro_provider", None)
    )
    if slot is None or (slot.base_url is None and slot.api_key_env is None and not slot.api_key):
        return
    target_url = slot.base_url or config.base_url
    credential = resolve_slot_credential(target_url, slot, config.api_key, config.base_url)
    config.base_url = target_url
    config.api_key = credential
    if getattr(config, "stream_explicit", False) is False:
        config.stream = is_deepseek_endpoint(target_url)


def is_deepseek_peak_utc(now: datetime.datetime | None = None) -> bool:
    """DeepSeek Peak: Mon–Fri 01:00–04:00 & 06:00–10:00 UTC (holidays excepted)."""
    ts = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    else:
        ts = ts.astimezone(datetime.timezone.utc)
    if ts.weekday() >= 5:
        return False
    return 1 <= ts.hour < 4 or 6 <= ts.hour < 10


def estimate_run_cost(
    base_url: str,
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
    now: datetime.datetime | None = None,
) -> dict[str, object] | None:
    """Estimate USD cost & prefix-cache savings for official DeepSeek models."""
    if not is_deepseek_endpoint(base_url):
        return None
    rates = _DEEPSEEK_PEAK_RATES.get(model.strip().lower())
    if rates is None or (prompt_tokens <= 0 and completion_tokens <= 0):
        return None
    peak = is_deepseek_peak_utc(now)
    scale = 1.0 if peak else 0.5
    hit_rate, miss_rate, out_rate = (rate * scale for rate in rates)
    hits = min(max(0, cache_hit_tokens), max(0, prompt_tokens))
    misses = max(0, prompt_tokens - hits)
    cost = (hits * hit_rate + misses * miss_rate + max(0, completion_tokens) * out_rate) / 1_000_000
    saved = (hits * (miss_rate - hit_rate)) / 1_000_000
    return {
        "currency": "USD",
        "pricing_tier": "peak" if peak else "off_peak",
        "model": model,
        "estimated_usd": round(cost, 6),
        "cache_saved_usd": round(saved, 6),
    }
