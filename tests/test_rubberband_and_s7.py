"""Tests for formant-preserving time stretching, RMS matching, and 1x LLM overflow rewrite."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.models.manifest import (
    ActingDirection,
    JobManifest,
    ProsodyMetrics,
    Segment,
    VideoMeta,
    VoiceRef,
)
from dubpipe.pipeline import s7_align_match
from dubpipe.providers.base import (
    TranslationResult,
    TTSSegmentRequest,
    TTSSegmentResult,
)
from dubpipe.providers.registry import ProviderRegistry
from dubpipe.providers.translators import GEMINI_DESCRIPTOR
from dubpipe.providers.tts import INDIC_PARLER_DESCRIPTOR
from dubpipe.providers.tts.clip_utils import write_meta_atomic
from dubpipe.utils.rubberband import time_stretch_wav


def _write_tone(path: Path, dur_sec: float, sr: int = 24000, amp: float = 0.35) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = amp * np.sin(2.0 * np.pi * 220.0 * t)
    sf.write(str(path), sig, sr, subtype="PCM_24")


def test_time_stretch_tempo_direction(tmp_path: Path) -> None:
    cfg = load_config()
    src = tmp_path / "in.wav"
    _write_tone(src, dur_sec=2.0, sr=48000)

    fast = tmp_path / "fast.wav"
    time_stretch_wav(src, fast, 1.10, cfg)
    fast_ms = sf.info(str(fast)).duration * 1000.0
    assert abs(fast_ms - (2000.0 / 1.10)) <= 60.0

    slow = tmp_path / "slow.wav"
    time_stretch_wav(src, slow, 0.90, cfg)
    slow_ms = sf.info(str(slow)).duration * 1000.0
    assert abs(slow_ms - (2000.0 / 0.90)) <= 60.0


def test_match_clip_loudness_and_filter() -> None:
    sr = 48000
    t = np.linspace(0.0, 1.0, sr, endpoint=False)
    quiet = 0.05 * np.sin(2.0 * np.pi * 400.0 * t)
    matched = s7_align_match.match_clip_loudness_and_filter(
        quiet, sr, target_rms_dbfs=-18.0, edge_fade_ms=12
    )
    rms = float(np.sqrt(np.mean(np.square(matched))))
    rms_db = 20.0 * math.log10(max(rms, 1e-12))
    assert -20.5 <= rms_db <= -16.5
    assert float(np.max(np.abs(matched))) <= 10.0 ** (-1.45 / 20.0)


def test_s7_overflow_rewrite_runs_once_respects_manual_and_offline(tmp_path: Path) -> None:
    class _FakeRewriter:
        descriptor = GEMINI_DESCRIPTOR

        def __init__(self) -> None:
            self.rewrite_calls: list[list[int]] = []

        def translate_segments(self, *args: Any, **kwargs: Any) -> list[TranslationResult]:
            raise NotImplementedError

        def rewrite_segments_shorter(
            self,
            overflow_items: list[tuple[Segment, int]],
            source_lang: str,
            target_lang: str,
            style: str = "light_hinglish",
            context_segments: list[Segment] | None = None,
        ) -> list[TranslationResult]:
            ids = [s.id for s, _ in overflow_items]
            self.rewrite_calls.append(ids)
            return [
                TranslationResult(
                    segment_id=s.id,
                    target_text="छोटी लाइन।",
                    acting=ActingDirection(emotion="tense", exaggeration=0.7),
                )
                for s, _ in overflow_items
            ]

    class _FakeShortTTS:
        descriptor = INDIC_PARLER_DESCRIPTOR

        def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
            return "v1"

        def synthesize_batch(
            self,
            requests: list[TTSSegmentRequest],
            voice_id: str,
            language: str,
            workspace_dir: Path,
        ) -> list[TTSSegmentResult]:
            out: list[TTSSegmentResult] = []
            for req in requests:
                p = Path(req.out_wav)
                _write_tone(p, dur_sec=2.0, sr=24000, amp=0.4)
                write_meta_atomic(
                    p.with_suffix(".meta.json"),
                    {
                        "segment_id": req.segment_id,
                        "cache_hash": req.cache_hash,
                        "sample_rate": 24000,
                        "raw_duration_ms": 2000,
                    },
                )
                out.append(
                    TTSSegmentResult(
                        segment_id=req.segment_id,
                        wav_path=str(p),
                        cache_hash=req.cache_hash,
                        sample_rate=24000,
                        raw_duration_ms=2000,
                    )
                )
            return out

        def synthesize_segment(self, *args: Any, **kwargs: Any) -> int:
            raise NotImplementedError

    def _build_job(job_dir: Path, *, manual_seg1: bool) -> JobManifest:
        ref = job_dir / "work" / "voice_ref.wav"
        _write_tone(ref, dur_sec=1.0)
        s1 = job_dir / "work" / "segs" / "seg_001_raw.wav"
        s2 = job_dir / "work" / "segs" / "seg_002_raw.wav"
        _write_tone(s1, dur_sec=3.6)
        _write_tone(s2, dur_sec=3.6)
        m = JobManifest(
            job_id=job_dir.name,
            input_video="in.mp4",
            consent_confirmed=True,
            video_meta=VideoMeta(duration_ms=6000),
            voice_ref=VoiceRef(
                selected_path="work/voice_ref.wav",
                selected_transcript="Ref.",
                start_ms=0,
                end_ms=1000,
                duration_ms=1000,
            ),
            segments=[
                Segment(
                    id=1,
                    start_ms=0,
                    end_ms=3000,
                    source_text="First long line.",
                    target_text="पहली बहुत लंबी लाइन।",
                    tts_wav="work/segs/seg_001_raw.wav",
                    actual_ms=3600,
                    manual_override=manual_seg1,
                    prosody=ProsodyMetrics(rms_dbfs=-18.0),
                ),
                Segment(
                    id=2,
                    start_ms=3000,
                    end_ms=6000,
                    source_text="Second long line.",
                    target_text="दूसरी बहुत लंबी लाइन।",
                    tts_wav="work/segs/seg_002_raw.wav",
                    actual_ms=3600,
                    prosody=ProsodyMetrics(rms_dbfs=-18.0),
                ),
            ],
        )
        for seg in m.segments:
            seg.status.translation = "completed"
            seg.status.tts = "completed"
        return m

    # Case 1: online rewrite runs ONCE and skips manual_override seg 1
    cfg = load_config()
    fake_rw = _FakeRewriter()
    reg = ProviderRegistry(cfg)
    reg.register_translator(GEMINI_DESCRIPTOR, lambda _c: fake_rw)
    reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: _FakeShortTTS())

    j1 = tmp_path / "job_rw"
    m1 = _build_job(j1, manual_seg1=True)
    s7_align_match.run_align(m1, j1, cfg, registry=reg)
    assert fake_rw.rewrite_calls == [[2]]
    assert m1.segments[0].rewrite_attempts == 0
    assert m1.segments[1].rewrite_attempts == 1
    assert m1.segments[1].target_text == "छोटी लाइन।"

    # Case 2: offline skips LLM rewrite completely
    off_cfg = load_config(offline=True)
    off_rw = _FakeRewriter()
    off_reg = ProviderRegistry(off_cfg)
    off_reg.register_translator(GEMINI_DESCRIPTOR, lambda _c: off_rw)
    off_reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: _FakeShortTTS())

    j2 = tmp_path / "job_off"
    m2 = _build_job(j2, manual_seg1=False)
    s7_align_match.run_align(m2, j2, off_cfg, registry=off_reg)
    assert off_rw.rewrite_calls == []
    assert m2.segments[0].rewrite_attempts == 0
    assert m2.segments[1].rewrite_attempts == 0


def test_ltas_eq_match_reduces_timbre_gap() -> None:
    sr = 48000
    rng = np.random.default_rng(42)
    base_noise = rng.normal(0.0, 0.08, size=sr)

    # Dark clip (low-heavy) vs bright clip (high-heavy) simulating chunk-to-chunk mic EQ drift
    from scipy.signal import butter, sosfiltfilt

    dark = sosfiltfilt(butter(2, 650.0, btype="lowpass", fs=sr, output="sos"), base_noise)
    mid = sosfiltfilt(butter(2, [350.0, 3200.0], btype="bandpass", fs=sr, output="sos"), base_noise)
    bright = sosfiltfilt(butter(2, 2200.0, btype="highpass", fs=sr, output="sos"), base_noise)

    ref_prof = s7_align_match.compute_reference_band_profile([dark, mid, bright], sr)
    assert ref_prof is not None

    dark_eq = s7_align_match.apply_ltas_eq_match(dark, ref_prof, sr)
    bright_eq = s7_align_match.apply_ltas_eq_match(bright, ref_prof, sr)

    def _air_to_low_ratio_db(sig: np.ndarray) -> float:
        spec = np.abs(np.fft.rfft(sig)) ** 2
        freqs = np.fft.rfftfreq(sig.size, 1.0 / sr)
        low = float(np.mean(spec[(freqs >= 120) & (freqs < 600)]))
        air = float(np.mean(spec[(freqs >= 2500) & (freqs < 8000)]))
        return 10.0 * math.log10(max(air, 1e-12) / max(low, 1e-12))

    raw_gap = abs(_air_to_low_ratio_db(bright) - _air_to_low_ratio_db(dark))
    eq_gap = abs(_air_to_low_ratio_db(bright_eq) - _air_to_low_ratio_db(dark_eq))
    assert eq_gap < raw_gap - 10.0
