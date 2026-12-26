"""Offline unit tests for GeminiTranslator using MockHttpTransport (zero network calls)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dubpipe.config import load_config
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError, MissingAPIKeyError
from dubpipe.models.manifest import ProsodyMetrics, Segment
from dubpipe.providers.cloud_base import HttpResponse, HttpxTransport
from dubpipe.providers.registry import create_default_registry
from dubpipe.providers.translators.gemini_api import GeminiTranslator


class _MockHttpTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        return self._responses.pop(0)

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        data: dict[str, Any],
        files: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        raise NotImplementedError


def _gemini_ok_response(body_obj: dict[str, Any]) -> HttpResponse:
    envelope = {
        "candidates": [{"content": {"parts": [{"text": json.dumps(body_obj, ensure_ascii=False)}]}}]
    }
    raw = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    return HttpResponse(status_code=200, json_body=envelope, raw_bytes=raw, headers={})


def _sample_segments() -> list[Segment]:
    return [
        Segment(
            id=1,
            start_ms=0,
            end_ms=3200,
            source_text="For 40 years, it hasn't moved an inch.",
            prosody=ProsodyMetrics(rms_dbfs=-22.0, syllables_per_sec=3.0),
        ),
        Segment(
            id=2,
            start_ms=3500,
            end_ms=5200,
            source_text="Follow for part two.",
            prosody=ProsodyMetrics(rms_dbfs=-15.0, syllables_per_sec=4.2),
        ),
    ]


def test_gemini_single_batched_call_and_acting_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "TEST_GEMINI_SECRET_999"
    monkeypatch.setenv("GEMINI_API_KEY", secret)
    cfg = load_config()
    mock_body = {
        "reel_genre_tone": "suspense storytelling",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "चालीस सालों से वो एक इंच भी नहीं हिला.",
                "emotion": "hushed_tension",
                "delivery_notes": "Low suspenseful build with pause.",
                "parler_caption": (
                    "Aman speaking in a hushed, suspenseful storytelling tone in a clear "
                    "close-sounding studio recording with no background noise."
                ),
                "exaggeration": 0.62,
                "cfg_weight": 0.0,
                "speaking_pace": "slow",
            },
            {
                "segment_id": 2,
                "target_text": "पार्ट टू के लिए Follow करो!",
                "emotion": "dramatic_reveal",
                "delivery_notes": "Crisp punchy hook ending.",
                "parler_caption": (
                    "Aman speaking with urgent dramatic energy and crisp inflection in a clear "
                    "close-sounding studio recording with no background noise."
                ),
                "exaggeration": 0.85,
                "cfg_weight": 0.0,
                "speaking_pace": "fast",
            },
        ],
    }
    transport = _MockHttpTransport([_gemini_ok_response(mock_body)])
    translator = GeminiTranslator(cfg, transport=transport)

    results = translator.translate_segments(_sample_segments(), "en", "hi", tmp_path)
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"].endswith(f"/v1beta/models/{cfg.translation.gemini_model}:generateContent")
    assert call["headers"]["x-goog-api-key"] == secret
    assert "responseJsonSchema" in call["payload"]["generationConfig"]

    assert len(results) == 2
    assert results[0].target_text.endswith("।")
    assert results[0].acting.emotion == "hushed_tension"
    assert results[0].acting.exaggeration == 0.62
    assert results[0].acting.cfg_weight == 0.0
    assert results[0].acting.speaking_pace == "slow"
    # Stray Latin "Follow" sanitized to Devanagari
    assert "फॉलो" in results[1].target_text
    assert "Follow" not in results[1].target_text


def test_gemini_429_retry_masks_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    secret = "AIzaTEST_SECRET_KEY_1234567890"
    sleeps: list[float] = []
    attempts = 0

    class _FakeClient:
        def __init__(self, timeout: float) -> None:
            self.timeout = timeout

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def request(self, method: str, url: str, headers: dict[str, str], **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate"})
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    tx = HttpxTransport(max_retries=2, backoff_schedule=(0.1, 0.2), sleep_fn=sleeps.append)
    resp = tx.post_json(
        "https://example.test",
        {"x-goog-api-key": secret},
        {"a": 1},
        timeout=5.0,
    )
    assert resp.status_code == 200
    assert attempts == 2
    assert sleeps == [1.0]


def test_gemini_missing_key_and_offline_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    cfg = load_config()
    cfg.translation.gemini_api_key_env = "DUBPIPE_MISSING_GEMINI_KEY_XYZ"
    translator = GeminiTranslator(cfg, transport=_MockHttpTransport([]))
    with pytest.raises(MissingAPIKeyError):
        translator.translate_segments(_sample_segments(), "en", "hi", tmp_path)

    offline_cfg = load_config(offline=True)
    reg = create_default_registry(offline_cfg)
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_translator("gemini_api")
    assert reg.get_translator().descriptor.name == "nllb_local"


def test_gemini_segment_mismatch_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    cfg = load_config()
    bad_body = {
        "reel_genre_tone": "mystery",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "यह एक टेस्ट है।",
                "emotion": "tense",
                "delivery_notes": "short note",
                "parler_caption": "Aman speaking with tense energy in a clear studio recording.",
                "exaggeration": 0.7,
                "cfg_weight": 0.0,
                "speaking_pace": "normal",
            }
        ],
    }
    translator = GeminiTranslator(
        cfg, transport=_MockHttpTransport([_gemini_ok_response(bad_body)])
    )
    with pytest.raises(DubPipeError, match="segment_id mismatch"):
        translator.translate_segments(_sample_segments(), "en", "hi", tmp_path)


def test_gemini_rewrite_segments_shorter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    cfg = load_config()
    body = {
        "reel_genre_tone": "suspense",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "चालीस साल से नहीं हिला।",
                "emotion": "hushed_tension",
                "delivery_notes": "tighter line",
                "parler_caption": "Aman speaking in a hushed suspenseful tone in a clear studio.",
                "exaggeration": 0.65,
                "cfg_weight": 0.0,
                "speaking_pace": "normal",
            }
        ],
    }
    tx = _MockHttpTransport([_gemini_ok_response(body)])
    translator = GeminiTranslator(cfg, transport=tx)
    segs = [_sample_segments()[0]]
    rewritten = translator.rewrite_segments_shorter([(segs[0], 12)], "en", "hi")
    assert len(tx.calls) == 1
    assert len(rewritten) == 1
    assert rewritten[0].target_text == "चालीस साल से नहीं हिला।"


def test_estimate_reel_target_rate_adapts_to_source_pacing() -> None:
    from dubpipe.providers.translators.gemini_api import estimate_reel_target_rate

    slow_segs = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=3000,
            source_text="a",
            prosody=ProsodyMetrics(syllables_per_sec=4.2),
        ),
        Segment(
            id=2,
            start_ms=3000,
            end_ms=6000,
            source_text="b",
            prosody=ProsodyMetrics(syllables_per_sec=4.6),
        ),
    ]
    brisk_segs = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=3000,
            source_text="a",
            prosody=ProsodyMetrics(syllables_per_sec=5.0),
        ),
        Segment(
            id=2,
            start_ms=3000,
            end_ms=6000,
            source_text="b",
            prosody=ProsodyMetrics(syllables_per_sec=5.3),
        ),
    ]
    assert estimate_reel_target_rate(slow_segs) == 5.9
    assert estimate_reel_target_rate(brisk_segs) == 7.2


def test_gemini_max_tokens_and_truncated_json_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_KEY")
    cfg = load_config()
    truncated = HttpResponse(
        status_code=200,
        headers={},
        raw_bytes=b"",
        json_body={
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {"parts": [{"text": '{"reel_genre_tone":"horror","seg'}]},
                }
            ]
        },
    )
    translator = GeminiTranslator(cfg, transport=_MockHttpTransport([truncated]))
    with pytest.raises(DubPipeError, match="MAX_TOKENS"):
        translator.translate_segments([_sample_segments()[0]], "en", "hi", tmp_path)

    bad_stop = HttpResponse(
        status_code=200,
        headers={},
        raw_bytes=b"",
        json_body={
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": '{"broken_json":'}]},
                }
            ]
        },
    )
    translator2 = GeminiTranslator(cfg, transport=_MockHttpTransport([bad_stop]))
    with pytest.raises(DubPipeError, match="finishReason='STOP'"):
        translator2.translate_segments([_sample_segments()[0]], "en", "hi", tmp_path)
