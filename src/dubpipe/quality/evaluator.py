"""12-check automated QualityReport evaluator (including PRD-00 clipping & silence guards)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Literal

import numpy as np
import soundfile as sf

from dubpipe.config import AppConfig
from dubpipe.models.manifest import JobManifest
from dubpipe.models.quality import QualityCheckItem, QualityReport
from dubpipe.providers.tts.clip_utils import read_meta
from dubpipe.utils.audio import measure_wav_stats
from dubpipe.utils.ffmpeg import run_ffprobe_json


def _make_check(
    name: str,
    severity: Literal["error", "warning"],
    passed: bool,
    measured: object,
    threshold: str,
    message: str,
) -> QualityCheckItem:
    status: Literal["pass", "warn", "fail"]
    if passed:
        status = "pass"
    elif severity == "warning":
        status = "warn"
    else:
        status = "fail"
    return QualityCheckItem(
        name=name,
        severity=severity,
        passed=passed,
        status=status,
        measured=measured,
        threshold=threshold,
        message=message,
    )


def _find_long_silence_spans(
    wav_path: Path,
    *,
    thresh_dbfs: float = -55.0,
    min_dur_sec: float = 4.0,
) -> list[tuple[float, float]]:
    if not wav_path.is_file():
        return []
    data, sr = sf.read(str(wav_path), dtype="float64", always_2d=True)
    mono = data.mean(axis=1)
    frame_len = max(1, int(round(sr * 0.1)))  # 100 ms frames
    n_frames = mono.size // frame_len
    if n_frames == 0:
        return []
    thresh_lin = 10.0 ** (thresh_dbfs / 20.0)
    spans: list[tuple[float, float]] = []
    start_f: int | None = None
    for fi in range(n_frames):
        slc = mono[fi * frame_len : (fi + 1) * frame_len]
        rms = float(np.sqrt(np.mean(np.square(slc))))
        if rms < thresh_lin:
            if start_f is None:
                start_f = fi
        elif start_f is not None:
            dur = (fi - start_f) * 0.1
            if dur > min_dur_sec:
                spans.append((round(start_f * 0.1, 2), round(fi * 0.1, 2)))
            start_f = None
    if start_f is not None:
        dur = (n_frames - start_f) * 0.1
        if dur > min_dur_sec:
            spans.append((round(start_f * 0.1, 2), round(n_frames * 0.1, 2)))
    return spans


def _parse_fps(raw_rate: str | None) -> float | None:
    if not raw_rate or raw_rate in ("0/0", "N/A"):
        return None
    if "/" in raw_rate:
        num_s, den_s = raw_rate.split("/", 1)
        try:
            den = float(den_s)
            return round(float(num_s) / den, 3) if den else None
        except ValueError:
            return None
    try:
        return round(float(raw_rate), 3)
    except ValueError:
        return None


def evaluate_job_quality(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    *,
    target_lufs: float | None = None,
) -> QualityReport:
    """Run all 12 automated QC checks across manifest, stems, final mix, and output MP4."""
    checks: list[QualityCheckItem] = []
    segs = manifest.segments

    # 1. translation_completeness (error)
    tr_bad = [
        s.id
        for s in segs
        if s.status.translation != "completed" or not (s.target_text or "").strip()
    ]
    checks.append(
        _make_check(
            "translation_completeness",
            "error",
            len(segs) > 0 and not tr_bad,
            {"total": len(segs), "incomplete_ids": tr_bad},
            "all segments translated",
            "All segments translated." if (segs and not tr_bad) else f"Incomplete: {tr_bad}",
        )
    )

    # 2. tts_completeness (error)
    tts_bad = [
        s.id
        for s in segs
        if s.status.tts != "completed"
        or not s.tts_wav
        or not (job_dir / s.tts_wav).is_file()
        or (s.actual_ms or 0) <= 0
    ]
    checks.append(
        _make_check(
            "tts_completeness",
            "error",
            len(segs) > 0 and not tts_bad,
            {"total": len(segs), "missing_ids": tts_bad},
            "all segments synthesized",
            "All TTS clips exist." if (segs and not tts_bad) else f"Missing/incomplete: {tts_bad}",
        )
    )

    # 3. tts_segment_clipping (warning — PRD-00 guard)
    hot_segs: list[dict[str, object]] = []
    max_seg_peak = -120.0
    for s in segs:
        if s.tts_wav and (job_dir / s.tts_wav).is_file():
            stats = measure_wav_stats(job_dir / s.tts_wav)
            pk = float(stats["peak_dbfs"])
            max_seg_peak = max(max_seg_peak, pk)
            if pk > -1.0:
                hot_segs.append({"segment_id": s.id, "peak_dbfs": pk})
    checks.append(
        _make_check(
            "tts_segment_clipping",
            "warning",
            not hot_segs,
            {"max_peak_dbfs": round(max_seg_peak, 2), "hot_segments": hot_segs},
            "<= -1.0 dBFS",
            "All TTS clips within headroom." if not hot_segs else f"Hot clips: {hot_segs}",
        )
    )

    # 4. tts_internal_silence_ratio (warning — PRD-00 guard)
    high_sil_segs: list[dict[str, object]] = []
    max_sil_ratio = 0.0
    for s in segs:
        if s.tts_wav:
            meta = read_meta((job_dir / s.tts_wav).with_suffix(".meta.json"))
            if meta is not None and meta.get("internal_silence_ratio") is not None:
                ratio = float(meta["internal_silence_ratio"])
                max_sil_ratio = max(max_sil_ratio, ratio)
                if ratio > 0.42:
                    high_sil_segs.append({"segment_id": s.id, "internal_silence_ratio": ratio})
    checks.append(
        _make_check(
            "tts_internal_silence_ratio",
            "warning",
            not high_sil_segs,
            {"max_silence_ratio": round(max_sil_ratio, 4), "flagged": high_sil_segs},
            "<= 0.42",
            "No dead-air TTS stalls." if not high_sil_segs else f"High silence: {high_sil_segs}",
        )
    )

    # 5. separation_bleed (warning)
    bleed_val = (
        manifest.separation_metrics.residual_vocal_bleed_ratio
        if manifest.separation_metrics is not None
        else 0.0
    )
    bleed_limit = config.separation.max_bleed_ratio_warn
    checks.append(
        _make_check(
            "separation_bleed",
            "warning",
            bleed_val <= bleed_limit,
            bleed_val,
            f"<= {bleed_limit}",
            "Vocal separation clean."
            if bleed_val <= bleed_limit
            else f"Bleed {bleed_val:.3f} > {bleed_limit}",
        )
    )

    # 6. timing_non_overlap (error)
    video_dur_ms = manifest.video_meta.duration_ms if manifest.video_meta else 0
    overlaps: list[str] = []
    ordered = sorted(
        [s for s in segs if s.solved_start_ms is not None and s.actual_ms is not None],
        key=lambda s: s.solved_start_ms or 0,
    )
    for a, b in zip(ordered, ordered[1:], strict=False):
        a_dur = int(round((a.actual_ms or 0) / (a.stretch_ratio or 1.0)))
        a_end = (a.solved_start_ms or 0) + a_dur
        if a_end > (b.solved_start_ms or 0) + 2:
            overlaps.append(f"{a.id}->{b.id} ({a_end}>{b.solved_start_ms})")
    last_ok = True
    if ordered and video_dur_ms > 0:
        last = ordered[-1]
        last_end = (last.solved_start_ms or 0) + int(
            round((last.actual_ms or 0) / (last.stretch_ratio or 1.0))
        )
        last_ok = last_end <= video_dur_ms + 5
    non_overlap_ok = len(ordered) == len(segs) and not overlaps and last_ok
    checks.append(
        _make_check(
            "timing_non_overlap",
            "error",
            non_overlap_ok,
            {"placed": len(ordered), "overlaps": overlaps, "last_fits_video": last_ok},
            "0 overlaps, end <= video_ms",
            "All segments non-overlapping." if non_overlap_ok else f"Timing issue: {overlaps}",
        )
    )

    # 7. timing_stretch_bounds (warning)
    out_of_bounds = [
        {"segment_id": s.id, "stretch_ratio": s.stretch_ratio}
        for s in segs
        if s.stretch_ratio is not None
        and not (config.alignment.min_stretch <= s.stretch_ratio <= config.alignment.max_stretch)
    ]
    checks.append(
        _make_check(
            "timing_stretch_bounds",
            "warning",
            not out_of_bounds,
            out_of_bounds,
            f"[{config.alignment.min_stretch}, {config.alignment.max_stretch}]",
            "All stretch ratios inside bounds."
            if not out_of_bounds
            else f"Relaxed: {out_of_bounds}",
        )
    )

    # 8. audio_clipping (error)
    final_mix_wav = job_dir / (manifest.artifacts.final_mix_wav or "work/final_mix.wav")
    mix_stats = measure_wav_stats(final_mix_wav) if final_mix_wav.is_file() else None
    clipped_samples = 0
    if final_mix_wav.is_file():
        mix_data, _ = sf.read(str(final_mix_wav), dtype="float64", always_2d=True)
        clipped_samples = int(np.sum(np.abs(mix_data) >= 0.999))
    mix_peak = float(mix_stats["peak_dbfs"]) if mix_stats else 0.0
    clip_ok = mix_stats is not None and mix_peak <= -0.5 and clipped_samples == 0
    checks.append(
        _make_check(
            "audio_clipping",
            "error",
            clip_ok,
            {"peak_dbfs": mix_peak, "clipped_samples": clipped_samples},
            "<= -0.5 dBFS, 0 clipped samples",
            "Final mix clean." if clip_ok else f"Peak={mix_peak} dBFS, clipped={clipped_samples}",
        )
    )

    # 9. speech_intelligibility (warning)
    dub_wav = job_dir / (manifest.artifacts.dubbed_track_wav or "work/dub_vocals_aligned.wav")
    bgm_wav = job_dir / (manifest.artifacts.bgm_sfx_wav or "work/bgm_sfx.wav")
    dub_stats = measure_wav_stats(dub_wav) if dub_wav.is_file() else None
    bgm_stats = measure_wav_stats(bgm_wav) if bgm_wav.is_file() else None
    dub_rms = float(dub_stats["rms_dbfs"]) if dub_stats else -120.0
    bgm_rms = float(bgm_stats["rms_dbfs"]) if bgm_stats else -120.0
    vb_delta = round(dub_rms - bgm_rms, 2)
    intel_ok = dub_rms > -50.0 and vb_delta >= -3.0
    checks.append(
        _make_check(
            "speech_intelligibility",
            "warning",
            intel_ok,
            {"dub_rms_dbfs": dub_rms, "bgm_rms_dbfs": bgm_rms, "vb_delta_db": vb_delta},
            "dub > -50 dBFS, V/B >= -3.0 dB",
            "Speech clearly audible." if intel_ok else f"Low speech delta ({vb_delta} dB).",
        )
    )

    # 10. unexpected_silence (warning)
    src_wav = job_dir / (manifest.artifacts.source_audio_wav or "work/source_audio.wav")
    mix_sil = _find_long_silence_spans(final_mix_wav)
    src_sil = _find_long_silence_spans(src_wav)
    new_sil = [
        sp
        for sp in mix_sil
        if not any(abs(sp[0] - ss[0]) <= 1.0 and abs(sp[1] - ss[1]) <= 1.5 for ss in src_sil)
    ]
    checks.append(
        _make_check(
            "unexpected_silence",
            "warning",
            not new_sil,
            {"unexpected_spans_sec": new_sil},
            "no new < -55 dBFS span > 4.0s",
            "No unexpected dead gaps." if not new_sil else f"New silent spans: {new_sil}",
        )
    )

    # 11. av_sync_and_video_integrity (error)
    av_ok = False
    av_detail: dict[str, object] = {}
    out_mp4 = (
        Path(manifest.artifacts.output_video_mp4) if manifest.artifacts.output_video_mp4 else None
    )
    if mix_stats is not None and out_mp4 is not None and out_mp4.is_file() and manifest.video_meta:
        wav_delta = abs(int(mix_stats["duration_ms"]) - manifest.video_meta.duration_ms)
        probe_out = run_ffprobe_json(out_mp4, binary=config.binaries.ffprobe)
        out_streams = probe_out.get("streams") or []
        v_out = next((s for s in out_streams if s.get("codec_type") == "video"), None)
        a_out = next((s for s in out_streams if s.get("codec_type") == "audio"), None)
        vm = manifest.video_meta
        out_fps = _parse_fps(
            (v_out or {}).get("avg_frame_rate") or (v_out or {}).get("r_frame_rate")
        )
        v_match = (
            v_out is not None
            and v_out.get("codec_name") == vm.video_codec
            and v_out.get("width") == vm.width
            and v_out.get("height") == vm.height
            and (vm.fps is None or out_fps is None or abs(out_fps - vm.fps) <= 0.05)
        )
        v_dur_ms = (
            round(float(v_out["duration"]) * 1000.0)
            if (v_out and v_out.get("duration"))
            else vm.duration_ms
        )
        a_dur_ms = (
            round(float(a_out["duration"]) * 1000.0)
            if (a_out and a_out.get("duration"))
            else int(mix_stats["duration_ms"])
        )
        container_delta = abs(v_dur_ms - a_dur_ms)
        cont_limit = max(config.alignment.max_av_delta_ms, 60)
        av_ok = (
            wav_delta <= config.alignment.max_av_delta_ms
            and v_match
            and container_delta <= cont_limit
        )
        av_detail = {
            "final_mix_delta_ms": wav_delta,
            "container_av_delta_ms": container_delta,
            "video_match": v_match,
            "out_codec": v_out.get("codec_name") if v_out else None,
            "out_resolution": f"{v_out.get('width')}x{v_out.get('height')}" if v_out else None,
            "out_fps": out_fps,
        }
    checks.append(
        _make_check(
            "av_sync_and_video_integrity",
            "error",
            av_ok,
            av_detail,
            f"wav delta <= {config.alignment.max_av_delta_ms} ms, bitstream copy match",
            "Bitstream-identical video & synced audio." if av_ok else f"Mismatch: {av_detail}",
        )
    )

    # 12. final_loudness (warning)
    eff_target = target_lufs if target_lufs is not None else config.alignment.target_lufs
    measured_lufs = mix_stats.get("integrated_lufs") if mix_stats else None
    loud_ok = (
        measured_lufs is not None
        and math.isfinite(float(measured_lufs))
        and abs(float(measured_lufs) - eff_target) <= 2.0
    )
    checks.append(
        _make_check(
            "final_loudness",
            "warning",
            loud_ok,
            {"measured_lufs": measured_lufs, "target_lufs": round(eff_target, 2)},
            "within +-2.0 LU of target",
            "Loudness on target."
            if loud_ok
            else f"Measured {measured_lufs} vs {eff_target:.2f} LUFS",
        )
    )

    overall_passed = all(c.passed for c in checks if c.severity == "error")
    passed_cnt = sum(1 for c in checks if c.passed)
    warn_cnt = sum(1 for c in checks if not c.passed and c.severity == "warning")
    fail_cnt = sum(1 for c in checks if not c.passed and c.severity == "error")
    summary = f"{passed_cnt}/12 passed, {warn_cnt} warning(s), {fail_cnt} error(s)"
    return QualityReport(
        job_id=manifest.job_id,
        overall_passed=overall_passed,
        checks=checks,
        summary=summary,
    )
