"""Offline unit tests for optional PRD-07 cloud plugins, guards, lang check, and providers CLI."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf
from typer.testing import CliRunner

from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError, MissingAPIKeyError
from dubpipe.models.manifest import ActingDirection, JobManifest, Segment, VoiceRef
from dubpipe.pipeline import s6_synthesize
from dubpipe.providers.base import ProviderDescriptor
from dubpipe.providers.cloud_base import HttpResponse
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.providers.translators.openai_api import OpenAITranslator
from dubpipe.providers.tts.cartesia_api import CartesiaTTSProvider
from dubpipe.providers.tts.elevenlabs_api import ElevenLabsTTSProvider
from dubpipe.providers.tts.sarvam_api import SarvamTTSProvider

runner = CliRunner()


def _wav_bytes(dur_sec: float = 0.5, sr: int = 24000) -> bytes:
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = 0.4 * np.sin(2.0 * np.pi * 240.0 * t)
    buf = io.BytesIO()
    sf.write(buf, sig, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


class _MockTransport:
    def __init__(
        self,
        json_responses: list[HttpResponse] | None = None,
        multipart_responses: list[HttpResponse] | None = None,
    ) -> None:
        self._json = list(json_responses or [])
        self._multi = list(multipart_responses or [])
        self.json_calls: list[dict[str, Any]] = []
        self.multi_calls: list[dict[str, Any]] = []

    def post_json(
        self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
    ) -> HttpResponse:
        self.json_calls.append(
            {"url": url, "headers": headers, "payload": payload, "timeout": timeout}
        )
        return self._json.pop(0)

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        data: dict[str, Any],
        files: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        self.multi_calls.append({"url": url, "headers": headers, "data": data, "timeout": timeout})
        return self._multi.pop(0)


@pytest.mark.parametrize(
    "tts_name",
    ["sarvam_api", "cartesia_api", "elevenlabs_api", "gemini_tts_api", "speechify_api"],
)
def test_default_config_blocks_all_cloud_tts_and_offline_blocks_all_cloud(tts_name: str) -> None:
    cfg = load_config()
    reg = create_default_registry(cfg)
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts(tts_name)

    off_cfg = load_config(offline=True)
    off_reg = create_default_registry(off_cfg)
    with pytest.raises(ExternalAPIBlockedError):
        off_reg.get_tts(tts_name)
    for tr_name in ("gemini_api", "openai_api"):
        with pytest.raises(ExternalAPIBlockedError):
            off_reg.get_translator(tr_name)


def test_openai_translator_mock_and_missing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = load_config()
    tx_empty = _MockTransport()
    tr_missing = OpenAITranslator(cfg, transport=tx_empty)
    seg = Segment(id=1, start_ms=0, end_ms=3000, source_text="Follow for part two.")
    with pytest.raises(MissingAPIKeyError):
        tr_missing.translate_segments([seg], "en", "hi", tmp_path)

    monkeypatch.setenv("OPENAI_API_KEY", "TEST_OA_SECRET_XYZ")
    content_obj = {
        "reel_genre_tone": "explainer",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "पार्ट टू के लिए फॉलो करो।",
                "emotion": "curious",
                "delivery_notes": "Crisp CTA.",
                "parler_caption": "Aman speaking animatedly.",
                "tts_direction": "Bright close-mic close",
                "exaggeration": 0.72,
                "cfg_weight": 0.0,
                "speaking_pace": "fast",
            }
        ],
    }
    envelope = {"choices": [{"message": {"content": json.dumps(content_obj, ensure_ascii=False)}}]}
    tx = _MockTransport(
        json_responses=[HttpResponse(200, envelope, json.dumps(envelope).encode("utf-8"), {})]
    )
    tr = OpenAITranslator(cfg, transport=tx)
    res = tr.translate_segments([seg], "en", "hi", tmp_path)
    assert len(res) == 1
    assert res[0].target_text == "पार्ट टू के लिए फॉलो करो।"
    assert tx.json_calls[0]["headers"]["Authorization"] == "Bearer TEST_OA_SECRET_XYZ"

    # rewrite_segments_shorter mock call
    short_env = {"choices": [{"message": {"content": json.dumps(content_obj, ensure_ascii=False)}}]}
    tx2 = _MockTransport(
        json_responses=[HttpResponse(200, short_env, json.dumps(short_env).encode("utf-8"), {})]
    )
    tr2 = OpenAITranslator(cfg, transport=tx2)
    rew = tr2.rewrite_segments_shorter([(seg, 12)], "en", "hi")
    assert len(rew) == 1 and len(tx2.json_calls) == 1


def test_sarvam_cartesia_elevenlabs_mock_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_wav = _wav_bytes(0.5)
    ref_wav = tmp_path / "ref.wav"
    ref_wav.write_bytes(raw_wav)
    cfg = load_config()
    cfg.execution.allow_external_tts = True
    acting = ActingDirection(emotion="curious", exaggeration=0.8, speaking_pace="fast")

    # Sarvam (missing key -> MissingAPIKeyError; set key -> valid WAV)
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    sp_missing = SarvamTTSProvider(cfg, transport=_MockTransport())
    with pytest.raises(MissingAPIKeyError):
        sp_missing.synthesize_segment(
            "नमस्ते।", "sarvam_speaker_anushka", "hi", tmp_path / "s.wav", tmp_path
        )
    monkeypatch.setenv("SARVAM_API_KEY", "TEST_SARVAM_KEY")
    sb = {"audios": [base64.b64encode(raw_wav).decode("ascii")]}
    s_tx = _MockTransport(
        json_responses=[HttpResponse(200, sb, json.dumps(sb).encode("utf-8"), {})]
    )
    sp = SarvamTTSProvider(cfg, transport=s_tx)
    vid_s = sp.prepare_voice(ref_wav, None, tmp_path)
    dur_s = sp.synthesize_segment("नमस्ते।", vid_s, "mr", tmp_path / "s.wav", tmp_path, acting=acting)
    assert 450 <= dur_s <= 550 and s_tx.json_calls[0]["payload"]["target_language_code"] == "mr-IN"

    # Cartesia
    monkeypatch.setenv("CARTESIA_API_KEY", "TEST_CARTESIA_KEY")
    c_body = {"id": "cart_voice_1"}
    c_tx = _MockTransport(
        json_responses=[HttpResponse(200, None, raw_wav, {"content-type": "audio/wav"})],
        multipart_responses=[HttpResponse(200, c_body, json.dumps(c_body).encode("utf-8"), {})],
    )
    cp = CartesiaTTSProvider(cfg, transport=c_tx)
    vid_c = cp.prepare_voice(ref_wav, None, tmp_path)
    dur_c = cp.synthesize_segment(
        "வணக்கம்.", vid_c, "ta", tmp_path / "c.wav", tmp_path, acting=acting
    )
    assert vid_c == "cart_voice_1" and 450 <= dur_c <= 550

    # ElevenLabs
    monkeypatch.setenv("ELEVENLABS_API_KEY", "TEST_EL_KEY")
    e_body = {"voice_id": "el_voice_1"}
    e_tx = _MockTransport(
        json_responses=[HttpResponse(200, None, raw_wav, {"content-type": "audio/wav"})],
        multipart_responses=[HttpResponse(200, e_body, json.dumps(e_body).encode("utf-8"), {})],
    )
    ep = ElevenLabsTTSProvider(cfg, transport=e_tx)
    vid_e = ep.prepare_voice(ref_wav, None, tmp_path)
    dur_e = ep.synthesize_segment("नमस्ते।", vid_e, "hi", tmp_path / "e.wav", tmp_path, acting=acting)
    assert vid_e == "el_voice_1" and 450 <= dur_e <= 550


def test_s6_unsupported_language_fails_fast_and_providers_cli(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.execution.allow_external_tts = False
    ref = tmp_path / "work" / "voice_ref.wav"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_bytes(_wav_bytes(0.5))

    class _HiOnlyTTS:
        descriptor = ProviderDescriptor(
            name="indic_parler_local",
            kind="tts",
            is_external=False,
            supported_langs=("hi",),
            license_note="test",
        )

        def prepare_voice(self, *args: Any, **kwargs: Any) -> str:
            raise AssertionError("Should fail fast before prepare_voice")

        def synthesize_segment(self, *args: Any, **kwargs: Any) -> int:
            raise AssertionError("Should fail fast")

    class _CompatTTS:
        descriptor = ProviderDescriptor(
            name="sarvam_api",
            kind="tts",
            is_external=True,
            supported_langs=("hi", "mr", "ta"),
            license_note="test",
        )

        def prepare_voice(self, *args: Any, **kwargs: Any) -> str:
            return "v"

        def synthesize_segment(self, *args: Any, **kwargs: Any) -> int:
            return 100

    reg = ProviderRegistry(cfg)
    reg.register_tts(_HiOnlyTTS.descriptor, lambda _c: _HiOnlyTTS())
    reg.register_tts(_CompatTTS.descriptor, lambda _c: _CompatTTS())
    manifest = JobManifest(
        job_id="lang_guard",
        input_video="v.mp4",
        target_lang="ta",
        consent_confirmed=True,
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Ref.",
            start_ms=0,
            end_ms=500,
        ),
        segments=[Segment(id=1, start_ms=0, end_ms=1000, source_text="Hi", target_text="வணக்கம்.")],
    )
    manifest.segments[0].status.translation = "completed"
    with pytest.raises(DubPipeError, match="sarvam_api"):
        s6_synthesize.run_synthesize(manifest, tmp_path, cfg, registry=reg)

    res = runner.invoke(app, ["providers"], env={"COLUMNS": "180"})
    assert res.exit_code == 0
    for name in (
        "gemini_api",
        "nllb_local",
        "openai_api",
        "sarvam_api",
        "cartesia_api",
        "elevenlabs_api",
    ):
        assert name in res.output
    assert "blocked" in res.output

    res_off = runner.invoke(app, ["providers", "--offline"], env={"COLUMNS": "180"})
    assert res_off.exit_code == 0
    assert "gemini_api" in res_off.output and "blocked" in res_off.output
