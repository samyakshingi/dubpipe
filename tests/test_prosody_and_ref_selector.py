"""Unit tests for prosody estimation and PRD-00 complete-sentence/headroom ref selector."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.models.manifest import JobManifest, ProsodyMetrics, Segment
from dubpipe.pipeline.s4_ref_clip import run_ref_clip
from dubpipe.utils.prosody import (
    estimate_clip_snr_db,
    estimate_english_syllables,
    estimate_f0_median_hz,
)


def _harmonic_wave(freq_hz: float, dur_sec: float, sr: int, amp: float) -> np.ndarray:
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = (
        0.6 * np.sin(2.0 * np.pi * freq_hz * t)
        + 0.25 * np.sin(2.0 * np.pi * 2.0 * freq_hz * t)
        + 0.15 * np.sin(2.0 * np.pi * 3.0 * freq_hz * t)
    )
    return (sig / np.max(np.abs(sig)) * amp).astype(np.float32)


def test_estimate_english_syllables() -> None:
    assert estimate_english_syllables("quiet woods") >= 2
    assert estimate_english_syllables("table") == 2
    assert estimate_english_syllables("make") == 1
    assert estimate_english_syllables("123 !!") == 0


def test_estimate_f0_median_hz_accuracy() -> None:
    sr = 24000
    wave_150 = _harmonic_wave(150.0, 1.0, sr, amp=0.4)
    f0 = estimate_f0_median_hz(wave_150, sr)
    assert f0 is not None
    assert abs(f0 - 150.0) <= 5.0

    # Silent or too short returns None
    assert estimate_f0_median_hz(np.zeros(sr, dtype=np.float32), sr) is None
    assert estimate_f0_median_hz(wave_150[: int(sr * 0.05)], sr) is None


def test_estimate_clip_snr_db_and_clipping() -> None:
    sr = 24000
    clean = _harmonic_wave(160.0, 1.0, sr, amp=0.5)
    bgm = (0.02 * np.random.default_rng(0).standard_normal(sr)).astype(np.float32)
    snr_db, is_clipped = estimate_clip_snr_db(clean, bgm, sr)
    assert snr_db > 15.0
    assert is_clipped is False

    hot = _harmonic_wave(160.0, 1.0, sr, amp=0.995)
    _, hot_clipped = estimate_clip_snr_db(hot, bgm, sr)
    assert hot_clipped is True


def test_prd00_regression_rejects_mid_clause_fragment(tmp_path: Path) -> None:
    sr = 48000
    total_samples = 24 * sr
    vocals = np.zeros(total_samples, dtype=np.float32)
    # Seg 1 (0-5s) and Seg 2 (5.3-10.5s): clean moderate amplitude
    vocals[0 : 5 * sr] = _harmonic_wave(140.0, 5.0, sr, amp=0.35)
    vocals[round(5.3 * sr) : round(10.5 * sr)] = _harmonic_wave(142.0, 5.2, sr, amp=0.35)
    # Seg 3 (10.7-14.5s): intentionally LOUDER / higher SNR mid-clause fragment!
    s3, e3 = round(10.7 * sr), round(14.5 * sr)
    vocals[s3:e3] = _harmonic_wave(141.0, (e3 - s3) / sr, sr, amp=0.70)

    job_dir = tmp_path / "job"
    voc_path = job_dir / "work" / "vocals_raw.wav"
    voc_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(voc_path), np.stack([vocals, vocals], axis=1), sr, subtype="PCM_24")

    manifest = JobManifest(job_id="prd00_reg", input_video="x.mp4")
    manifest.artifacts.vocals_raw_wav = "work/vocals_raw.wav"
    manifest.segments = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=5000,
            source_text="In the quiet woods, nobody dared to speak.",
            avg_logprob=-0.1,
            asr_confidence=-0.1,
            no_speech_prob=0.0,
            prosody=ProsodyMetrics(
                rms_dbfs=-15.0, syllables_per_sec=2.2, f0_median_hz=140.0, pause_after_ms=300
            ),
        ),
        Segment(
            id=2,
            start_ms=5300,
            end_ms=10500,
            source_text="She looked up at the shadow and whispered.",
            avg_logprob=-0.1,
            asr_confidence=-0.1,
            no_speech_prob=0.0,
            prosody=ProsodyMetrics(
                rms_dbfs=-15.0,
                syllables_per_sec=2.2,
                f0_median_hz=142.0,
                pause_before_ms=300,
                pause_after_ms=200,
            ),
        ),
        Segment(
            id=3,
            start_ms=10700,
            end_ms=14500,
            source_text="Wait, don't tell her, it's",
            avg_logprob=-0.02,
            asr_confidence=-0.02,
            no_speech_prob=0.0,
            prosody=ProsodyMetrics(
                rms_dbfs=-9.0,
                syllables_per_sec=2.2,
                f0_median_hz=141.0,
                pause_before_ms=200,
                pause_after_ms=9500,
            ),
        ),
    ]

    run_ref_clip(manifest, job_dir, load_config())
    assert manifest.voice_ref is not None
    assert manifest.voice_ref.selected_transcript.endswith("whispered.")
    assert "it's" not in manifest.voice_ref.selected_transcript
    assert manifest.voice_ref.tier_used == "tier1_strict_complete_sentences"


def test_ref_clip_headroom_capped_at_minus_3_dbfs(tmp_path: Path) -> None:
    sr = 48000
    hot_wave = _harmonic_wave(145.0, 9.0, sr, amp=0.98)
    job_dir = tmp_path / "job"
    voc_path = job_dir / "work" / "vocals_raw.wav"
    voc_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(voc_path), np.stack([hot_wave, hot_wave], axis=1), sr, subtype="PCM_24")

    manifest = JobManifest(job_id="headroom_test", input_video="x.mp4")
    manifest.artifacts.vocals_raw_wav = "work/vocals_raw.wav"
    manifest.segments = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=9000,
            source_text="This is a loud complete sentence recorded close to the mic.",
            avg_logprob=-0.05,
            asr_confidence=-0.05,
            no_speech_prob=0.0,
            prosody=ProsodyMetrics(rms_dbfs=-3.0, syllables_per_sec=2.0, f0_median_hz=145.0),
        )
    ]

    run_ref_clip(manifest, job_dir, load_config())
    ref_wav = job_dir / "work" / "voice_ref.wav"
    info = sf.info(str(ref_wav))
    assert info.samplerate == 24000
    assert info.channels == 1
    assert info.subtype == "PCM_16"

    data, _ = sf.read(str(ref_wav), dtype="float64")
    peak_lin = float(np.max(np.abs(data)))
    peak_dbfs = 20.0 * math.log10(peak_lin)
    assert peak_lin <= 0.716
    assert peak_dbfs <= -2.9
