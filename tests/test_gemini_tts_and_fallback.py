"""Offline tests for multimodal Gemini dubbing, Gemini TTS, paragraph mode, and 3B->3A fallback."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError
from dubpipe.models.manifest import (
    ActingDirection,
    JobManifest,
    ProsodyMetrics,
    Segment,
    VoiceRef,
)
from dubpipe.pipeline import s6_synthesize
from dubpipe.providers.base import TTSSegmentRequest, TTSSegmentResult
from dubpipe.providers.cloud_base import HttpResponse
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.providers.translators.gemini_api import GeminiTranslator
from dubpipe.providers.tts import (
    GEMINI_TTS_DESCRIPTOR,
    INDIC_PARLER_DESCRIPTOR,
    GeminiTTSProvider,
)
from dubpipe.providers.tts.clip_utils import compute_tts_cache_hash, write_meta_atomic
from dubpipe.utils.paths import get_repo_root


def _tone_pcm16_b64(dur_sec: float = 1.0, sr: int = 24000, pauses: int = 0) -> str:
    def _tone(d: float) -> np.ndarray:
        t = np.linspace(0.0, d, int(round(sr * d)), endpoint=False)
        return 0.4 * np.sin(2.0 * np.pi * 240.0 * t)

    if pauses > 0:
        parts: list[np.ndarray] = []
        for idx in range(pauses + 1):
            parts.append(_tone(dur_sec))
            if idx < pauses:
                parts.append(np.zeros(int(round(sr * 0.35)), dtype=np.float64))
        sig = np.concatenate(parts, axis=0)
    else:
        sig = _tone(dur_sec)

    pcm16 = np.clip(sig * 32767.0, -32768, 32767).astype("<i2").tobytes()
    return base64.b64encode(pcm16).decode("ascii")


def _write_wav(path: Path, dur_sec: float = 1.5, sr: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sf.write(str(path), 0.4 * np.sin(2.0 * np.pi * 220.0 * t), sr, subtype="PCM_24")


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
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        data: dict[str, Any],
        files: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        raise NotImplementedError


def _gemini_tts_ok(b64_pcm: str, mime: str = "audio/L16;codec=pcm;rate=24000") -> HttpResponse:
    body = {
        "candidates": [
            {"content": {"parts": [{"inlineData": {"mimeType": mime, "data": b64_pcm}}]}}
        ]
    }
    return HttpResponse(
        status_code=200,
        json_body=body,
        raw_bytes=json.dumps(body).encode("utf-8"),
        headers={},
    )


class _FakeParlerFallback:
    descriptor = INDIC_PARLER_DESCRIPTOR

    def __init__(self) -> None:
        self.batched_ids: list[list[int]] = []

    def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
        return "parler_fb_voice"

    def synthesize_batch(
        self,
        requests: list[TTSSegmentRequest],
        voice_id: str,
        language: str,
        workspace_dir: Path,
    ) -> list[TTSSegmentResult]:
        self.batched_ids.append([r.segment_id for r in requests])
        out: list[TTSSegmentResult] = []
        for req in requests:
            out_wav = Path(req.out_wav)
            _write_wav(out_wav, dur_sec=1.0)
            write_meta_atomic(
                out_wav.with_suffix(".meta.json"),
                {
                    "segment_id": req.segment_id,
                    "cache_hash": req.cache_hash,
                    "sample_rate": 24000,
                    "raw_duration_ms": 1000,
                },
            )
            out.append(
                TTSSegmentResult(
                    segment_id=req.segment_id,
                    wav_path=str(out_wav),
                    cache_hash=req.cache_hash,
                    sample_rate=24000,
                    raw_duration_ms=1000,
                )
            )
        return out

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
    ) -> int:
        raise NotImplementedError


def _make_job(job_dir: Path) -> JobManifest:
    _write_wav(job_dir / "work" / "voice_ref.wav", dur_sec=2.0)
    manifest = JobManifest(
        job_id=job_dir.name,
        input_video="reel.mp4",
        consent_confirmed=True,
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Reference sentence.",
            start_ms=0,
            end_ms=2000,
            duration_ms=2000,
        ),
        segments=[
            Segment(
                id=1,
                start_ms=0,
                end_ms=2000,
                source_text="Wait a second.",
                target_text="एक सेकंड रुको।",
                acting=ActingDirection(
                    emotion="whisper_dread",
                    tts_direction="Low hushed dread, slight breathy whisper",
                    speaking_pace="slow",
                ),
            ),
            Segment(
                id=2,
                start_ms=2200,
                end_ms=4200,
                source_text="That giant moved.",
                target_text="वो जायंट हिला।",
                acting=ActingDirection(
                    emotion="shock",
                    tts_direction="Sharp intake of breath, tense reveal",
                    speaking_pace="normal",
                ),
            ),
        ],
    )
    for seg in manifest.segments:
        seg.status.translation = "completed"
    return manifest


def test_default_blocks_gemini_tts_and_offline_forces_local() -> None:
    default_cfg = load_config()
    reg = create_default_registry(default_cfg)
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts("gemini_tts_api")

    expr_path = get_repo_root() / "configs" / "expressive_gemini.yaml"
    expr_cfg = load_config(expr_path)
    assert expr_cfg.execution.allow_external_tts is True
    assert expr_cfg.tts.provider == "gemini_tts_api"
    assert expr_cfg.tts.fallback_provider is None
    assert expr_cfg.tts.synthesis_strategy == "paragraph_mode"

    offline_expr = load_config(expr_path, offline=True)
    assert offline_expr.execution.allow_external_tts is False
    assert offline_expr.execution.allow_external_translation is False
    assert offline_expr.tts.provider == "indic_parler_local"
    assert create_default_registry(offline_expr).get_tts().descriptor.name == "indic_parler_local"


def test_multimodal_gemini_attaches_inline_audio_and_parses_tts_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_MULTIMODAL_KEY")
    mp3_path = tmp_path / "vocals.mp3"
    mp3_path.write_bytes(b"FAKE_MP3_BYTES_FOR_UNIT_TEST")

    cfg = load_config()
    body = {
        "reel_genre_tone": "eerie urban legend",
        "segments": [
            {
                "segment_id": 1,
                "target_text": "उस टाउन में एक दैत्य रहता था।",
                "emotion": "whisper_dread",
                "delivery_notes": "Near-whisper suspense",
                "parler_caption": (
                    "Aman speaking very slowly in a low-pitched whispering tone in a clear "
                    "close-sounding studio recording with no background noise."
                ),
                "tts_direction": "Hushed breathless dread; drop pitch sharply on the final word.",
                "exaggeration": 0.78,
                "cfg_weight": 0.0,
                "speaking_pace": "slow",
            }
        ],
    }
    env = {"candidates": [{"content": {"parts": [{"text": json.dumps(body, ensure_ascii=False)}]}}]}
    tx = _MockTransport(
        [HttpResponse(200, env, json.dumps(env, ensure_ascii=False).encode("utf-8"), {})]
    )
    translator = GeminiTranslator(cfg, transport=tx)
    seg = Segment(
        id=1,
        start_ms=0,
        end_ms=3000,
        source_text="A giant lived in that town.",
        prosody=ProsodyMetrics(rms_dbfs=-24.0, syllables_per_sec=2.9),
    )
    results = translator.translate_segments([seg], "en", "hi", tmp_path, audio_path=mp3_path)

    parts = tx.calls[0]["payload"]["contents"][0]["parts"]
    assert parts[0]["inlineData"]["mimeType"] == "audio/mp3"
    assert base64.b64decode(parts[0]["inlineData"]["data"]) == b"FAKE_MP3_BYTES_FOR_UNIT_TEST"
    # Glossary post-replacement fixes forced textbook Hindi "दैत्य" -> urban Hinglish "जायंट"
    assert "जायंट" in results[0].target_text
    assert "दैत्य" not in results[0].target_text
    assert results[0].acting.tts_direction == (
        "Hushed breathless dread; drop pitch sharply on the final word."
    )


def test_gemini_tts_paragraph_mode_slices_and_caches_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_TTS_KEY")
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    tx = _MockTransport([_gemini_tts_ok(_tone_pcm16_b64(dur_sec=1.0, pauses=1))])
    gem_tts = GeminiTTSProvider(cfg, transport=tx)

    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: gem_tts)
    reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: _FakeParlerFallback())

    job_dir = tmp_path / "job_gem_para"
    manifest = _make_job(job_dir)
    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)

    # Single scene-grouped API call for both contiguous segments!
    assert len(tx.calls) == 1
    assert "responseModalities" in tx.calls[0]["payload"]["generationConfig"]
    assert manifest.telemetry["synthesize"].provider == "gemini_tts_api"
    assert manifest.telemetry["synthesize"].device_used == "cloud"
    assert manifest.telemetry["synthesize"].fallback_used is False
    assert all(s.status.tts == "completed" and s.actual_ms is not None for s in manifest.segments)

    # Changing tts_direction changes the acting-aware cache hash
    a1 = ActingDirection(emotion="tense", tts_direction="whisper")
    a2 = ActingDirection(emotion="tense", tts_direction="urgent shout")
    h1 = compute_tts_cache_hash(
        provider_name="gemini_tts_api",
        model_id=cfg.tts.gemini_tts_model,
        voice_id="gemini_preset_charon",
        language="hi",
        target_text="एक सेकंड।",
        acting=a1,
    )
    h2 = compute_tts_cache_hash(
        provider_name="gemini_tts_api",
        model_id=cfg.tts.gemini_tts_model,
        voice_id="gemini_preset_charon",
        language="hi",
        target_text="एक सेकंड।",
        acting=a2,
    )
    assert h1 != h2


def test_gemini_tts_failure_falls_back_to_local_parler_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "TEST_TTS_FAIL_KEY")
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    cfg.tts.fallback_provider = "indic_parler_local"

    class _FailingGeminiTTS:
        descriptor = GEMINI_TTS_DESCRIPTOR

        def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
            return "gemini_preset_charon"

        def synthesize_paragraph(self, *args: Any, **kwargs: Any) -> int:
            raise DubPipeError("Gemini TTS API request failed (HTTP 429): quota exceeded")

        def synthesize_segment(self, *args: Any, **kwargs: Any) -> int:
            raise DubPipeError("Gemini TTS API request failed (HTTP 429): quota exceeded")

    fb = _FakeParlerFallback()
    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: _FailingGeminiTTS())
    reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: fb)

    job_dir = tmp_path / "job_fb"
    manifest = _make_job(job_dir)
    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)

    assert fb.batched_ids == [[1, 2]]
    assert all(s.status.tts == "completed" for s in manifest.segments)
    tel = manifest.telemetry["synthesize"]
    assert tel.provider == "indic_parler_local"
    assert tel.fallback_used is True
    assert tel.fallback_reason is not None
    assert "429" in tel.fallback_reason
    assert "TEST_TTS_FAIL_KEY" not in tel.fallback_reason


def test_gemini_tts_honest_models_used_and_gemini3_bare_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dubpipe.providers.tts.gemini_tts_api import _build_paragraph_prompt, _build_segment_prompt

    monkeypatch.setenv("GEMINI_API_KEY", "TEST_HONEST_KEY")
    cfg = load_config(get_repo_root() / "configs" / "compare_gemini.yaml")
    job_dir = tmp_path / "job_honest"
    manifest = _make_job(job_dir)
    reqs = [
        TTSSegmentRequest(
            segment_id=1,
            text="एक सेकंड रुको।",
            out_wav=str(job_dir / "work" / "segs" / "seg_001_raw.wav"),
            cache_hash="h1",
            acting=ActingDirection(emotion="tense", tts_direction="Hushed low-chest dread"),
        )
    ]
    assert (
        _build_segment_prompt("हेलो।", reqs[0].acting, "hi", model_name="gemini-3.8-flash-tts")
        == "हेलो।"
    )
    assert "Notes:" not in _build_paragraph_prompt(reqs, "hi", model_name="gemini-3.8-flash-tts")
    assert "Direction:" in _build_segment_prompt(
        "हेलो।", reqs[0].acting, "hi", model_name="gemini-2.5-flash-preview-tts"
    )
    assert "Notes:" in _build_paragraph_prompt(
        reqs, "hi", model_name="gemini-2.5-flash-preview-tts"
    )

    class _StepDownGeminiTTS:
        descriptor = GEMINI_TTS_DESCRIPTOR

        def __init__(self) -> None:
            self.models_used: list[str] = []
            self.model_fallback_reasons: list[str] = []

        def reset_usage_tracking(self) -> None:
            self.models_used.clear()
            self.model_fallback_reasons.clear()

        def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
            return "gemini_preset_fenrir"

        def synthesize_paragraph(
            self,
            requests: list[TTSSegmentRequest],
            voice_id: str,
            language: str,
            workspace_dir: Path,
            out_wav: Path,
            **kwargs: Any,
        ) -> int:
            del voice_id, language, workspace_dir, kwargs
            sr = 24000
            t = np.linspace(0.0, 1.0, sr, endpoint=False)
            sig = np.concatenate(
                [
                    0.4 * np.sin(2.0 * np.pi * 240.0 * t),
                    np.zeros(int(0.35 * sr)),
                    0.4 * np.sin(2.0 * np.pi * 240.0 * t),
                ]
            )
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(out_wav), sig, sr, subtype="PCM_24")
            self.models_used.extend(["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"])
            self.model_fallback_reasons.append(
                "model stepped gemini-3.8-flash-tts -> gemini-3.8-flash-lite-tts"
            )
            return int(round((sig.size / sr) * 1000.0))

        def synthesize_segment(self, *args: Any, **kwargs: Any) -> int:
            raise NotImplementedError

    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: _StepDownGeminiTTS())
    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)
    tel = manifest.telemetry["synthesize"]
    assert tel.model_id == "gemini-3.8-flash-tts,gemini-3.8-flash-lite-tts"
    assert tel.fallback_used is True
    assert tel.fallback_reason is not None
    assert "gemini-3.8-flash-lite-tts" in tel.fallback_reason


def test_gemini_tts_empty_candidate_retries_cleanly_via_rotator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dubpipe.api_key_rotator.rotator import CyclicKeyRotator

    monkeypatch.setenv("GEMINI_API_KEY_1", "TEST_EMPTY_K1")
    monkeypatch.setenv("GEMINI_API_KEY_2", "TEST_EMPTY_K2")
    cfg = load_config(get_repo_root() / "configs" / "compare_gemini.yaml")
    rot = CyclicKeyRotator(
        tmp_path / "rot_empty.db",
        secret_resolver={
            "GEMINI_API_KEY_1": "TEST_EMPTY_K1",
            "GEMINI_API_KEY_2": "TEST_EMPTY_K2",
        }.get,
        sleep_fn=lambda _s: None,
    )
    rot.sync_provider_keys(
        "gemini",
        env={"GEMINI_API_KEY_1": "TEST_EMPTY_K1", "GEMINI_API_KEY_2": "TEST_EMPTY_K2"},
    )
    # 1st call returns HTTP 200 with flaky finishReason='SAFETY' and no content; 2nd returns PCM
    empty_body = {"candidates": [{"finishReason": "SAFETY"}]}
    empty_resp = HttpResponse(200, empty_body, json.dumps(empty_body).encode("utf-8"), {})
    tx = _MockTransport([empty_resp, _gemini_tts_ok(_tone_pcm16_b64(1.0))])
    provider = GeminiTTSProvider(
        cfg, transport=tx, rotator=rot, model_pool=["gemini-3.1-flash-tts-preview"]
    )
    out_wav = tmp_path / "retry_ok.wav"
    dur_ms = provider.synthesize_segment(
        "एक सेकंड रुको।", "gemini_preset_fenrir", "hi", out_wav, tmp_path
    )
    assert dur_ms >= 900
    assert out_wav.is_file()
    assert len(tx.calls) == 2
