"""Stage 8 handler: smooth ducking, LUFS normalize, exact-length remux (-c:v copy), 12-check QC."""

from __future__ import annotations

import json
import math
import os
import time
from math import gcd
from pathlib import Path

import numpy as np
import pyloudnorm as pyln
import soundfile as sf
from scipy.signal import resample_poly

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest, Segment, StageTelemetry
from dubpipe.providers.tts.clip_utils import soft_peak_limit
from dubpipe.quality.evaluator import evaluate_job_quality
from dubpipe.utils.ffmpeg import run_ffmpeg
from dubpipe.utils.paths import resolve_project_path

MASTER_SAMPLE_RATE = 48000


def fit_to_exact_samples(audio: np.ndarray, target_samples: int, sr: int) -> np.ndarray:
    """Zero-pad if short or trim with 25 ms tail fade-out if long (no blind -shortest)."""
    if audio.shape[0] == target_samples:
        return audio
    if audio.shape[0] < target_samples:
        pad_len = target_samples - audio.shape[0]
        return np.pad(audio, ((0, pad_len), (0, 0)), mode="constant")
    trimmed = audio[:target_samples].copy()
    fade_len = min(target_samples, max(1, int(round(sr * 0.025))))
    if fade_len > 1:
        ramp = np.linspace(1.0, 0.0, fade_len, dtype=np.float64)[:, None]
        trimmed[-fade_len:] *= ramp
    return trimmed


def _compute_ducking_gain(
    vocals_stereo: np.ndarray,
    orig_segments: list[Segment],
    sr: int,
    *,
    bgm_stereo: np.ndarray | None = None,
    bgm_duck_db: float = -3.0,
    overlap_duck_db: float = -1.5,
    sfx_bleed_gate: bool = False,
    bleed_gate_db: float = -24.0,
    sfx_preserve_dbfs: float = -42.0,
) -> np.ndarray:
    """Compute smooth sample-level sidechain ducking + optional SFX-bed bleed gate.

    When `sfx_bleed_gate=True` (ultra-quiet SFX-only beds with no continuous music), quiet
    residual English bleed (`bgm_rms < sfx_preserve_dbfs`) inside original-speech windows where
    the Hindi dub is silent is smoothly attenuated by `bleed_gate_db`, while real SFX spikes
    (`>= sfx_preserve_dbfs`) pass through untouched.
    """
    n_samples = vocals_stereo.shape[0]
    ctrl_step = max(1, int(round(sr * 0.010)))  # 10 ms control grid
    n_ctrl = max(1, int(math.ceil(n_samples / ctrl_step)))
    voc_mono = vocals_stereo.mean(axis=1)
    bgm_mono = bgm_stereo.mean(axis=1) if bgm_stereo is not None else None

    orig_mask = np.zeros(n_ctrl, dtype=bool)
    for seg in orig_segments:
        c_start = max(0, int((seg.start_ms / 1000.0) * sr) // ctrl_step)
        c_end = min(n_ctrl, int(math.ceil((seg.end_ms / 1000.0) * sr / ctrl_step)))
        orig_mask[c_start:c_end] = True

    active_thresh = 10.0 ** (-45.0 / 20.0)
    sfx_keep_thresh = 10.0 ** (sfx_preserve_dbfs / 20.0)
    target_db = np.zeros(n_ctrl, dtype=np.float64)
    for ci in range(n_ctrl):
        s = ci * ctrl_step
        e = min(n_samples, s + ctrl_step)
        slc = voc_mono[s:e]
        rms = float(np.sqrt(np.mean(np.square(slc)))) if slc.size else 0.0
        if rms > active_thresh:
            target_db[ci] = overlap_duck_db if orig_mask[ci] else bgm_duck_db
        elif sfx_bleed_gate and orig_mask[ci] and bgm_mono is not None:
            bslc = bgm_mono[s:e]
            brms = float(np.sqrt(np.mean(np.square(bslc)))) if bslc.size else 0.0
            if brms < sfx_keep_thresh:
                target_db[ci] = bleed_gate_db

    # 25 ms attack / 180 ms release exponential follower (dt = 10 ms)
    atk_coef = math.exp(-0.010 / 0.025)
    rel_coef = math.exp(-0.010 / 0.180)
    env_db = np.zeros(n_ctrl, dtype=np.float64)
    cur = 0.0
    for ci in range(n_ctrl):
        tgt = float(target_db[ci])
        if tgt < cur:  # engaging duck (more negative dB)
            cur = atk_coef * cur + (1.0 - atk_coef) * tgt
        else:
            cur = rel_coef * cur + (1.0 - rel_coef) * tgt
        env_db[ci] = cur

    # 50 ms moving average smoothing (5 frames @ 10 ms)
    if n_ctrl >= 5:
        kernel = np.ones(5, dtype=np.float64) / 5.0
        env_db = np.convolve(env_db, kernel, mode="same")

    ctrl_x = np.arange(n_ctrl, dtype=np.float64) * ctrl_step
    sample_x = np.arange(n_samples, dtype=np.float64)
    smooth_db = np.interp(sample_x, ctrl_x, env_db)
    return (10.0 ** (smooth_db / 20.0))[:, None]


def _ensure_48k_stereo(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float64", always_2d=True)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    if int(sr) != MASTER_SAMPLE_RATE:
        factor = gcd(int(sr), MASTER_SAMPLE_RATE)
        data = resample_poly(data, MASTER_SAMPLE_RATE // factor, int(sr) // factor, axis=0)
    return data


def _write_json_atomic(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def run_mix_remux(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest:
    """Mix aligned vocals + ducked BGM, LUFS normalize, validate A/V length, remux -c:v copy."""
    t0 = time.perf_counter()

    if manifest.video_meta is None:
        raise DubPipeError("Stage 8 requires manifest.video_meta from Stage 1.")
    input_video = Path(manifest.input_video).resolve()
    if not input_video.is_file():
        raise DubPipeError(f"Input video not found: '{input_video}'")

    dub_rel = manifest.artifacts.dubbed_track_wav or "work/dub_vocals_aligned.wav"
    bgm_rel = manifest.artifacts.bgm_sfx_wav or "work/bgm_sfx.wav"
    dub_wav = (job_dir / dub_rel).resolve()
    bgm_wav = (job_dir / bgm_rel).resolve()
    if not dub_wav.is_file():
        raise DubPipeError(f"Aligned dub vocals WAV not found: '{dub_wav}'")
    if not bgm_wav.is_file():
        raise DubPipeError(f"BGM/SFX WAV not found: '{bgm_wav}'")

    outputs_dir = resolve_project_path(config.execution.outputs_dir)
    outputs_dir.mkdir(parents=True, exist_ok=True)
    output_video = (outputs_dir / f"{input_video.stem}_{manifest.target_lang}.mp4").resolve()
    if output_video == input_video:
        raise DubPipeError("Refusing to overwrite the original input video.")

    target_samples = int(round((manifest.video_meta.duration_ms / 1000.0) * MASTER_SAMPLE_RATE))
    vocals = fit_to_exact_samples(_ensure_48k_stereo(dub_wav), target_samples, MASTER_SAMPLE_RATE)
    bgm = fit_to_exact_samples(_ensure_48k_stereo(bgm_wav), target_samples, MASTER_SAMPLE_RATE)

    sfx_bleed_gate = (
        manifest.separation_metrics is not None and manifest.separation_metrics.bgm_rms_dbfs < -45.0
    )
    duck_gain = _compute_ducking_gain(
        vocals,
        manifest.segments,
        MASTER_SAMPLE_RATE,
        bgm_stereo=bgm,
        bgm_duck_db=config.alignment.bgm_duck_db,
        overlap_duck_db=-1.5,
        sfx_bleed_gate=sfx_bleed_gate,
    )
    mixed = vocals + (bgm * duck_gain)

    # Target LUFS: match source loudness if sane [-24, -10], else default config target
    src_lufs = manifest.video_meta.audio_lufs
    if src_lufs is not None and -24.0 <= src_lufs <= -10.0:
        target_lufs = float(src_lufs)
    else:
        target_lufs = float(config.alignment.target_lufs)

    if target_samples >= int(math.ceil(MASTER_SAMPLE_RATE * 0.4)):
        meter = pyln.Meter(MASTER_SAMPLE_RATE)
        cur_lufs = float(meter.integrated_loudness(mixed))
        if math.isfinite(cur_lufs) and cur_lufs > -60.0:
            gain_db = max(-18.0, min(18.0, target_lufs - cur_lufs))
            mixed = mixed * (10.0 ** (gain_db / 20.0))

    # Smooth limiter keeping headroom comfortably below true_peak_dbtp (-1.0 dBTP)
    limiter_ceil_db = min(-1.1, config.alignment.true_peak_dbtp - 0.1)
    mixed = soft_peak_limit(mixed, knee_dbfs=-3.0, target_peak_dbfs=limiter_ceil_db)
    peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
    ceil_lin = 10.0 ** (limiter_ceil_db / 20.0)
    if peak > ceil_lin and peak > 0.0:
        mixed *= ceil_lin / peak

    final_mix_wav = job_dir / "work" / "final_mix.wav"
    tmp_mix = final_mix_wav.with_suffix(final_mix_wav.suffix + ".tmp")
    sf.write(
        str(tmp_mix),
        np.clip(mixed, -1.0, 1.0),
        MASTER_SAMPLE_RATE,
        subtype="PCM_24",
        format="WAV",
    )
    os.replace(tmp_mix, final_mix_wav)

    # Explicit A/V duration check before remux (NEVER rely on -shortest)
    mix_info = sf.info(str(final_mix_wav))
    final_mix_ms = int(round((mix_info.frames / mix_info.samplerate) * 1000.0))
    av_delta_ms = abs(final_mix_ms - manifest.video_meta.duration_ms)
    if av_delta_ms > config.alignment.max_av_delta_ms:
        raise DubPipeError(
            f"final_mix.wav duration mismatch: mix={final_mix_ms} ms vs "
            f"video={manifest.video_meta.duration_ms} ms (delta={av_delta_ms} ms > "
            f"{config.alignment.max_av_delta_ms} ms)"
        )

    # Bitstream-identical video copy remux (NO -shortest!)
    tmp_mp4 = output_video.with_name(output_video.stem + ".tmp.mp4")
    run_ffmpeg(
        [
            "-i",
            input_video,
            "-i",
            final_mix_wav,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map_metadata",
            "0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            config.alignment.audio_bitrate,
            "-ar",
            str(MASTER_SAMPLE_RATE),
            "-movflags",
            "+faststart",
            tmp_mp4,
        ],
        binary=config.binaries.ffmpeg,
        overwrite=True,
        timeout_sec=config.execution.worker_timeout_sec,
    )
    os.replace(tmp_mp4, output_video)

    manifest.artifacts.final_mix_wav = "work/final_mix.wav"
    manifest.artifacts.output_video_mp4 = str(output_video)
    manifest.artifacts.quality_report_json = "quality_report.json"

    report = evaluate_job_quality(manifest, job_dir, config, target_lufs=target_lufs)
    _write_json_atomic(job_dir / "quality_report.json", report.model_dump_json(indent=2) + "\n")

    for seg in manifest.segments:
        seg.status.quality = "completed"

    manifest.telemetry["mix_remux"] = StageTelemetry(
        stage="mix_remux",
        worker_name="s8_mix_remux",
        venv="core",
        model_id="ffmpeg_copy_aac",
        status="ok",
        device_used="cpu",
        fallback_used=False,
        elapsed_sec=round(time.perf_counter() - t0, 2),
    )

    # Touch json import check avoided — validate written JSON exists
    if not (job_dir / "quality_report.json").is_file():
        raise DubPipeError("Failed to persist quality_report.json")
    json.loads((job_dir / "quality_report.json").read_text(encoding="utf-8"))
    return manifest
