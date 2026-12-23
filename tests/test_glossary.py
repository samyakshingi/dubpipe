"""Unit tests for Hindi 3-tier glossary, TTS sanitizer, and script validator."""

from __future__ import annotations

from dubpipe.providers.translators.glossary import (
    apply_post_glossary,
    apply_source_normalizations,
    load_glossary,
    sanitize_hindi_tts_text,
    validate_target_script,
)
from dubpipe.utils.paths import get_repo_root


def test_load_hindi_glossary_and_tiers() -> None:
    rules = load_glossary(get_repo_root() / "configs" / "glossaries", "hi")
    assert rules.source_normalizations
    assert rules.post_replacements
    assert rules.latin_to_native

    norm_src = apply_source_normalizations("Nine o 'clock at the diner, I got an A.", rules)
    assert "o'clock" in norm_src
    assert "cafe" in norm_src
    assert "A grade" in norm_src

    fixed_post = apply_post_glossary("भाग दो के लिए पालन करें।", rules)
    assert "पार्ट टू" in fixed_post
    assert "फॉलो करो" in fixed_post


def test_sanitize_hindi_tts_text_and_script_check() -> None:
    rules = load_glossary(get_repo_root() / "configs" / "glossaries", "hi")
    cleaned = sanitize_hindi_tts_text("Follow करो और coffee पियो.", rules)
    assert "फॉलो" in cleaned
    assert "कॉफी" in cleaned
    assert cleaned.endswith("।")
    assert "Follow" not in cleaned
    assert "coffee" not in cleaned

    # Preserve ellipsis '...'
    ell = sanitize_hindi_tts_text("फिर... क्या हुआ?", rules)
    assert "..." in ell
    assert ell.endswith("?")

    ok, ratio = validate_target_script(cleaned, "hi")
    assert ok is True
    assert ratio > 0.9

    bad_ok, bad_ratio = validate_target_script("Hello world only English", "hi")
    assert bad_ok is False
    assert bad_ratio == 0.0

    ta_ok, ta_ratio = validate_target_script("வணக்கம் உலகம்", "ta")
    assert ta_ok is True
    assert ta_ratio > 0.9
