"""Offline unit tests for approved voice catalog (alec excluded) and auto-casting."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dubpipe.config import load_config
from dubpipe.models.manifest import JobManifest, ProsodyMetrics, Segment, VoiceCasting
from dubpipe.providers.cloud_base import HttpResponse
from dubpipe.providers.translators.gemini_api import GeminiTranslator
from dubpipe.providers.tts.voice_catalog import (
    get_allowed_voices,
    resolve_tts_voice,
    validate_voice_choice,
)
from dubpipe.utils.paths import get_repo_root


class _MockTx:
    def __init__(self, resp: HttpResponse) -> None:
        self._resp = resp
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
    ) -> HttpResponse:
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        return self._resp

    def post_multipart(self, *args: Any, **kwargs: Any) -> HttpResponse:
        raise NotImplementedError


def test_alec_excluded_and_auto_voice_resolution() -> None:
    assert "alec" not in get_allowed_voices("speechify")
    assert validate_voice_choice("speechify", "alec") is None
    assert validate_voice_choice("speechify", "Aamir") == "aamir"
    assert validate_voice_choice("gemini", "zubenelgenubi") == "Zubenelgenubi"

    m_cast = JobManifest(
        job_id="j1",
        input_video="v.mp4",
        voice_casting=VoiceCasting(
            genre_tone="horror suspense",
            gemini_voice="Zubenelgenubi",
            speechify_voice="alec",  # excluded -> must fall back cleanly
            reason="Warm tense pacing",
        ),
    )
    assert resolve_tts_voice("gemini_tts_api", "auto", m_cast) == (
        "Zubenelgenubi",
        "Warm tense pacing",
    )
    sp_voice, sp_reason = resolve_tts_voice("speechify_api", "auto", m_cast)
    assert sp_voice == "alok"  # horror_story genre default
    assert sp_reason is not None and "horror_story" in sp_reason

    # Explicit voice overrides auto-casting untouched
    assert resolve_tts_voice("gemini_tts_api", "Orus", m_cast) == ("Orus", None)
    assert resolve_tts_voice("speechify_api", "aamir", m_cast) == ("aamir", None)


def test_gemini_translator_records_voice_casting_and_blocks_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_CAST_KEY")
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    body = {
        "reel_genre_tone": "horror suspense",
        "recommended_gemini_voice": "Zubenelgenubi",
        "recommended_speechify_voice": "alec",
        "voice_selection_reason": "Deep warm suspense storytelling.",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "हर रात वो एक इंच पास आता है।",
                "emotion": "dread",
                "delivery_notes": "Low steady tension.",
                "parler_caption": "Aman speaking slowly with fearful tension.",
                "tts_direction": "Hushed low-chest dread",
                "exaggeration": 0.7,
                "cfg_weight": 0.0,
                "speaking_pace": "slow",
            }
        ],
    }
    env = {"candidates": [{"content": {"parts": [{"text": json.dumps(body, ensure_ascii=False)}]}}]}
    tx = _MockTx(HttpResponse(200, env, json.dumps(env).encode("utf-8"), {}))
    tr = GeminiTranslator(cfg, transport=tx)
    segs = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=3000,
            source_text="Every night it moves an inch closer.",
            prosody=ProsodyMetrics(rms_dbfs=-20.0, syllables_per_sec=3.2),
        )
    ]
    tr.translate_segments(segs, "en", "hi", tmp_path, style="light_hinglish")
    assert tr.last_voice_casting is not None
    assert tr.last_voice_casting.gemini_voice == "Zubenelgenubi"
    assert tr.last_voice_casting.speechify_voice is None  # alec rejected by allowlist
    sys_text = tx.calls[0]["payload"]["systemInstruction"]["parts"][0]["text"]
    assert "VOICE CASTING CATALOG" in sys_text
    assert "alec" not in sys_text.lower()
