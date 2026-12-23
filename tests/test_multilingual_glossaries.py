"""Offline unit tests for Marathi (mr) and Tamil (ta) glossaries, scripts, and Gemini prompts."""

from __future__ import annotations

from dubpipe.providers.translators.gemini_api import _build_system_prompt
from dubpipe.providers.translators.glossary import (
    apply_source_normalizations,
    load_glossary,
    sanitize_target_tts_text,
    validate_target_script,
)
from dubpipe.quality.syllable_estimator import estimate_aksharas
from dubpipe.utils.paths import get_repo_root


def test_marathi_glossary_replacements_danda_and_aksharas() -> None:
    gdir = get_repo_root() / "configs" / "glossaries"
    rules = load_glossary(gdir, "mr")
    assert apply_source_normalizations("5 AM habits are a game-changer!", rules) == (
        "five in the morning habits are a game changer!"
    )
    cleaned = sanitize_target_tts_text(
        "हा कलनविधी आणि सुसंगतता तुमचा video बदलतो. follow करा.",
        rules,
        "mr",
    )
    assert "एल्गोरिदम" in cleaned
    assert "कंसिस्टेंसी" in cleaned
    assert "व्हिडिओ" in cleaned
    assert "फॉलो" in cleaned
    assert "।" in cleaned
    assert "." not in cleaned

    ok, ratio = validate_target_script(cleaned, "mr")
    assert ok is True and ratio >= 0.90
    assert estimate_aksharas("एल्गोरिदम", "mr") >= 4


def test_tamil_glossary_preserves_period_and_validates_script() -> None:
    gdir = get_repo_root() / "configs" / "glossaries"
    rules = load_glossary(gdir, "ta")
    cleaned = sanitize_target_tts_text(
        "இந்த நெறிமுறை உங்கள் video வாழ்க்கையை மாற்றும். follow செய்யுங்கள்.",
        rules,
        "ta",
    )
    assert "அல்காரிதம்" in cleaned
    assert "வீடியோ" in cleaned
    assert "ஃபாலோ" in cleaned
    assert "।" not in cleaned
    assert "." in cleaned

    ok, ratio = validate_target_script(cleaned, "ta")
    assert ok is True and ratio >= 0.90
    assert estimate_aksharas("அல்காரிதம்", "ta") >= 4


def test_gemini_prompt_adapts_for_marathi_and_tamil() -> None:
    mr_prompt = _build_system_prompt("mr", "light_hinglish")
    ta_prompt = _build_system_prompt("ta", "light_hinglish")
    assert "Marathi" in mr_prompt and "Devanagari danda" in mr_prompt
    assert "Tamil" in ta_prompt and "never `।`" in ta_prompt
