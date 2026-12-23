"""Pure-DSP acoustic prosody helpers (zero PyTorch)."""

from __future__ import annotations

import math
import re

import librosa
import numpy as np

from dubpipe.models.manifest import ProsodyMetrics, Segment

_ALPHA_WORD_RE = re.compile(r"[A-Za-z]+")
_VOWEL_GROUP_RE = re.compile(r"[aeiouy]+", re.IGNORECASE)


def estimate_english_syllables(text: str) -> int:
    """Deterministic vowel-group English syllable estimator (min 1 per alphabetic word)."""
    words = _ALPHA_WORD_RE.findall(text)
    if not words:
        return 0
    total = 0
    for raw in words:
        word = raw.lower()
        if len(word) <= 3:
            total += 1
            continue
        groups = _VOWEL_GROUP_RE.findall(word)
        count = len(groups)
        # Drop silent trailing 'e' unless preceded by consonant+'l' (e.g. "table")
        if word.endswith("e") and not word.endswith(("le", "ee", "ie")) and count > 1:
            count -= 1
        total += max(1, count)
    return total


def estimate_f0_median_hz(
    mono_audio: np.ndarray,
    sr: int,
    *,
    fmin: float = 65.0,
    fmax: float = 400.0,
) -> float | None:
    """Estimate voiced-frame median F0 via librosa.yin (None if silent or < 150 ms)."""
    arr = np.asarray(mono_audio, dtype=np.float32).squeeze()
    if arr.ndim != 1 or arr.size < int(sr * 0.15):
        return None
    rms = float(np.sqrt(np.mean(np.square(arr))))
    if rms < 1e-4:
        return None

    frame_length = min(2048, max(512, 1 << (arr.size.bit_length() - 2)))
    if frame_length > arr.size:
        return None
    hop_length = max(128, frame_length // 4)

    f0 = librosa.yin(
        arr, fmin=fmin, fmax=fmax, sr=sr, frame_length=frame_length, hop_length=hop_length
    )
    # Filter by per-frame RMS energy so silence/unvoiced gaps do not bias median F0
    frame_rms = librosa.feature.rms(y=arr, frame_length=frame_length, hop_length=hop_length)[0]
    n = min(f0.size, frame_rms.size)
    if n == 0:
        return None
    f0 = f0[:n]
    frame_rms = frame_rms[:n]
    energy_floor = max(1e-4, float(np.max(frame_rms)) * 0.15)
    voiced = f0[
        np.isfinite(f0) & (f0 > fmin * 1.02) & (f0 < fmax * 0.98) & (frame_rms >= energy_floor)
    ]
    if voiced.size == 0:
        return None
    return round(float(np.median(voiced)), 1)


def _rms_dbfs(arr: np.ndarray) -> float:
    if arr.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(arr))))
    if rms <= 0.0 or not math.isfinite(rms):
        return -120.0
    return round(max(-120.0, 20.0 * math.log10(rms)), 2)


def compute_segment_prosody(
    vocals_mono: np.ndarray,
    sr: int,
    segments: list[Segment],
) -> tuple[list[Segment], float | None]:
    """Populate Segment.prosody for all segments and return global narrator median F0."""
    audio = np.asarray(vocals_mono, dtype=np.float32).squeeze()
    total_ms = int(round((audio.size / sr) * 1000)) if sr > 0 else 0
    f0_values: list[float] = []

    for i, seg in enumerate(segments):
        s_idx = max(0, min(audio.size, int(round((seg.start_ms / 1000.0) * sr))))
        e_idx = max(s_idx, min(audio.size, int(round((seg.end_ms / 1000.0) * sr))))
        slc = audio[s_idx:e_idx]
        dur_sec = max(0.02, (seg.end_ms - seg.start_ms) / 1000.0)

        syllables = estimate_english_syllables(seg.source_text)
        words = len(seg.source_text.split())
        sps = round(syllables / dur_sec, 2)
        wps = round(words / dur_sec, 2)
        rms_db = _rms_dbfs(slc)
        f0_hz = estimate_f0_median_hz(slc, sr)
        if f0_hz is not None:
            f0_values.append(f0_hz)

        pause_before = seg.start_ms if i == 0 else max(0, seg.start_ms - segments[i - 1].end_ms)
        pause_after = (
            max(0, total_ms - seg.end_ms)
            if i == len(segments) - 1
            else max(0, segments[i + 1].start_ms - seg.end_ms)
        )

        energy_label = "low" if rms_db < -24.0 else ("high" if rms_db > -15.0 else "medium")
        seg.prosody = ProsodyMetrics(
            rms_dbfs=rms_db,
            syllables_per_sec=sps,
            f0_median_hz=f0_hz,
            pause_before_ms=int(pause_before),
            pause_after_ms=int(pause_after),
            words_per_sec=wps,
            energy_label=energy_label,  # type: ignore[arg-type]
        )

    global_f0 = round(float(np.median(f0_values)), 1) if f0_values else None
    return segments, global_f0


def estimate_clip_snr_db(
    vocals_slice: np.ndarray,
    bgm_slice: np.ndarray | None,
    sr: int,
) -> tuple[float, bool]:
    """Estimate SNR (dB) and clipping status for a vocal slice."""
    v = np.asarray(vocals_slice, dtype=np.float64).squeeze()
    if v.size == 0:
        return 0.0, False

    is_clipped = bool(np.max(np.abs(v)) >= 0.99)
    sig_power = float(np.mean(np.square(v)))

    noise_power = 0.0
    if bgm_slice is not None and bgm_slice.size > 0:
        b = np.asarray(bgm_slice, dtype=np.float64).squeeze()
        min_len = min(v.size, b.size)
        noise_power = float(np.mean(np.square(b[:min_len])))
    else:
        # Estimate noise floor from quietest 15% of 25 ms frames
        frame_len = max(1, int(round(sr * 0.025)))
        if v.size >= frame_len:
            n_frames = v.size // frame_len
            reshaped = v[: n_frames * frame_len].reshape(n_frames, frame_len)
            frame_pow = np.mean(np.square(reshaped), axis=1)
            k = max(1, int(math.ceil(n_frames * 0.15)))
            noise_power = float(np.mean(np.sort(frame_pow)[:k]))
        else:
            noise_power = 1e-8

    noise_power = max(noise_power, 1e-8)
    if sig_power <= 1e-10:
        return 0.0, is_clipped
    snr_db = 10.0 * math.log10(sig_power / noise_power)
    return round(max(-20.0, min(60.0, snr_db)), 2), is_clipped
