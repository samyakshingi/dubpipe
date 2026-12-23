"""3-tier glossary loader, TTS text sanitizer, and target-script validator."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_SCRIPT_RANGES: dict[str, tuple[int, int]] = {
    "hi": (0x0900, 0x097F),
    "mr": (0x0900, 0x097F),
    "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F),
    "bn": (0x0980, 0x09FF),
    "gu": (0x0A80, 0x0AFF),
    "kn": (0x0C80, 0x0CFF),
    "ml": (0x0D00, 0x0D7F),
    "pa": (0x0A00, 0x0A7F),
    "or": (0x0B00, 0x0B7F),
    "ur": (0x0600, 0x06FF),
}


@dataclass(frozen=True)
class GlossaryRules:
    source_normalizations: dict[str, str] = field(default_factory=dict)
    post_replacements: dict[str, str] = field(default_factory=dict)
    latin_to_native: dict[str, str] = field(default_factory=dict)


def load_glossary(glossary_dir: Path, target_lang: str) -> GlossaryRules:
    """Load <glossary_dir>/<target_lang>.yaml, returning empty rules if absent."""
    yaml_path = glossary_dir / f"{target_lang}.yaml"
    if not yaml_path.is_file():
        return GlossaryRules()
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return GlossaryRules(
        source_normalizations={
            str(k): str(v) for k, v in (raw.get("source_normalizations") or {}).items()
        },
        post_replacements={str(k): str(v) for k, v in (raw.get("post_replacements") or {}).items()},
        latin_to_native={str(k): str(v) for k, v in (raw.get("latin_to_native") or {}).items()},
    )


def apply_source_normalizations(text: str, rules: GlossaryRules) -> str:
    """Apply Tier 1 source English normalizations before translation."""
    out = text
    for src, dst in sorted(
        rules.source_normalizations.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        pattern = re.compile(re.escape(src), re.IGNORECASE)
        out = pattern.sub(dst, out)
    return re.sub(r"\s+", " ", out).strip()


def apply_post_glossary(text: str, rules: GlossaryRules) -> str:
    """Apply Tier 2 literal-phrase replacements after translation."""
    out = text
    for src, dst in sorted(
        rules.post_replacements.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        out = out.replace(src, dst)
    return re.sub(r"\s+", " ", out).strip()


def sanitize_hindi_tts_text(text: str, rules: GlossaryRules) -> str:
    """Replace stray Latin loanwords, normalize Devanagari danda, and collapse punctuation."""
    out = apply_post_glossary(text, rules)
    # Whole-word Latin -> Devanagari phonetic replacement
    for latin, native in sorted(
        rules.latin_to_native.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        pattern = re.compile(rf"\b{re.escape(latin)}\b", re.IGNORECASE)
        out = pattern.sub(native, out)

    # Replace sentence-ending ASCII periods (not ellipsis '...') with Devanagari danda '।'
    out = re.sub(r"(?<!\.)\.(?!\.)", "।", out)
    # Collapse duplicate punctuation & whitespace
    out = re.sub(r"।{2,}", "।", out)
    out = re.sub(r"\s+([।,?!])", r"\1", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def sanitize_target_tts_text(text: str, rules: GlossaryRules, target_lang: str) -> str:
    """Sanitize translated text per target script (Devanagari danda for hi/mr, '.' for ta)."""
    if target_lang in ("hi", "mr"):
        return sanitize_hindi_tts_text(text, rules)
    out = apply_post_glossary(text, rules)
    for latin, native in sorted(
        rules.latin_to_native.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        pattern = re.compile(rf"\b{re.escape(latin)}\b", re.IGNORECASE)
        out = pattern.sub(native, out)
    out = re.sub(r"\s+([.,?!])", r"\1", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def validate_target_script(
    text: str,
    target_lang: str,
    *,
    min_ratio: float = 0.50,
) -> tuple[bool, float]:
    """Check non-empty text meets minimum ratio of target script letters among alphabetic chars."""
    stripped = text.strip()
    if not stripped:
        return False, 0.0
    bounds = _SCRIPT_RANGES.get(target_lang)
    if bounds is None:
        return True, 1.0
    lo, hi = bounds
    alpha_chars = [ch for ch in stripped if ch.isalpha()]
    if not alpha_chars:
        return False, 0.0
    in_script = sum(1 for ch in alpha_chars if lo <= ord(ch) <= hi)
    ratio = round(in_script / len(alpha_chars), 4)
    return ratio >= min_ratio, ratio
