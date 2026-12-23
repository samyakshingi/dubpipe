"""Acting-aware TTS hash cache, silence compressor, and soft-knee peak limiter."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection

_SILENCE_FLOOR_DBFS = -120.0


def compute_tts_cache_hash(
    *,
    provider_name: str,
    model_id: str,
    voice_id: str,
    language: str,
    target_text: str,
    acting: ActingDirection,
) -> str:
    """Compute acting-aware SHA-256 cache hash so acting edits invalidate only that segment."""
    key = (
        f"{provider_name}|{model_id}|{voice_id}|{language}|{target_text.strip()}|"
        f"{acting.emotion}|{acting.parler_caption or ''}|{acting.tts_direction or ''}|"
        f"{acting.exaggeration}|{acting.cfg_weight}|{acting.speaking_pace}"
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def write_meta_atomic(meta_path: Path, data: dict[str, Any]) -> None:
    """Persist per-segment TTS sidecar JSON atomically."""
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = meta_path.with_suffix(meta_path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, meta_path)


def read_meta(meta_path: Path) -> dict[str, Any] | None:
    if not meta_path.is_file():
        return None
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def soft_peak_limit(
    audio: np.ndarray,
    *,
    knee_dbfs: float = -3.5,
    target_peak_dbfs: float = -2.0,
) -> np.ndarray:
    """Smooth tanh soft-knee limiter guaranteeing |y| <= target_peak_dbfs linear ceiling."""
    arr = np.asarray(audio, dtype=np.float64)
    if arr.size == 0:
        return arr
    ceiling = 10.0 ** (target_peak_dbfs / 20.0)
    knee = min(ceiling * 0.92, 10.0 ** (knee_dbfs / 20.0))
    headroom = max(1e-9, ceiling - knee)

    mag = np.abs(arr)
    out = arr.copy()
    above = mag > knee
    if np.any(above):
        compressed = knee + headroom * np.tanh((mag[above] - knee) / headroom)
        out[above] = np.sign(arr[above]) * compressed
    return out


def _frame_rms_mask(
    wav: np.ndarray, sr: int, frame_ms: int, thresh_lin: float
) -> tuple[np.ndarray, int]:
    frame_len = max(1, int(round(sr * (frame_ms / 1000.0))))
    n_frames = max(1, int(math.ceil(wav.size / frame_len)))
    is_silent = np.zeros(n_frames, dtype=bool)
    for fi in range(n_frames):
        s = fi * frame_len
        e = min(wav.size, s + frame_len)
        slc = wav[s:e]
        rms = float(np.sqrt(np.mean(np.square(slc)))) if slc.size else 0.0
        is_silent[fi] = rms < thresh_lin
    return is_silent, frame_len


def _compress_internal_silence(
    wav: np.ndarray,
    sr: int,
    *,
    thresh_lin: float,
    max_internal_silence_ms: int,
    keep_silence_ms: int = 300,
    crossfade_ms: int = 15,
    frame_ms: int = 20,
) -> np.ndarray:
    """Compress internal contiguous silent runs longer than max_internal_silence_ms."""
    if wav.size == 0 or max_internal_silence_ms <= 0:
        return wav

    is_silent, frame_len = _frame_rms_mask(wav, sr, frame_ms, thresh_lin)
    max_frames = max(1, int(round(max_internal_silence_ms / frame_ms)))
    keep_samples = max(0, int(round(sr * (keep_silence_ms / 1000.0))))
    xfade_samples = min(keep_samples // 2, max(1, int(round(sr * (crossfade_ms / 1000.0)))))

    chunks: list[np.ndarray] = []
    n_frames = is_silent.size
    fi = 0
    while fi < n_frames:
        fj = fi
        state = bool(is_silent[fi])
        while fj < n_frames and bool(is_silent[fj]) == state:
            fj += 1
        seg_start = fi * frame_len
        seg_end = min(wav.size, fj * frame_len)
        is_internal = state and (fi > 0) and (fj < n_frames)
        if is_internal and (fj - fi) > max_frames:
            half_left = keep_samples // 2
            half_right = keep_samples - half_left
            left = wav[seg_start : seg_start + half_left].copy()
            right = wav[seg_end - half_right : seg_end].copy()
            if xfade_samples > 1 and left.size >= xfade_samples and right.size >= xfade_samples:
                t = np.linspace(0.0, math.pi / 2.0, xfade_samples, dtype=np.float64)
                fade_out = np.cos(t)
                fade_in = np.sin(t)
                overlap = left[-xfade_samples:] * fade_out + right[:xfade_samples] * fade_in
                chunks.append(left[:-xfade_samples])
                chunks.append(overlap)
                chunks.append(right[xfade_samples:])
            else:
                chunks.append(left)
                chunks.append(right)
        else:
            chunks.append(wav[seg_start:seg_end])
        fi = fj

    return np.concatenate(chunks, axis=0) if chunks else wav


def postprocess_and_validate_clip(
    wav_path: Path,
    meta_path: Path,
    *,
    trim_silence_db: float = -42.0,
    max_internal_silence_ms: int = 450,
    pad_silence_ms: int = 35,
    target_peak_dbfs: float = -2.0,
    max_clip_duration_sec: float = 25.0,
    compressed_silence_ms: int = 300,
) -> dict[str, Any]:
    """Trim edges, compress dead internal pauses, soft-limit peak, validate, and rewrite PCM24."""
    raw, sr = sf.read(str(wav_path), dtype="float64", always_2d=True)
    mono = raw.mean(axis=1)
    if mono.size == 0 or not np.all(np.isfinite(mono)):
        raise DubPipeError(
            f"Synthesized clip '{wav_path}' is empty or contains non-finite samples."
        )

    mono = mono - float(np.mean(mono))
    raw_peak = float(np.max(np.abs(mono)))
    raw_peak_dbfs = _SILENCE_FLOOR_DBFS if raw_peak <= 0.0 else 20.0 * math.log10(raw_peak)
    if raw_peak_dbfs <= -40.0:
        raise DubPipeError(
            f"Synthesized clip '{wav_path}' is too quiet / silent (peak={raw_peak_dbfs:.2f} dBFS)."
        )

    thresh_lin = 10.0 ** (trim_silence_db / 20.0)
    is_silent, frame_len = _frame_rms_mask(mono, int(sr), frame_ms=20, thresh_lin=thresh_lin)
    loud_frames = np.where(~is_silent)[0]
    if loud_frames.size == 0:
        raise DubPipeError(
            f"Synthesized clip '{wav_path}' has no frames above {trim_silence_db} dBFS."
        )

    pad_samples = int(round(sr * (pad_silence_ms / 1000.0)))
    lead = max(0, int(loud_frames[0]) * frame_len - pad_samples)
    trail = min(mono.size, int(loud_frames[-1] + 1) * frame_len + pad_samples)
    trimmed = mono[lead:trail]

    compressed = _compress_internal_silence(
        trimmed,
        int(sr),
        thresh_lin=thresh_lin,
        max_internal_silence_ms=max_internal_silence_ms,
        keep_silence_ms=compressed_silence_ms,
    )

    limited = soft_peak_limit(compressed, knee_dbfs=-3.5, target_peak_dbfs=target_peak_dbfs)

    # Apply 10 ms edge fades
    fade_len = min(limited.size // 4, max(1, int(round(sr * 0.010))))
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, fade_len, dtype=np.float64)
        limited[:fade_len] *= ramp
        limited[-fade_len:] *= ramp[::-1]

    # Guard final peak ceiling strictly <= target_peak_dbfs
    final_peak = float(np.max(np.abs(limited))) if limited.size else 0.0
    ceiling = 10.0 ** (target_peak_dbfs / 20.0)
    if final_peak > ceiling and final_peak > 0.0:
        limited *= ceiling / final_peak
        final_peak = ceiling

    final_peak_dbfs = (
        _SILENCE_FLOOR_DBFS if final_peak <= 0.0 else round(20.0 * math.log10(final_peak), 2)
    )

    actual_ms = int(round((limited.size / sr) * 1000.0))
    max_ms = int(round(max_clip_duration_sec * 1000.0))
    if actual_ms < 150 or actual_ms > max_ms:
        raise DubPipeError(
            f"Clip '{wav_path}' duration {actual_ms} ms outside valid bounds [150, {max_ms}] ms."
        )

    final_silent, _ = _frame_rms_mask(limited, int(sr), frame_ms=20, thresh_lin=thresh_lin)
    internal_silence_ratio = round(float(np.mean(final_silent)), 4) if final_silent.size else 0.0

    tmp_wav = wav_path.with_suffix(wav_path.suffix + ".tmp")
    sf.write(str(tmp_wav), np.clip(limited, -1.0, 1.0), int(sr), subtype="PCM_24", format="WAV")
    os.replace(tmp_wav, wav_path)

    meta = read_meta(meta_path) or {}
    meta.update(
        {
            "sample_rate": int(sr),
            "actual_ms": actual_ms,
            "peak_dbfs": final_peak_dbfs,
            "internal_silence_ratio": internal_silence_ratio,
        }
    )
    write_meta_atomic(meta_path, meta)
    return meta
