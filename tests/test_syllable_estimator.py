"""Unit tests for Devanagari/Tamil akshara estimation and duration overflow risk."""

from __future__ import annotations

from dubpipe.quality.syllable_estimator import (
    count_devanagari_aksharas,
    count_tamil_aksharas,
    estimate_aksharas,
    estimate_duration_and_risk,
)


def test_devanagari_akshara_counts() -> None:
    assert count_devanagari_aksharas("नमस्ते") == 3
    assert count_devanagari_aksharas("अनुशासन") == 5
    assert count_devanagari_aksharas("कंसिस्टेंसी") == 4
    assert count_devanagari_aksharas("ज़्यादातर") == 4


def test_tamil_akshara_counts() -> None:
    # தமிழ் = த(1) + மி(2) + ழ்(skip) -> 2; வணக்கம் = வ(1)+ண(2)+க்(skip)+க(3)+ம்(skip) -> 3
    assert count_tamil_aksharas("தமிழ்") == 2
    assert count_tamil_aksharas("வணக்கம்") == 3


def test_estimate_aksharas_mixed_and_overflow_risk() -> None:
    assert estimate_aksharas("नमस्ते दुनिया!", lang="hi") == 6
    assert estimate_aksharas("वணக்கம்", lang="ta") == 3
    assert estimate_aksharas("Part 2", lang="hi") >= 2

    safe = estimate_duration_and_risk(aksharas=10, slot_ms=2500, aksharas_per_sec=5.0)
    assert safe["estimated_duration_ms"] == 2000
    assert safe["overflow_risk"] is False

    overflow = estimate_duration_and_risk(aksharas=20, slot_ms=2000, aksharas_per_sec=5.0)
    assert overflow["estimated_duration_ms"] == 4000
    assert overflow["required_stretch"] == 2.0
    assert overflow["overflow_risk"] is True
