"""Pure NumPy/SciPy/pyloudnorm/soundfile audio DSP helpers (zero PyTorch)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pyloudnorm as pyln
import soundfile as sf
from scipy.signal import butter, sosfiltfilt

from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import SeparationMetrics

_SILENCE_FLOOR_DBFS = -120.0


def _lin_to_dbfs(value: float) -> float:
    if value <= 0.0 or not math.isfinite(value):
        return _SILENCE_FLOOR_DBFS
    return round(max(_SILENCE_FLOOR_DBFS, 20.0 * math.log10(value)), 2)


def measure_wav_stats(wav_path: Path) -> dict[str, Any]:
    """Measure duration, format, RMS/peak dBFS, and integrated LUFS of a WAV file."""
    data, sr = sf.read(str(wav_path), dtype="float64", always_2d=True)
    frames, channels = data.shape
    duration_ms = round((frames / sr) * 1000) if sr > 0 else 0

    if frames == 0:
        return {
            "duration_ms": 0,
            "sample_rate": int(sr),
            "channels": int(channels),
            "rms_dbfs": _SILENCE_FLOOR_DBFS,
            "peak_dbfs": _SILENCE_FLOOR_DBFS,
            "integrated_lufs": None,
        }

    rms = float(np.sqrt(np.mean(np.square(data))))
    peak = float(np.max(np.abs(data)))

    integrated_lufs: float | None = None
    # ITU-R BS.1770 gating block requires >= 400 ms audio
    if frames >= int(math.ceil(sr * 0.4)):
        try:
            meter = pyln.Meter(sr)
            lufs_val = float(meter.integrated_loudness(data))
            if math.isfinite(lufs_val):
                integrated_lufs = round(lufs_val, 2)
        except Exception:
            integrated_lufs = None

    return {
        "duration_ms": int(duration_ms),
        "sample_rate": int(sr),
        "channels": int(channels),
        "rms_dbfs": _lin_to_dbfs(rms),
        "peak_dbfs": _lin_to_dbfs(peak),
        "integrated_lufs": integrated_lufs,
    }


def assert_non_silent_audio(stats: dict[str, Any], min_rms_dbfs: float = -65.0) -> None:
    """Raise DubPipeError when audio is empty or effectively silent."""
    if int(stats.get("duration_ms", 0)) <= 0:
        raise DubPipeError("Input audio has zero duration.")
    rms_dbfs = float(stats.get("rms_dbfs", _SILENCE_FLOOR_DBFS))
    if rms_dbfs < min_rms_dbfs:
        raise DubPipeError(
            f"Input audio appears silent (rms={rms_dbfs:.2f} dBFS < {min_rms_dbfs:.2f} dBFS)."
        )


def _frame_rms(signal: np.ndarray, frame_len: int, hop_len: int) -> np.ndarray:
    if signal.size < frame_len:
        val = float(np.sqrt(np.mean(np.square(signal)))) if signal.size else 0.0
        return np.array([val], dtype=np.float64)
    starts = range(0, signal.size - frame_len + 1, hop_len)
    return np.array(
        [float(np.sqrt(np.mean(np.square(signal[i : i + frame_len])))) for i in starts],
        dtype=np.float64,
    )


def _estimate_speech_band_bleed(vocals_mono: np.ndarray, bgm_mono: np.ndarray, sr: int) -> float:
    """Estimate speech-band (300-3400 Hz) leakage from vocals into BGM, clamped to [0, 1]."""
    min_len = min(vocals_mono.size, bgm_mono.size)
    if min_len < 64 or sr <= 8000:
        return 0.0

    v = vocals_mono[:min_len]
    b = bgm_mono[:min_len]

    high_hz = min(3400.0, 0.45 * sr)
    sos = butter(4, [300.0, high_hz], btype="bandpass", fs=sr, output="sos")
    # Guard filtfilt minimum pad length
    if min_len <= 3 * (2 * sos.shape[0] + 1):
        return 0.0

    v_bp = sosfiltfilt(sos, v)
    b_bp = sosfiltfilt(sos, b)

    frame_len = max(1, int(round(sr * 0.05)))
    hop_len = max(1, int(round(sr * 0.025)))
    v_env = _frame_rms(v_bp, frame_len, hop_len)
    b_env = _frame_rms(b_bp, frame_len, hop_len)

    active_mask = (v_env > np.percentile(v_env, 60)) & (v_env > 1e-4)
    if not np.any(active_mask):
        return 0.0

    v_act = v_env[active_mask]
    b_act = b_env[active_mask]
    if float(np.max(b_act)) <= 1e-6:
        return 0.0

    b_total_energy = float(np.sum(np.square(b))) + 1e-12
    b_speech_energy = float(np.sum(np.square(b_bp)))
    speech_amp_ratio = float(
        np.clip(math.sqrt(max(0.0, b_speech_energy / b_total_energy)), 0.0, 1.0)
    )

    v_std = float(np.std(v_act))
    b_std = float(np.std(b_act))
    if v_std <= 1e-6 or b_std <= 1e-6:
        # Handle steady unmodulated test tones / constant-amplitude leakage cleanly
        v_rms = float(np.sqrt(np.mean(np.square(v_act)))) + 1e-12
        b_rms = float(np.sqrt(np.mean(np.square(b_act))))
        amp_sim = float(np.clip(b_rms / v_rms, 0.0, 1.0))
        return round(float(np.clip(amp_sim * speech_amp_ratio, 0.0, 1.0)), 4)

    corr_matrix = np.corrcoef(v_act, b_act)
    corr_val = float(corr_matrix[0, 1])
    if not math.isfinite(corr_val):
        return 0.0
    non_neg_corr = max(0.0, corr_val)
    return round(float(np.clip(non_neg_corr * speech_amp_ratio, 0.0, 1.0)), 4)


def compute_separation_metrics(
    source_wav: Path,
    vocals_wav: Path,
    bgm_wav: Path,
    model_used: str,
    max_bleed_ratio_warn: float = 0.15,
) -> SeparationMetrics:
    """Compute duration drift, RMS ratios, and speech-band bleed estimate."""
    src_stats = measure_wav_stats(source_wav)
    voc_stats = measure_wav_stats(vocals_wav)
    bgm_stats = measure_wav_stats(bgm_wav)

    if voc_stats["sample_rate"] != bgm_stats["sample_rate"]:
        raise DubPipeError(
            f"Stem sample rate mismatch: vocals={voc_stats['sample_rate']} Hz, "
            f"bgm={bgm_stats['sample_rate']} Hz"
        )
    if src_stats["sample_rate"] != voc_stats["sample_rate"]:
        raise DubPipeError(
            f"Separated stem sample rate ({voc_stats['sample_rate']} Hz) does not match "
            f"source_audio.wav ({src_stats['sample_rate']} Hz)"
        )

    src_dur = int(src_stats["duration_ms"])
    voc_dur = int(voc_stats["duration_ms"])
    bgm_dur = int(bgm_stats["duration_ms"])
    max_drift = max(abs(src_dur - voc_dur), abs(src_dur - bgm_dur))

    voc_rms = float(voc_stats["rms_dbfs"])
    bgm_rms = float(bgm_stats["rms_dbfs"])
    v2b_ratio = round(voc_rms - bgm_rms, 2)

    voc_data, sr = sf.read(str(vocals_wav), dtype="float64", always_2d=True)
    bgm_data, _ = sf.read(str(bgm_wav), dtype="float64", always_2d=True)
    bleed_ratio = _estimate_speech_band_bleed(voc_data.mean(axis=1), bgm_data.mean(axis=1), sr)

    warnings_list: list[str] = []
    if bleed_ratio > max_bleed_ratio_warn:
        warnings_list.append(
            f"Estimated vocal bleed {bleed_ratio:.3f} exceeds threshold {max_bleed_ratio_warn:.3f}"
        )
    if max_drift > 50:
        warnings_list.append(f"Stem duration drift {max_drift} ms exceeds 50 ms")

    return SeparationMetrics(
        model_used=model_used,
        source_duration_ms=src_dur,
        vocals_duration_ms=voc_dur,
        bgm_duration_ms=bgm_dur,
        max_duration_drift_ms=max_drift,
        vocals_rms_dbfs=voc_rms,
        bgm_rms_dbfs=bgm_rms,
        vocal_to_bgm_ratio_db=v2b_ratio,
        residual_vocal_bleed_ratio=bleed_ratio,
        bleed_warning=bool(warnings_list),
        warning_message="; ".join(warnings_list) if warnings_list else None,
    )
