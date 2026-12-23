"""Approved voice catalog loader & automatic genre/pacing voice casting resolver."""

from __future__ import annotations

from typing import Any

import yaml

from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest
from dubpipe.utils.paths import resolve_project_path

DEFAULT_CATALOG_PATH = "configs/style_guides/voice_catalog.yaml"


def provider_family_for_tts(provider_name: str) -> str:
    """Map TTS provider name to voice catalog family ('gemini', 'speechify', or '')."""
    norm = provider_name.strip().lower()
    if norm in ("gemini_tts_api", "gemini"):
        return "gemini"
    if norm in ("speechify_api", "speechify"):
        return "speechify"
    return ""


def validate_voice_or_raise(
    provider_name: str,
    voice_name: str,
    catalog: dict[str, Any] | None = None,
) -> str:
    """Validate a voice name against voice_catalog.yaml or raise DubPipeError."""
    raw = voice_name.strip()
    if not raw:
        raise DubPipeError("Voice name cannot be empty.")
    data = catalog if catalog is not None else load_voice_catalog()
    family = provider_family_for_tts(provider_name)
    if not family:
        excluded_all = {
            str(v).strip().lower()
            for vals in (data.get("excluded_voices") or {}).values()
            if isinstance(vals, list)
            for v in vals
        }
        if raw.lower() in excluded_all:
            raise DubPipeError(
                f"Voice '{raw}' is explicitly excluded from the approved catalog "
                "and cannot be used."
            )
        raise DubPipeError(
            f"Voice catalog override is only supported for gemini_tts_api/speechify_api "
            f"(active provider: '{provider_name}')."
        )

    allowed = get_allowed_voices(family, data)
    canonical = allowed.get(raw.lower())
    if canonical is not None:
        return canonical
    excluded = {str(v).strip().lower() for v in (data.get("excluded_voices", {}).get(family) or [])}
    approved_list = ", ".join(allowed.values()) or "none"
    if raw.lower() in excluded:
        raise DubPipeError(
            f"Voice '{raw}' is excluded for '{provider_name}' and cannot be used. "
            f"Approved voices: {approved_list}."
        )
    raise DubPipeError(
        f"Voice '{raw}' is not approved for '{provider_name}'. Approved voices: {approved_list}."
    )


def load_voice_catalog(rel_path: str = DEFAULT_CATALOG_PATH) -> dict[str, Any]:
    """Load the approved voice catalog YAML (never raises on missing file)."""
    path = resolve_project_path(rel_path)
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return raw if isinstance(raw, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def get_allowed_voices(
    provider_family: str, catalog: dict[str, Any] | None = None
) -> dict[str, str]:
    """Return lowercase-keyed map {lower_name: canonical_name} excluding deselected voices."""
    data = catalog if catalog is not None else load_voice_catalog()
    excluded = {
        str(v).strip().lower() for v in (data.get("excluded_voices", {}).get(provider_family) or [])
    }
    voices = data.get("voices", {}).get(provider_family) or {}
    allowed: dict[str, str] = {}
    if isinstance(voices, dict):
        for name in voices:
            key = str(name).strip().lower()
            if key and key not in excluded:
                allowed[key] = str(name).strip()
    return allowed


def validate_voice_choice(
    provider_family: str,
    candidate: str | None,
    catalog: dict[str, Any] | None = None,
) -> str | None:
    """Return canonical voice name if approved and not excluded, else None."""
    if not candidate:
        return None
    allowed = get_allowed_voices(provider_family, catalog)
    return allowed.get(candidate.strip().lower())


def _match_genre_default(
    provider_family: str,
    genre_tone: str | None,
    catalog: dict[str, Any],
) -> tuple[str | None, str]:
    defaults = catalog.get("genre_defaults") or {}
    blob = (genre_tone or "").lower()
    keyword_map = (
        (("horror", "scary", "creepy", "ghost"), "horror_story"),
        (("folklore", "fable", "moral", "raja", "vikram", "legend"), "folklore_suspense_fable"),
        (("nostalg", "emotional", "heartfelt", "childhood"), "nostalgic_pop_culture"),
        (
            ("scam", "thriller", "finance", "business", "stock", "case study"),
            "finance_scam_thriller",
        ),
        (("sip", "chai", "micro", "dialogue", "personal finance"), "personal_finance_micro_story"),
        (
            ("history", "civilization", "social", "informative", "educational"),
            "history_social_explainer",
        ),
        (("mystery", "suspense", "dread", "twist", "giant"), "mystery_suspense"),
        (("what if", "what-if", "absurd", "ironic", "explainer"), "what_if_explainer"),
    )
    for kws, gkey in keyword_map:
        if any(k in blob for k in kws):
            picked = validate_voice_choice(
                provider_family,
                (defaults.get(gkey) or {}).get(provider_family),
                catalog,
            )
            if picked:
                return picked, f"genre default '{gkey}'"
    fallback = validate_voice_choice(
        provider_family,
        (defaults.get("default") or {}).get(provider_family),
        catalog,
    )
    return fallback, "catalog default"


def resolve_tts_voice(
    provider_name: str,
    configured_voice: str,
    manifest: JobManifest,
    *,
    catalog: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Resolve explicit voice or 'auto' (LLM casting -> genre default -> catalog default).

    Returns (voice_name, selection_reason_or_none).
    """
    family = provider_family_for_tts(provider_name)
    data = catalog if catalog is not None else load_voice_catalog()
    casting = manifest.voice_casting
    if casting is not None and casting.manual_voice_override and family:
        pinned = casting.gemini_voice if family == "gemini" else casting.speechify_voice
        canonical_pinned = validate_voice_choice(family, pinned, data)
        if canonical_pinned:
            return (
                canonical_pinned,
                casting.reason or f"manual voice override '{canonical_pinned}'",
            )

    raw = configured_voice.strip()
    if raw and raw.lower() != "auto":
        return raw, None

    if not family:
        return raw, None

    if casting is not None:
        llm_pick = casting.gemini_voice if family == "gemini" else casting.speechify_voice
        canonical = validate_voice_choice(family, llm_pick, data)
        if canonical:
            return (
                canonical,
                casting.reason or f"LLM auto-cast for '{casting.genre_tone or 'reel'}'",
            )

    genre_hint = casting.genre_tone if casting is not None else None
    matched, src = _match_genre_default(family, genre_hint, data)
    if matched:
        return matched, src
    return ("Fenrir" if family == "gemini" else "aamir"), "built-in fallback"


def format_voice_catalog_for_prompt(catalog: dict[str, Any] | None = None) -> str:
    """Compact prompt block listing approved voices (and excluded ones never to pick)."""
    data = catalog if catalog is not None else load_voice_catalog()
    voices = data.get("voices") or {}
    lines = [
        "   VOICE CASTING CATALOG (pick the best narrator voice for this reel's genre & pacing):"
    ]
    for family in ("gemini", "speechify"):
        allowed = get_allowed_voices(family, data)
        if not allowed:
            continue
        lines.append(f"   - {family} options:")
        fam_map = voices.get(family) or {}
        for canonical in allowed.values():
            meta = fam_map.get(canonical) or {}
            tone = str(meta.get("tone") or "").strip()
            best = ", ".join(meta.get("best_genres") or [])
            lines.append(f"     * {canonical}: {tone} (best: {best})")
    return "\n".join(lines) + "\n"
