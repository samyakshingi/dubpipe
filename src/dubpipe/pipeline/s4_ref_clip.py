"""Stage 4 handler: complete-sentence multi-candidate reference voice selector."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import time
from math import gcd
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    StageTelemetry,
    VoiceRef,
    VoiceRefCandidate,
)
from dubpipe.utils.prosody import estimate_clip_snr_db, estimate_f0_median_hz

logger = logging.getLogger(__name__)

_COMPLETE_END_RE = re.compile(r"""[.?!।]["'”’\)\]]*$""")
_WORD_RE = re.compile(r"[a-zA-Z0-9']+")


def ends_complete_sentence(text: str) -> bool:
    """Return True if text ends on sentence-terminal punctuation."""
    return bool(_COMPLETE_END_RE.search(text.strip()))


def is_valid_span_start(
    idx: int,
    segments: list[Segment],
    *,
    strict_sentences: bool = True,
) -> bool:
    if idx == 0:
        return True
    if ends_complete_sentence(segments[idx - 1].source_text):
        return True
    if not strict_sentences:
        pause_before = segments[idx].prosody.pause_before_ms if segments[idx].prosody else 0
        return (pause_before or 0) >= 300
    return False


def is_valid_span_end(
    idx: int,
    segments: list[Segment],
    *,
    strict_sentences: bool = True,
) -> bool:
    if ends_complete_sentence(segments[idx].source_text):
        return True
    if not strict_sentences:
        pause_after = segments[idx].prosody.pause_after_ms if segments[idx].prosody else 0
        return (pause_after or 0) >= 300 or idx == len(segments) - 1
    return False


def _has_large_internal_gap(
    segments: list[Segment],
    i: int,
    j: int,
    max_gap_ms: int = 1500,
) -> bool:
    for k in range(i, j):
        if (segments[k + 1].start_ms - segments[k].end_ms) > max_gap_ms:
            return True
    return False


def _collect_tier_spans(
    segments: list[Segment],
    *,
    min_ms: int,
    max_ms: int,
    strict_sentences: bool,
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    n = len(segments)
    for i in range(n):
        if not is_valid_span_start(i, segments, strict_sentences=strict_sentences):
            continue
        for j in range(i, n):
            if _has_large_internal_gap(segments, i, j):
                break
            dur_ms = segments[j].end_ms - segments[i].start_ms
            if dur_ms > max_ms:
                break
            if dur_ms >= min_ms and is_valid_span_end(
                j, segments, strict_sentences=strict_sentences
            ):
                spans.append((i, j))
    return spans


def _micro_pad_bounds(
    segments: list[Segment],
    i: int,
    j: int,
    total_ms: int,
    max_pad_ms: int = 80,
) -> tuple[int, int]:
    raw_start = segments[i].start_ms
    raw_end = segments[j].end_ms
    avail_before = raw_start if i == 0 else max(0, raw_start - segments[i - 1].end_ms)
    avail_after = (
        max(0, total_ms - raw_end)
        if j == len(segments) - 1
        else max(0, segments[j + 1].start_ms - raw_end)
    )
    pad_before = min(max_pad_ms, avail_before // 2)
    pad_after = min(max_pad_ms, avail_after // 2)
    return max(0, raw_start - pad_before), min(total_ms, raw_end + pad_after)


def _overlap_ratio(a: tuple[int, int], b: tuple[int, int]) -> float:
    inter = max(0, min(a[1], b[1]) - max(a[0], b[0]))
    if inter == 0:
        return 0.0
    shorter = max(1, min(a[1] - a[0], b[1] - b[0]))
    return inter / shorter


def _score_candidate(
    *,
    snr_db: float,
    is_clipped: bool,
    f0_hz: float | None,
    global_f0_hz: float | None,
    mean_conf: float,
    max_nsp: float,
    transcript: str,
    dur_sec: float,
    span_sps: float | None,
    global_sps: float | None,
) -> float:
    # 1. SNR & Cleanliness (30%) — hard -40 penalty if clipped
    snr_norm = max(0.0, min(1.0, (snr_db + 5.0) / 35.0))
    score_snr = 30.0 * snr_norm - (40.0 if is_clipped else 0.0)

    # 2. Pitch proximity to global narrator median F0 (20%)
    if f0_hz is not None and global_f0_hz is not None and global_f0_hz > 0:
        semitone_diff = abs(12.0 * math.log2(max(f0_hz, 1.0) / global_f0_hz))
        score_pitch = 20.0 * max(0.0, 1.0 - (semitone_diff / 8.0))
    else:
        score_pitch = 10.0

    # 3. ASR confidence (20%)
    conf_norm = max(0.0, min(1.0, (mean_conf + 1.2) / 1.2))
    nsp_penalty = min(0.5, max(0.0, max_nsp))
    score_asr = 20.0 * max(0.0, conf_norm - nsp_penalty)

    # 4. Lexical / phonetic diversity (15%)
    words = [w.lower() for w in _WORD_RE.findall(transcript)]
    unique_word_ratio = (len(set(words)) / len(words)) if words else 0.0
    unique_letters = len(set(ch.lower() for ch in transcript if ch.isalpha()))
    letter_norm = min(1.0, unique_letters / 20.0)
    score_div = 15.0 * (0.5 * unique_word_ratio + 0.5 * letter_norm)

    # 5. Ideal duration & pacing (15%)
    if 8.0 <= dur_sec <= 12.0:
        dur_norm = 1.0
    else:
        dist = min(abs(dur_sec - 8.0), abs(dur_sec - 12.0))
        dur_norm = max(0.0, 1.0 - dist / 6.0)
    if span_sps is not None and global_sps is not None and global_sps > 0:
        pace_diff = abs(span_sps - global_sps) / global_sps
        pace_norm = max(0.0, 1.0 - pace_diff)
    else:
        pace_norm = 0.7
    score_pace = 15.0 * (0.6 * dur_norm + 0.4 * pace_norm)

    total = score_snr + score_pitch + score_asr + score_div + score_pace
    return round(max(0.0, min(100.0, total)), 2)


def _export_candidate_wav(
    vocals_mono: np.ndarray,
    src_sr: int,
    start_ms: int,
    end_ms: int,
    out_path: Path,
    *,
    target_sr: int = 24000,
    target_peak_dbfs: float = -3.0,
) -> float:
    """Slice mono float64, apply 12 ms edge fades, peak-cap to target_peak_dbfs, write PCM16."""
    s_idx = max(0, min(vocals_mono.size, int(round((start_ms / 1000.0) * src_sr))))
    e_idx = max(s_idx + 1, min(vocals_mono.size, int(round((end_ms / 1000.0) * src_sr))))
    clip = np.asarray(vocals_mono[s_idx:e_idx], dtype=np.float64).copy()

    # Remove DC offset
    if clip.size:
        clip -= float(np.mean(clip))

    # 12 ms fade-in / fade-out
    fade_len = min(clip.size // 4, int(round(src_sr * 0.012)))
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, fade_len, dtype=np.float64)
        clip[:fade_len] *= ramp
        clip[-fade_len:] *= ramp[::-1]

    # Strict headroom normalization (never boost near-silence, never exceed target_peak_dbfs)
    peak = float(np.max(np.abs(clip))) if clip.size else 0.0
    if peak >= 1e-4:
        target_lin = 10.0 ** (target_peak_dbfs / 20.0)
        clip *= target_lin / peak

    if src_sr != target_sr:
        factor = gcd(src_sr, target_sr)
        clip = resample_poly(clip, target_sr // factor, src_sr // factor)

    # Guard against resampling overshoot above target_peak_dbfs
    rs_peak = float(np.max(np.abs(clip))) if clip.size else 0.0
    target_lin = 10.0 ** (target_peak_dbfs / 20.0)
    if rs_peak > target_lin and rs_peak > 0.0:
        clip *= target_lin / rs_peak
        rs_peak = target_lin

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    sf.write(str(tmp_path), np.clip(clip, -1.0, 1.0), target_sr, subtype="PCM_16", format="WAV")
    os.replace(tmp_path, out_path)

    if rs_peak <= 0.0:
        return -120.0
    return round(20.0 * math.log10(rs_peak), 2)


def run_ref_clip(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest:
    """Select, score, and export complete-sentence 24 kHz mono reference voice clip(s)."""
    t0 = time.perf_counter()
    if not manifest.artifacts.vocals_raw_wav:
        raise DubPipeError("Stage 4 requires manifest.artifacts.vocals_raw_wav from Stage 2.")
    if not manifest.segments:
        raise DubPipeError("Stage 4 requires transcribed segments from Stage 3.")

    vocals_wav = (job_dir / manifest.artifacts.vocals_raw_wav).resolve()
    if not vocals_wav.is_file():
        raise DubPipeError(f"Vocals WAV not found: '{vocals_wav}'")

    voc_data, sr = sf.read(str(vocals_wav), dtype="float32", always_2d=True)
    vocals_mono = voc_data.mean(axis=1)
    total_ms = int(round((vocals_mono.size / sr) * 1000))

    bgm_mono: np.ndarray | None = None
    if manifest.artifacts.bgm_sfx_wav:
        bgm_path = (job_dir / manifest.artifacts.bgm_sfx_wav).resolve()
        if bgm_path.is_file():
            bgm_data, bgm_sr = sf.read(str(bgm_path), dtype="float32", always_2d=True)
            if int(bgm_sr) == int(sr):
                bgm_mono = bgm_data.mean(axis=1)

    segs = manifest.segments
    seg_f0s = [s.prosody.f0_median_hz for s in segs if s.prosody and s.prosody.f0_median_hz]
    global_f0 = float(np.median(seg_f0s)) if seg_f0s else estimate_f0_median_hz(vocals_mono, sr)
    seg_sps = [
        s.prosody.syllables_per_sec for s in segs if s.prosody and s.prosody.syllables_per_sec
    ]
    global_sps = float(np.median(seg_sps)) if seg_sps else None

    min_ms = int(round(config.reference_clip.target_min_sec * 1000))
    max_ms = int(round(config.reference_clip.target_max_sec * 1000))
    require_complete = config.reference_clip.require_complete_sentences

    tier_used = "tier1_strict_complete_sentences"
    spans: list[tuple[int, int]] = []
    if require_complete:
        spans = _collect_tier_spans(segs, min_ms=min_ms, max_ms=max_ms, strict_sentences=True)
        if not spans:
            tier_used = "tier2_relaxed_duration_complete_sentences"
            spans = _collect_tier_spans(segs, min_ms=4000, max_ms=16000, strict_sentences=True)
    if not spans:
        tier_used = "tier3_pause_fallback"
        if require_complete:
            logger.warning(
                "Stage 4: No complete-sentence reference span found for job '%s'; "
                "falling back to pause-bounded spans.",
                manifest.job_id,
            )
        spans = _collect_tier_spans(segs, min_ms=min_ms, max_ms=max_ms, strict_sentences=False)
    if not spans:
        tier_used = "tier3_single_best_segment"
        spans = [(0, len(segs) - 1)]

    scored: list[dict[str, Any]] = []
    for i, j in spans:
        pad_s, pad_e = _micro_pad_bounds(segs, i, j, total_ms, max_pad_ms=80)
        s_idx = max(0, min(vocals_mono.size, int(round((pad_s / 1000.0) * sr))))
        e_idx = max(s_idx + 1, min(vocals_mono.size, int(round((pad_e / 1000.0) * sr))))
        v_slice = vocals_mono[s_idx:e_idx]
        b_slice = bgm_mono[s_idx:e_idx] if bgm_mono is not None else None

        snr_db, is_clipped = estimate_clip_snr_db(v_slice, b_slice, sr)
        f0_hz = estimate_f0_median_hz(v_slice, sr)
        transcript = " ".join(s.source_text.strip() for s in segs[i : j + 1]).strip()
        confs = [
            float(s.asr_confidence if s.asr_confidence is not None else (s.avg_logprob or 0.0))
            for s in segs[i : j + 1]
        ]
        mean_conf = sum(confs) / len(confs)
        max_nsp = max(float(s.no_speech_prob or 0.0) for s in segs[i : j + 1])
        sps_vals = [
            s.prosody.syllables_per_sec
            for s in segs[i : j + 1]
            if s.prosody and s.prosody.syllables_per_sec
        ]
        span_sps = (sum(sps_vals) / len(sps_vals)) if sps_vals else None
        dur_sec = (pad_e - pad_s) / 1000.0

        score = _score_candidate(
            snr_db=snr_db,
            is_clipped=is_clipped,
            f0_hz=f0_hz,
            global_f0_hz=global_f0,
            mean_conf=mean_conf,
            max_nsp=max_nsp,
            transcript=transcript,
            dur_sec=dur_sec,
            span_sps=span_sps,
            global_sps=global_sps,
        )
        scored.append(
            {
                "start_ms": pad_s,
                "end_ms": pad_e,
                "transcript": transcript,
                "score": score,
                "snr_db": snr_db,
                "f0_median_hz": f0_hz,
                "is_clipped": is_clipped,
                "asr_confidence": round(mean_conf, 4),
            }
        )

    scored.sort(key=lambda item: item["score"], reverse=True)

    # Non-redundant top-K with <= 70% overlap
    selected: list[dict[str, Any]] = []
    max_k = config.reference_clip.candidate_count
    for item in scored:
        if len(selected) >= max_k:
            break
        span_pair = (item["start_ms"], item["end_ms"])
        if any(_overlap_ratio(span_pair, (s["start_ms"], s["end_ms"])) > 0.70 for s in selected):
            continue
        selected.append(item)

    if not selected:
        selected = [scored[0]]

    cand_dir = job_dir / "work" / "ref_candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    candidates: list[VoiceRefCandidate] = []
    for idx, item in enumerate(selected, start=1):
        rel_path = f"work/ref_candidates/cand_{idx:02d}.wav"
        abs_path = job_dir / rel_path
        peak_dbfs = _export_candidate_wav(
            vocals_mono,
            sr,
            item["start_ms"],
            item["end_ms"],
            abs_path,
            target_sr=config.reference_clip.sample_rate,
            target_peak_dbfs=config.reference_clip.target_peak_dbfs,
        )
        candidates.append(
            VoiceRefCandidate(
                index=idx,
                start_ms=item["start_ms"],
                end_ms=item["end_ms"],
                duration_ms=item["end_ms"] - item["start_ms"],
                transcript=item["transcript"],
                score=item["score"],
                wav_path=rel_path,
                snr_db=item["snr_db"],
                f0_median_hz=item["f0_median_hz"],
                peak_dbfs=peak_dbfs,
                is_clipped=item["is_clipped"],
                asr_confidence=item["asr_confidence"],
            )
        )

    winner = candidates[0]
    voice_ref_abs = job_dir / "work" / "voice_ref.wav"
    shutil.copy2(job_dir / winner.wav_path, voice_ref_abs)

    manifest.voice_ref = VoiceRef(
        selected_path="work/voice_ref.wav",
        selected_transcript=winner.transcript,
        start_ms=winner.start_ms,
        end_ms=winner.end_ms,
        duration_ms=winner.duration_ms,
        sample_rate=config.reference_clip.sample_rate,
        peak_dbfs=winner.peak_dbfs,
        provider_voice_id=None,
        tier_used=tier_used,
        candidates=candidates,
    )
    manifest.telemetry["ref_clip"] = StageTelemetry(
        stage="ref_clip",
        worker_name="s4_ref_clip",
        venv="core",
        model_id=None,
        status="ok",
        device_used="cpu",
        fallback_used=tier_used.startswith("tier3"),
        fallback_reason=tier_used if tier_used.startswith("tier3") else None,
        elapsed_sec=round(time.perf_counter() - t0, 2),
    )
    return manifest
