"""Offline unit tests for SpeechifyTTSProvider, SSML builder, and SpeechifyErrorClassifier."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

from dubpipe.api_key_rotator.classifiers import SpeechifyErrorClassifier
from dubpipe.api_key_rotator.models import ProviderCallError
from dubpipe.config import load_config
from dubpipe.exceptions import ExternalAPIBlockedError
from dubpipe.models.manifest import ActingDirection
from dubpipe.providers.cloud_base import HttpResponse
from dubpipe.providers.registry import create_default_registry
from dubpipe.providers.tts.speechify_api import (
    SPEECHIFY_TTS_DESCRIPTOR,
    SpeechifyTTSProvider,
    apply_tts_pronunciation_fixes,
    build_speechify_ssml,
)


def _wav_b64(dur_sec: float = 0.8, sr: int = 24000) -> str:
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = 0.4 * np.sin(2.0 * np.pi * 240.0 * t)
    buf = io.BytesIO()
    sf.write(buf, sig, sr, format="WAV", subtype="PCM_16")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _MockTransport:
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

    def post_multipart(self, *args: Any, **kwargs: Any) -> HttpResponse:
        raise NotImplementedError


def test_default_blocks_speechify_and_ssml_uses_supported_tags_only() -> None:
    cfg = load_config()
    reg = create_default_registry(cfg)
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts("speechify_api")

    ssml = build_speechify_ssml(
        "Calling, buddy... <check> & wait—now!",
        ActingDirection(emotion="horror", tts_direction="chilling dread", speaking_pace="slow"),
    )
    assert ssml.startswith("<speak><prosody ")
    assert "speechify:style" not in ssml
    assert '<break time="220ms"/>' in ssml
    assert "wait, now!" in ssml
    assert "&lt;check&gt; &amp;" in ssml
    assert 'volume="soft"' in ssml


def test_speechify_provider_decodes_wav_and_classifier_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPEECHIFY_API_KEY", "TEST_SP_SECRET")
    cfg = load_config()
    cfg.execution.allow_external_tts = True
    body = {"audio_data": _wav_b64(0.8), "billable_characters_count": 42}
    tx = _MockTransport([HttpResponse(200, body, json.dumps(body).encode("utf-8"), {})])
    provider = SpeechifyTTSProvider(cfg, transport=tx)
    assert provider.descriptor == SPEECHIFY_TTS_DESCRIPTOR

    vid = provider.prepare_voice(tmp_path / "unused.wav", None, tmp_path)
    assert vid == "speechify_preset_aadi"

    out_wav = tmp_path / "sp_out.wav"
    dur_ms = provider.synthesize_segment(
        "What if कल सुबह कुछ crazy हो जाए?",
        vid,
        "hi",
        out_wav,
        tmp_path,
        acting=ActingDirection(emotion="curious", speaking_pace="normal"),
        segment_id=1,
        cache_hash="abc123",
    )
    assert 750 <= dur_ms <= 850
    assert out_wav.is_file()
    assert out_wav.with_suffix(".meta.json").is_file()
    assert tx.calls[0]["headers"]["Authorization"] == "Bearer TEST_SP_SECRET"
    assert tx.calls[0]["payload"]["model"] == "simba-3.5"
    assert tx.calls[0]["payload"]["voice_id"] == "aadi"

    cls = SpeechifyErrorClassifier()
    quota_err = ProviderCallError("429", status_code=429, body_text="monthly character limit")
    assert cls.classify(quota_err, model_name="simba-3.5").category == "BILLING_EXHAUSTED"
    rpm_err = ProviderCallError("429", status_code=429, headers={"retry-after": "12"})
    assert cls.classify(rpm_err, model_name="simba-3.5").category == "RATE_LIMIT_BURST"


def test_speechify_pronunciation_fixes_and_stage5_genre_guide() -> None:
    from dubpipe.providers.translators.gemini_api import _build_system_prompt

    fixes = {"Diner": "डाइनर", "Mayor": "मेयर", "Grandma": "ग्रैंडमा", "Sweater": "स्वेटर"}
    sample = "Diner के बाहर Mayor ने Grandma का Sweater देखा!"
    fixed = apply_tts_pronunciation_fixes(sample, fixes)
    assert fixed == "डाइनर के बाहर मेयर ने ग्रैंडमा का स्वेटर देखा!"
    assert apply_tts_pronunciation_fixes("Normal town story.", fixes) == "Normal town story."

    prompt = _build_system_prompt("hi", "light_hinglish")
    assert "what_if_explainer" in prompt
    assert "folklore_suspense_fable" in prompt
    assert "finance_scam_thriller" in prompt
    assert "BANNED WORDS:" in prompt
    assert "ग्रैमा" in prompt
