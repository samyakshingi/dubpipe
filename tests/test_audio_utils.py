"""Unit tests for pure-DSP audio helpers (measure_wav_stats, silence guard, bleed metrics)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from dubpipe.exceptions import DubPipeError
from dubpipe.utils.audio import (
    assert_non_silent_audio,
    compute_separation_metrics,
    measure_wav_stats,
)


def _write_stereo(path: Path, mono: np.ndarray, sr: int = 48000) -> None:
    stereo = np.stack([mono, mono], axis=1)
    sf.write(str(path), stereo, sr, subtype="PCM_24")


def test_measure_wav_stats_full(tmp_path: Path) -> None:
    sr = 48000
    t = np.linspace(0.0, 1.5, int(sr * 1.5), endpoint=False)
    sine = 0.5 * np.sin(2.0 * np.pi * 800.0 * t)
    wav_path = tmp_path / "tone.wav"
    _write_stereo(wav_path, sine, sr)

    stats = measure_wav_stats(wav_path)
    assert stats["duration_ms"] == 1500
    assert stats["sample_rate"] == 48000
    assert stats["channels"] == 2
    assert -10.0 < stats["rms_dbfs"] < -8.0
    assert -7.0 < stats["peak_dbfs"] < -5.5
    assert stats["integrated_lufs"] is not None

    short_path = tmp_path / "short.wav"
    _write_stereo(short_path, sine[: int(sr * 0.1)], sr)
    short_stats = measure_wav_stats(short_path)
    assert short_stats["duration_ms"] == 100
    assert short_stats["integrated_lufs"] is None


def test_assert_non_silent_audio_rejects_zeros(tmp_path: Path) -> None:
    sr = 48000
    zero_path = tmp_path / "silent.wav"
    _write_stereo(zero_path, np.zeros(sr, dtype=np.float64), sr)
    stats = measure_wav_stats(zero_path)
    assert stats["rms_dbfs"] == -120.0
    with pytest.raises(DubPipeError):
        assert_non_silent_audio(stats)


def test_compute_separation_metrics_orthogonal_vs_leaked(tmp_path: Path) -> None:
    sr = 48000
    dur_s = 2.0
    t = np.linspace(0.0, dur_s, int(sr * dur_s), endpoint=False)
    # Amplitude-modulated speech-band tone (800 Hz) + low-frequency BGM (100 Hz)
    env = 0.5 + 0.5 * np.sin(2.0 * np.pi * 2.5 * t)
    vocals = 0.4 * env * np.sin(2.0 * np.pi * 800.0 * t)
    clean_bgm = 0.25 * np.sin(2.0 * np.pi * 100.0 * t)
    source = vocals + clean_bgm

    src_p = tmp_path / "source.wav"
    voc_p = tmp_path / "vocals.wav"
    bgm_clean_p = tmp_path / "bgm_clean.wav"
    bgm_leaked_p = tmp_path / "bgm_leaked.wav"

    _write_stereo(src_p, source, sr)
    _write_stereo(voc_p, vocals, sr)
    _write_stereo(bgm_clean_p, clean_bgm, sr)
    _write_stereo(bgm_leaked_p, clean_bgm + 0.65 * vocals, sr)

    clean_metrics = compute_separation_metrics(src_p, voc_p, bgm_clean_p, "test_model", 0.15)
    assert clean_metrics.max_duration_drift_ms == 0
    assert clean_metrics.residual_vocal_bleed_ratio < 0.10
    assert clean_metrics.bleed_warning is False

    leaked_metrics = compute_separation_metrics(src_p, voc_p, bgm_leaked_p, "test_model", 0.15)
    assert leaked_metrics.residual_vocal_bleed_ratio > 0.50
    assert leaked_metrics.bleed_warning is True
    assert leaked_metrics.warning_message is not None


def test_compute_separation_metrics_handles_constant_sine_leak(tmp_path: Path) -> None:
    sr = 48000
    t = np.linspace(0.0, 1.5, int(sr * 1.5), endpoint=False)
    vocals = 0.4 * np.sin(2.0 * np.pi * 800.0 * t)
    bgm_leaked = 0.4 * np.sin(2.0 * np.pi * 800.0 * t)

    src_p = tmp_path / "src.wav"
    voc_p = tmp_path / "voc.wav"
    bgm_p = tmp_path / "bgm.wav"
    _write_stereo(src_p, vocals, sr)
    _write_stereo(voc_p, vocals, sr)
    _write_stereo(bgm_p, bgm_leaked, sr)

    metrics = compute_separation_metrics(src_p, voc_p, bgm_p, "test_model", 0.15)
    assert metrics.residual_vocal_bleed_ratio > 0.80
    assert metrics.bleed_warning is True
