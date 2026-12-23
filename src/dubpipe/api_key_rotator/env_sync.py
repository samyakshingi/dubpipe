"""Environment-based multi-key discovery and secret-safe runtime resolution."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping

from dubpipe.api_key_rotator.models import KeySpec

_PROVIDER_PREFIX_MAP: dict[str, str] = {
    "gemini": "GEMINI",
    "google": "GEMINI",
    "openai": "OPENAI",
    "anthropic": "ANTHROPIC",
    "sarvam": "SARVAM",
    "cartesia": "CARTESIA",
    "elevenlabs": "ELEVENLABS",
}


def provider_env_prefix(provider: str) -> str:
    norm = provider.strip().lower()
    return _PROVIDER_PREFIX_MAP.get(norm, re.sub(r"[^A-Z0-9]+", "_", norm.upper()).strip("_"))


def fingerprint_secret(secret: str) -> str:
    """Return SHA-256 hex digest of an API key without exposing the secret."""
    return hashlib.sha256(secret.strip().encode("utf-8")).hexdigest()


def parse_quota_groups_env(raw: str | None) -> dict[str, str]:
    """Parse `<PREFIX>_QUOTA_GROUPS` from JSON dict or `alias=group,alias2=group2`."""
    if not raw or not raw.strip():
        return {}
    text = raw.strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(v).strip()}
        return {}
    mapping: dict[str, str] = {}
    for pair in text.split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        if k.strip() and v.strip():
            mapping[k.strip()] = v.strip()
    return mapping


def _collect_provider_secret_pairs(
    provider: str,
    env: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Return ordered `(key_alias, raw_secret)` pairs for a provider (backward-compatible)."""
    prefix = provider_env_prefix(provider)
    pairs: list[tuple[str, str]] = []

    single_alias = f"{prefix}_API_KEY"
    single_val = env.get(single_alias, "").strip()
    if single_val:
        pairs.append((single_alias, single_val))

    indexed_pattern = re.compile(rf"^{re.escape(prefix)}_API_KEY_(\d+)$")
    indexed_matches: list[tuple[int, str, str]] = []
    for name, value in env.items():
        m = indexed_pattern.match(name)
        if m and value.strip():
            indexed_matches.append((int(m.group(1)), name, value.strip()))
    for _, name, value in sorted(indexed_matches, key=lambda item: item[0]):
        pairs.append((name, value))

    list_alias = f"{prefix}_API_KEYS"
    list_raw = env.get(list_alias, "").strip()
    if list_raw:
        for idx, item in enumerate(list_raw.split(",")):
            secret = item.strip()
            if secret:
                pairs.append((f"{list_alias}[{idx}]", secret))

    # Deduplicate identical secrets while keeping the earliest (preferred named) alias
    deduped: list[tuple[str, str]] = []
    seen_fps: set[str] = set()
    for alias, secret in pairs:
        fp = fingerprint_secret(secret)
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        deduped.append((alias, secret))
    return deduped


def discover_provider_keys(
    provider: str,
    *,
    env: Mapping[str, str] | None = None,
    quota_groups: Mapping[str, str] | None = None,
) -> list[KeySpec]:
    """Discover secret-free `KeySpec` entries from env vars for one provider."""
    active_env = env if env is not None else os.environ
    prefix = provider_env_prefix(provider)
    env_groups = parse_quota_groups_env(active_env.get(f"{prefix}_QUOTA_GROUPS"))
    merged_groups: dict[str, str] = {**env_groups}
    if quota_groups:
        merged_groups.update({k: v for k, v in quota_groups.items() if v})

    specs: list[KeySpec] = []
    for alias, secret in _collect_provider_secret_pairs(provider, active_env):
        specs.append(
            KeySpec(
                provider=provider.strip().lower(),
                key_alias=alias,
                key_fingerprint=fingerprint_secret(secret),
                quota_group=merged_groups.get(alias),
            )
        )
    return specs


def resolve_secret_from_env(
    key_alias: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve raw API key from environment at runtime using its stored `key_alias`."""
    active_env = env if env is not None else os.environ
    match = re.match(r"^([A-Z0-9_]+)\[(\d+)\]$", key_alias)
    if match:
        var_name = match.group(1)
        idx = int(match.group(2))
        raw = active_env.get(var_name, "")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts[idx] if 0 <= idx < len(parts) else None
    val = active_env.get(key_alias, "").strip()
    return val or None
