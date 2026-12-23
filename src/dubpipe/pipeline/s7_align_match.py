"""Stage 7 handler: global LP alignment, optional 1x overflow rewrite, stretch, and RMS match."""

from __future__ import annotations

import inspect
import json
import logging
import math
import os
import time
from math import gcd
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, resample_poly, sosfiltfilt

from dubpipe.config import AppConfig
from dubpipe.exceptions import AllKeysExhaustedError, DubPipeError
from dubpipe.models.manifest import JobManifest, PauseState, Segment, StageTelemetry, save_manifest
from dubpipe.pipeline.s6_synthesize import run_synthesize
from dubpipe.pipeline.timeline_solver import (
    identify_overflow_candidates,
    solve_strict_timeline,
    solve_with_overflow_policy,
)
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.providers.tts.clip_utils import soft_peak_limit
from dubpipe.quality.syllable_estimator import estimate_aksharas
from dubpipe.utils.paths import get_manifest_path
from dubpipe.utils.rubberband import resolve_rubberband_backend, time_stretch_wav

logger = logging.getLogger(__name__)

MASTER_SAMPLE_RATE = 48000
_EMPIRICAL_PARLER_AKSHARAS_PER_SEC = 6.0


def _active_rms_dbfs(mono: np.ndarray, sr: int) -> float:
    frame_len = max(1, int(round(sr * 0.02)))
    n_frames = mono.size // frame_len
    if n_frames == 0:
        rms = float(np.sqrt(np.mean(np.square(mono)))) if mono.size else 0.0
    else:
        frames = mono[: n_frames * frame_len].reshape(n_frames, frame_len)
        f_rms = np.sqrt(np.mean(np.square(frames), axis=1))
        active = f_rms[f_rms > 10.0 ** (-42.0 / 20.0)]
        rms = float(np.sqrt(np.mean(np.square(active)))) if active.size else float(np.mean(f_rms))
    if rms <= 1e-12:
        return -120.0
    return 20.0 * math.log10(rms)


_EQ_BAND_CENTERS_HZ = np.array(
    [110.0, 180.0, 280.0, 440.0, 700.0, 1100.0, 1750.0, 2750.0, 4300.0, 6800.0, 10000.0],
    dtype=np.float64,
)


def _compute_active_band_profile_db(mono: np.ndarray, sr: int) -> np.ndarray | None:
    """Measure active-speech log-band spectrum (dB rel to broadband mid 440-1100 Hz)."""
    if mono.size < 512 or sr <= 2000:
        return None
    n_fft = 2048
    hop = 512
    thresh_lin = 10.0 ** (-42.0 / 20.0)
    win = np.hanning(n_fft)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    frames: list[np.ndarray] = []
    for start in range(0, mono.size - n_fft + 1, hop):
        frame = mono[start : start + n_fft]
        if float(np.sqrt(np.mean(np.square(frame)))) >= thresh_lin:
            mag2 = np.square(np.abs(np.fft.rfft(frame * win)))
            frames.append(mag2)
    if not frames:
        return None
    avg_pow = np.mean(np.vstack(frames), axis=0)

    edges = np.sqrt(_EQ_BAND_CENTERS_HZ[:-1] * _EQ_BAND_CENTERS_HZ[1:])
    lo_edges = np.concatenate(([80.0], edges))
    hi_edges = np.concatenate((edges, [min(sr * 0.48, 12500.0)]))

    band_db = np.zeros(_EQ_BAND_CENTERS_HZ.size, dtype=np.float64)
    for idx, (lo, hi) in enumerate(zip(lo_edges, hi_edges, strict=True)):
        mask = (freqs >= lo) & (freqs < hi)
        pwr = float(np.mean(avg_pow[mask])) if np.any(mask) else 1e-12
        band_db[idx] = 10.0 * math.log10(max(1e-12, pwr))

    # Anchor each clip's profile at its 440-1100 Hz speech body so EQ fixes timbre, not volume
    body_ref = float(np.mean(band_db[3:6]))
    return band_db - body_ref


def compute_reference_band_profile(clips: list[np.ndarray], sr: int) -> np.ndarray | None:
    """Compute reel-wide median speech EQ profile across all clips for voice consistency."""
    profiles = [p for c in clips if (p := _compute_active_band_profile_db(c, sr)) is not None]
    if len(profiles) < 2:
        return None
    return np.median(np.vstack(profiles), axis=0)


def apply_ltas_eq_match(
    mono: np.ndarray,
    ref_profile_db: np.ndarray,
    sr: int,
    *,
    strength: float = 0.72,
    max_gain_db: float = 8.0,
) -> np.ndarray:
    """Apply smooth zero-phase EQ curve pulling outlier mic/room tones toward median voice."""
    clip_prof = _compute_active_band_profile_db(mono, sr)
    if clip_prof is None or mono.size < 512:
        return mono
    delta_db = np.clip(strength * (ref_profile_db - clip_prof), -max_gain_db, max_gain_db)
    freqs = np.fft.rfftfreq(mono.size, d=1.0 / sr)
    safe_freqs = np.maximum(freqs, 20.0)
    log_f = np.log2(safe_freqs)
    log_centers = np.log2(_EQ_BAND_CENTERS_HZ)
    gain_db = np.interp(log_f, log_centers, delta_db, left=delta_db[0] * 0.5, right=delta_db[-1])
    gain_lin = np.power(10.0, gain_db / 20.0)
    spec = np.fft.rfft(mono)
    return np.fft.irfft(spec * gain_lin, n=mono.size)


def match_clip_loudness_and_filter(
    mono: np.ndarray,
    sr: int,
    *,
    target_rms_dbfs: float | None,
    edge_fade_ms: int = 12,
    ref_profile_db: np.ndarray | None = None,
) -> np.ndarray:
    """Apply 95 Hz HPF, 12 kHz LPF, optional LTAS EQ match, RMS match, -1.5 dBFS limit, fades."""
    arr = np.asarray(mono, dtype=np.float64).squeeze()
    if arr.size == 0:
        return arr

    # 95 Hz HPF removes sub-bass boom shifts; 12 kHz LPF tames synthetic HF whisper hiss
    if arr.size > 30 and sr > 240:
        hp = butter(2, 95.0, btype="highpass", fs=sr, output="sos")
        arr = sosfiltfilt(hp, arr)
    if arr.size > 30 and sr > 26000:
        lp = butter(2, 12000.0, btype="lowpass", fs=sr, output="sos")
        arr = sosfiltfilt(lp, arr)

    if ref_profile_db is not None:
        arr = apply_ltas_eq_match(arr, ref_profile_db, sr)

    if target_rms_dbfs is not None:
        cur_rms_db = _active_rms_dbfs(arr, sr)
        if cur_rms_db > -60.0:
            gain_db = max(-9.0, min(9.0, target_rms_dbfs - cur_rms_db))
            arr = arr * (10.0 ** (gain_db / 20.0))

    arr = soft_peak_limit(arr, knee_dbfs=-3.0, target_peak_dbfs=-1.5)

    fade_len = min(arr.size // 4, max(1, int(round(sr * (edge_fade_ms / 1000.0)))))
    if fade_len > 1:
        t = np.linspace(0.0, math.pi / 2.0, fade_len, dtype=np.float64)
        arr[:fade_len] *= np.sin(t)
        arr[-fade_len:] *= np.cos(t)

    return arr


def _maybe_run_overflow_rewrite(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    video_duration_ms: int,
    *,
    registry: ProviderRegistry | None = None,
) -> list[int]:
    """Attempt at most 1 batched LLM shortening pass for overflowing non-manual segments."""
    if not (
        config.alignment.allow_llm_overflow_rewrite and config.execution.allow_external_translation
    ):
        return []

    active_reg = registry or create_default_registry(config)
    try:
        translator = active_reg.get_translator()
    except Exception as exc:
        logger.warning("Stage 7 overflow rewrite skipped (translator unavailable): %s", exc)
        return []

    rewrite_fn = getattr(translator, "rewrite_segments_shorter", None)
    if rewrite_fn is None:
        return []

    candidates = identify_overflow_candidates(
        manifest.segments, video_duration_ms, config.alignment.max_stretch
    )
    seg_by_id = {s.id: s for s in manifest.segments}
    eligible: list[tuple[Segment, int]] = []
    for sid, target_max_ms in candidates:
        seg = seg_by_id.get(sid)
        if seg is None or seg.manual_override or seg.rewrite_attempts >= 1:
            continue
        max_aksharas = max(3, int((target_max_ms / 1000.0) * _EMPIRICAL_PARLER_AKSHARAS_PER_SEC))
        eligible.append((seg, max_aksharas))

    if not eligible:
        return []

    vocals_path: Path | None = None
    if manifest.artifacts.vocals_raw_wav:
        candidate = (job_dir / manifest.artifacts.vocals_raw_wav).resolve()
        if candidate.is_file():
            vocals_path = candidate

    def _checkpoint_align_pause(
        exc: Exception, last_key_id: int | None, earliest_iso: str | None
    ) -> None:
        manifest.stage_status["align"] = "paused_no_keys"
        manifest.pause_state = PauseState(
            paused_stage="align",
            next_retry_at=earliest_iso,
            last_key_id=last_key_id,
            reason=str(exc)[:500],
            context_json=json.dumps({"overflow_segment_ids": [s.id for s, _ in eligible]}),
        )
        save_manifest(manifest, get_manifest_path(job_dir))

    logger.info(
        "Stage 7: Running 1-pass overflow rewrite on segments %s",
        [s.id for s, _ in eligible],
    )
    rw_candidates: dict[str, object] = {
        "style": manifest.dubbing_style,
        "context_segments": manifest.segments,
        "audio_path": vocals_path,
        "job_id": manifest.job_id,
        "checkpoint_cb": _checkpoint_align_pause,
    }
    sig = inspect.signature(rewrite_fn)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    rw_kwargs = (
        rw_candidates
        if has_var_kw
        else {k: v for k, v in rw_candidates.items() if k in sig.parameters}
    )
    try:
        rewritten = rewrite_fn(
            eligible,
            manifest.source_lang,
            manifest.target_lang,
            **rw_kwargs,
        )
    except AllKeysExhaustedError as exc:
        _checkpoint_align_pause(exc, exc.last_key_id, exc.earliest_recovery)
        raise
    rewritten_ids: list[int] = []
    for res in rewritten:
        seg = seg_by_id.get(res.segment_id)
        if seg is None:
            continue
        seg.target_text = res.target_text
        seg.acting = res.acting
        seg.estimated_aksharas = estimate_aksharas(res.target_text, manifest.target_lang)
        seg.rewrite_attempts += 1
        seg.status.tts = "stale"
        rewritten_ids.append(seg.id)

    if rewritten_ids:
        run_synthesize(manifest, job_dir, config, registry=active_reg)
    return rewritten_ids


def run_align(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    *,
    registry: ProviderRegistry | None = None,
) -> JobManifest:
    """Solve global timeline, optionally rewrite overflows once, stretch, match, and assemble."""
    t0 = time.perf_counter()

    if manifest.video_meta is None:
        raise DubPipeError("Stage 7 requires manifest.video_meta from Stage 1.")
    if not manifest.segments:
        raise DubPipeError("Stage 7 requires synthesized segments from Stage 6.")

    for seg in manifest.segments:
        if seg.status.tts != "completed" or not seg.tts_wav:
            raise DubPipeError(f"Stage 7 requires completed TTS for segment {seg.id}.")
        if not (job_dir / seg.tts_wav).is_file():
            raise DubPipeError(f"TTS WAV missing for segment {seg.id}: '{seg.tts_wav}'")

    video_duration_ms = manifest.video_meta.duration_ms
    strict_sol = solve_strict_timeline(
        manifest.segments,
        video_duration_ms,
        min_stretch=config.alignment.min_stretch,
        max_stretch=config.alignment.max_stretch,
        min_gap_ms=config.alignment.min_gap_ms,
    )

    rewritten_ids: list[int] = []
    if not strict_sol.feasible:
        rewritten_ids = _maybe_run_overflow_rewrite(
            manifest,
            job_dir,
            config,
            video_duration_ms,
            registry=registry,
        )

    solution = solve_with_overflow_policy(
        manifest.segments,
        video_duration_ms,
        min_stretch=config.alignment.min_stretch,
        max_stretch=config.alignment.max_stretch,
        min_gap_ms=config.alignment.min_gap_ms,
        overflow_policy=config.alignment.overflow_policy,
        emergency_max_stretch=config.alignment.emergency_max_stretch,
    )

    if solution.relaxed_segment_ids:
        logger.warning(
            "Stage 7 relaxed stretch up to %.2fx on segments: %s",
            solution.max_stretch_used,
            solution.relaxed_segment_ids,
        )

    backend_name, _ = resolve_rubberband_backend(config)
    fallback_used = (backend_name != "rubberband_cli") or bool(solution.relaxed_segment_ids)
    fallback_reasons: list[str] = []
    if backend_name != "rubberband_cli":
        fallback_reasons.append("rubberband CLI missing; used FFmpeg librubberband")
    if solution.relaxed_segment_ids:
        fallback_reasons.append(f"relaxed stretch on segments {solution.relaxed_segment_ids}")
    if rewritten_ids:
        fallback_reasons.append(f"1x LLM overflow rewrite on segments {rewritten_ids}")

    aligned_dir = job_dir / "work" / "segs_aligned"
    aligned_dir.mkdir(parents=True, exist_ok=True)
    target_samples = int(round((video_duration_ms / 1000.0) * MASTER_SAMPLE_RATE))
    master_vocal = np.zeros((target_samples, 2), dtype=np.float64)

    seg_by_id = {s.id: s for s in manifest.segments}
    placements = solution.placements

    # Pass A: stretch & resample all clips so we can compute a unified reel-wide LTAS EQ target
    # and coherent RMS baseline (eliminates chunk-to-chunk mic/room tone jumps!).
    stretched_clips: list[tuple[object, Segment, Path, np.ndarray]] = []
    rms_values = [
        s.prosody.rms_dbfs
        for s in manifest.segments
        if s.prosody is not None and s.prosody.rms_dbfs is not None
    ]
    median_rms_dbfs = float(np.median(rms_values)) if rms_values else None

    for pl in placements:
        seg = seg_by_id[pl.segment_id]
        in_wav = (job_dir / (seg.tts_wav or "")).resolve()
        out_wav = aligned_dir / f"seg_{seg.id:03d}_aligned.wav"

        time_stretch_wav(in_wav, out_wav, pl.stretch_ratio, config)
        raw, sr = sf.read(str(out_wav), dtype="float64", always_2d=True)
        mono = raw.mean(axis=1)
        if int(sr) != MASTER_SAMPLE_RATE:
            factor = gcd(int(sr), MASTER_SAMPLE_RATE)
            mono = resample_poly(mono, MASTER_SAMPLE_RATE // factor, int(sr) // factor)
        stretched_clips.append((pl, seg, out_wav, mono))

    ref_profile_db = compute_reference_band_profile(
        [item[3] for item in stretched_clips], MASTER_SAMPLE_RATE
    )

    # Pass B: match EQ timbre + gentle clamped loudness (+-3 dB around reel median) & assemble
    for idx, (pl, seg, out_wav, mono) in enumerate(stretched_clips):
        seg_rms = seg.prosody.rms_dbfs if seg.prosody else None
        if seg_rms is not None and median_rms_dbfs is not None:
            target_rms = max(median_rms_dbfs - 3.0, min(median_rms_dbfs + 3.0, seg_rms))
        else:
            target_rms = seg_rms if seg_rms is not None else median_rms_dbfs

        matched = match_clip_loudness_and_filter(
            mono,
            MASTER_SAMPLE_RATE,
            target_rms_dbfs=target_rms,
            edge_fade_ms=config.alignment.edge_fade_ms,
            ref_profile_db=ref_profile_db,
        )

        # Save final matched 48 kHz clip back to seg_XXX_aligned.wav atomically
        tmp_seg = out_wav.with_suffix(out_wav.suffix + ".tmp")
        sf.write(
            str(tmp_seg),
            np.clip(matched, -1.0, 1.0),
            MASTER_SAMPLE_RATE,
            subtype="PCM_24",
            format="WAV",
        )
        os.replace(tmp_seg, out_wav)

        start_sample = max(
            0, min(target_samples, int(round((pl.solved_start_ms / 1000.0) * MASTER_SAMPLE_RATE)))
        )
        next_limit = (
            target_samples
            if idx == len(placements) - 1
            else max(
                start_sample,
                min(
                    target_samples,
                    int(round((placements[idx + 1].solved_start_ms / 1000.0) * MASTER_SAMPLE_RATE)),
                ),
            )
        )
        end_sample = min(next_limit, start_sample + matched.size)
        write_len = max(0, end_sample - start_sample)
        if write_len > 0:
            master_vocal[start_sample:end_sample, 0] += matched[:write_len]
            master_vocal[start_sample:end_sample, 1] += matched[:write_len]

        seg.solved_start_ms = pl.solved_start_ms
        seg.stretch_ratio = pl.stretch_ratio
        seg.aligned_wav = f"work/segs_aligned/{out_wav.name}"
        seg.status.alignment = "completed"
        if seg.status.quality == "completed":
            seg.status.quality = "stale"

    dub_path = job_dir / "work" / "dub_vocals_aligned.wav"
    tmp_dub = dub_path.with_suffix(dub_path.suffix + ".tmp")
    sf.write(
        str(tmp_dub),
        np.clip(master_vocal, -1.0, 1.0),
        MASTER_SAMPLE_RATE,
        subtype="PCM_24",
        format="WAV",
    )
    os.replace(tmp_dub, dub_path)

    manifest.artifacts.dubbed_track_wav = "work/dub_vocals_aligned.wav"
    manifest.telemetry["align"] = StageTelemetry(
        stage="align",
        worker_name="s7_align_match",
        venv="core",
        model_id=f"{solution.pass_used}/{backend_name}",
        status="ok",
        device_used="cpu",
        fallback_used=fallback_used,
        fallback_reason="; ".join(fallback_reasons) if fallback_reasons else None,
        elapsed_sec=round(time.perf_counter() - t0, 2),
    )
    return manifest
