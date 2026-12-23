"""Orthographic Indic akshara/syllable estimator and duration overflow risk check."""

from __future__ import annotations

import re
from typing import Any

from dubpipe.utils.prosody import estimate_english_syllables

_DEVANAGARI_VOWELS = set(range(0x0904, 0x0915)) | {0x0960, 0x0961} | set(range(0x0972, 0x0978))
_DEVANAGARI_CONSONANTS = (
    set(range(0x0915, 0x093A)) | set(range(0x0958, 0x0960)) | set(range(0x0978, 0x0980))
)
_DEVANAGARI_NUKTA = 0x093C
_DEVANAGARI_VIRAMA = 0x094D

_TAMIL_VOWELS = set(range(0x0B85, 0x0B95))
_TAMIL_CONSONANTS = set(range(0x0B95, 0x0BBA))
_TAMIL_PULLI = 0x0BCD

_TOKEN_RE = re.compile(r"[\u0900-\u097F]+|[\u0B80-\u0BFF]+|[A-Za-z]+|[0-9]+")


def count_devanagari_aksharas(word: str) -> int:
    """Count orthographic Devanagari aksharas (independent vowels + non-halant consonants)."""
    n = len(word)
    count = 0
    for i, ch in enumerate(word):
        cp = ord(ch)
        if cp in _DEVANAGARI_VOWELS:
            count += 1
        elif cp in _DEVANAGARI_CONSONANTS:
            nxt_idx = i + 1
            if nxt_idx < n and ord(word[nxt_idx]) == _DEVANAGARI_NUKTA:
                nxt_idx += 1
            if nxt_idx < n and ord(word[nxt_idx]) == _DEVANAGARI_VIRAMA:
                continue
            count += 1
    return count


def count_tamil_aksharas(word: str) -> int:
    """Count orthographic Tamil aksharas (independent vowels + non-pulli consonants)."""
    n = len(word)
    count = 0
    for i, ch in enumerate(word):
        cp = ord(ch)
        if cp in _TAMIL_VOWELS:
            count += 1
        elif cp in _TAMIL_CONSONANTS:
            if i + 1 < n and ord(word[i + 1]) == _TAMIL_PULLI:
                continue
            count += 1
    return count


def estimate_aksharas(text: str, lang: str = "hi") -> int:
    """Token-aware akshara/syllable estimator across Devanagari, Tamil, Latin, and digits."""
    total = 0
    for tok in _TOKEN_RE.findall(text):
        first = ord(tok[0])
        if 0x0900 <= first <= 0x097F:
            total += count_devanagari_aksharas(tok)
        elif 0x0B80 <= first <= 0x0BFF:
            total += count_tamil_aksharas(tok)
        elif tok.isdigit():
            # Conservative spoken-digit estimate (roughly 1.5-2 syllables per digit pair)
            total += max(1, len(tok))
        else:
            total += estimate_english_syllables(tok)
    return total


def estimate_duration_and_risk(
    aksharas: int,
    slot_ms: int,
    aksharas_per_sec: float = 5.0,
    max_stretch: float = 1.15,
) -> dict[str, Any]:
    """Estimate natural spoken duration and overflow risk relative to slot_ms."""
    if aksharas_per_sec <= 0 or slot_ms <= 0:
        return {
            "estimated_duration_ms": 0,
            "slot_ms": slot_ms,
            "required_stretch": 1.0,
            "overflow_risk": False,
        }
    est_ms = int(round((aksharas / aksharas_per_sec) * 1000.0))
    required_stretch = round(est_ms / slot_ms, 3)
    return {
        "estimated_duration_ms": est_ms,
        "slot_ms": slot_ms,
        "required_stretch": required_stretch,
        "overflow_risk": required_stretch > max_stretch,
    }
