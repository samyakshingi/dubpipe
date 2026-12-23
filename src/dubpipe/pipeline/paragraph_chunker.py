"""Scene-grouped paragraph chunker and akshara-guided RMS valley slicer for Stage 6."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.models.manifest import ActingDirection, Segment
from dubpipe.providers.base import TTSSegmentRequest
from dubpipe.quality.syllable_estimator import estimate_aksharas

_HUSHED_TERMS = ("whisper", "hushed", "quiet", "breathless", "creep", "murmur", "soft")
_LOUD_TERMS = ("shout", "excited", "scream", "angry", "frantic", "yell", "burst", "shock")
_SILENCE_FLOOR_DBFS = -120.0


@dataclass(frozen=True)
class ParagraphChunk:
    """A contiguous group of segments synthesized together for prosodic continuity."""

    chunk_id: int
    requests: list[TTSSegmentRequest]
    segments: list[Segment]
    combined_text: str
    dominant_acting: ActingDirection
    estimated_slot_ms: int


def _acting_energy_bucket(acting: ActingDirection) -> str:
    blob = " ".join(
        [
            acting.emotion or "",
            acting.delivery_notes or "",
            acting.tts_direction or "",
        ]
    ).lower()
    if any(term in blob for term in _HUSHED_TERMS):
        return "hushed"
    if any(term in blob for term in _LOUD_TERMS):
        return "loud"
    return "neutral"


def _is_major_emotion_shift(prev: ActingDirection, cur: ActingDirection) -> bool:
    pb = _acting_energy_bucket(prev)
    cb = _acting_energy_bucket(cur)
    return {pb, cb} == {"hushed", "loud"}


def _build_dominant_acting(reqs: list[TTSSegmentRequest]) -> ActingDirection:
    """Pick the most expressive acting metadata across a scene chunk."""
    best = max(
        reqs,
        key=lambda r: (
            r.acting.exaggeration if r.acting.exaggeration is not None else 0.7,
            1 if (r.acting.tts_direction or "").strip() else 0,
        ),
    ).acting
    line_directions = [
        f"Line {i + 1}: {(r.acting.tts_direction or r.acting.delivery_notes or r.acting.emotion)}"
        for i, r in enumerate(reqs)
    ]
    return ActingDirection(
        emotion=best.emotion,
        delivery_notes=best.delivery_notes,
        parler_caption=best.parler_caption,
        tts_direction=" | ".join(line_directions),
        exaggeration=best.exaggeration,
        cfg_weight=best.cfg_weight,
        speaking_pace=best.speaking_pace,
    )


def build_paragraph_chunks(
    pending_requests: list[TTSSegmentRequest],
    segments_by_id: dict[int, Segment],
    *,
    ordered_segment_ids: list[int] | None = None,
    max_segments: int = 4,
    max_gap_ms: int = 500,
    max_slot_sec: float = 16.0,
) -> list[ParagraphChunk]:
    """Group contiguous pending requests into prosodically coherent scene chunks."""
    if not pending_requests:
        return []

    order_index = (
        {sid: idx for idx, sid in enumerate(ordered_segment_ids)}
        if ordered_segment_ids is not None
        else {sid: idx for idx, sid in enumerate(sorted(segments_by_id))}
    )
    max_slot_ms = int(round(max_slot_sec * 1000.0))

    sorted_reqs = sorted(
        pending_requests,
        key=lambda r: segments_by_id[r.segment_id].start_ms,
    )

    groups: list[list[TTSSegmentRequest]] = []
    current: list[TTSSegmentRequest] = []

    for req in sorted_reqs:
        seg = segments_by_id[req.segment_id]
        if not current:
            current.append(req)
            continue

        prev_req = current[-1]
        prev_seg = segments_by_id[prev_req.segment_id]
        first_seg = segments_by_id[current[0].segment_id]

        is_contiguous = order_index.get(seg.id, -999) == order_index.get(prev_seg.id, -1) + 1
        gap_ms = seg.start_ms - prev_seg.end_ms
        projected_span_ms = seg.end_ms - first_seg.start_ms
        emotion_break = gap_ms > 200 and _is_major_emotion_shift(prev_req.acting, req.acting)

        should_split = (
            (not is_contiguous)
            or (len(current) >= max_segments)
            or (gap_ms > max_gap_ms)
            or (gap_ms < -50)
            or (projected_span_ms > max_slot_ms)
            or emotion_break
        )
        if should_split:
            groups.append(current)
            current = [req]
        else:
            current.append(req)

    if current:
        groups.append(current)

    chunks: list[ParagraphChunk] = []
    for cid, grp in enumerate(groups, start=1):
        segs = [segments_by_id[r.segment_id] for r in grp]
        combined = " ".join(r.text.strip() for r in grp if r.text.strip())
        slot_ms = max(1, segs[-1].end_ms - segs[0].start_ms)
        chunks.append(
            ParagraphChunk(
                chunk_id=cid,
                requests=grp,
                segments=segs,
                combined_text=combined,
                dominant_acting=_build_dominant_acting(grp),
                estimated_slot_ms=slot_ms,
            )
        )
    return chunks


def _rms_envelope_db(mono: np.ndarray, sr: int, window_ms: int = 40, hop_ms: int = 5) -> np.ndarray:
    """Compute smoothed sliding-window RMS envelope in dBFS aligned on hop_ms centers."""
    win = max(1, int(round(sr * (window_ms / 1000.0))))
    hop = max(1, int(round(sr * (hop_ms / 1000.0))))
    if mono.size <= win:
        rms = float(np.sqrt(np.mean(np.square(mono)))) if mono.size else 0.0
        val = _SILENCE_FLOOR_DBFS if rms <= 1e-12 else 20.0 * math.log10(rms)
        return np.array([val], dtype=np.float64)

    sq = np.square(mono)
    csum = np.concatenate(([0.0], np.cumsum(sq, dtype=np.float64)))
    starts = np.arange(0, mono.size - win + 1, hop)
    means = np.maximum(0.0, (csum[starts + win] - csum[starts]) / float(win))
    rms = np.sqrt(means)
    out = np.full(rms.shape, _SILENCE_FLOOR_DBFS, dtype=np.float64)
    nz = rms > 1e-12
    out[nz] = 20.0 * np.log10(rms[nz])
    return out


def _extract_candidate_valleys(
    env_db: np.ndarray,
    *,
    active_median_db: float,
    trim_silence_db: float,
    min_valley_depth_db: float,
    hop_ms: int,
    win_samples: int,
    hop_samples: int,
    min_pause_ms: int = 100,
) -> list[tuple[int, float, float]]:
    """Find internal pause valleys: (cut_sample, pause_duration_sec, depth_db)."""
    quiet_thresh = max(trim_silence_db, active_median_db - min_valley_depth_db)
    is_quiet = env_db <= quiet_thresh
    n_frames = is_quiet.size
    min_frames = max(1, int(round(min_pause_ms / hop_ms)))
    half_win = win_samples // 2

    valleys: list[tuple[int, float, float]] = []
    fi = 0
    while fi < n_frames:
        if not bool(is_quiet[fi]):
            fi += 1
            continue
        fj = fi
        while fj < n_frames and bool(is_quiet[fj]):
            fj += 1
        # Ignore leading and trailing edge silence outside active speech
        if fi > 0 and fj < n_frames and (fj - fi) >= min_frames:
            region = env_db[fi:fj]
            min_db = float(np.min(region))
            depth_db = active_median_db - min_db
            if depth_db >= min_valley_depth_db:
                mid_frame = (fi + fj) // 2
                cut_sample = mid_frame * hop_samples + half_win
                pause_sec = ((fj - fi) * hop_ms) / 1000.0
                valleys.append((cut_sample, pause_sec, depth_db))
        fi = fj
    return valleys


def split_paragraph_wav(
    paragraph_wav: Path,
    segments: list[Segment],
    target_lang: str,
    *,
    min_valley_depth_db: float = 12.0,
    window_ms: int = 30,
    hop_ms: int = 10,
    trim_silence_db: float = -42.0,
    min_segment_ms: int = 150,
    min_speech_ms: int = 120,
    min_slice_peak_dbfs: float = -38.0,
    min_ak_per_sec: float = 1.5,
    max_ak_per_sec: float = 13.0,
    fade_ms: int = 5,
) -> tuple[list[np.ndarray], int] | None:
    """Slice a paragraph WAV using speech-only akshara proportions and DP valley selection.

    Returns (list_of_mono_float64_arrays, sample_rate), or None if no valid sequence of
    pause valleys produces non-silent speech slices for every segment.
    """
    raw, sr = sf.read(str(paragraph_wav), dtype="float64", always_2d=True)
    mono = raw.mean(axis=1)
    sr_i = int(sr)
    if mono.size == 0 or not np.all(np.isfinite(mono)):
        return None

    mono = mono - float(np.mean(mono))
    n_segs = len(segments)
    if n_segs <= 1:
        return [mono], sr_i

    env_db = _rms_envelope_db(mono, sr_i, window_ms=window_ms, hop_ms=hop_ms)
    if env_db.size < 3:
        return None

    win = max(1, int(round(sr_i * (window_ms / 1000.0))))
    hop = max(1, int(round(sr_i * (hop_ms / 1000.0))))

    active_frames = np.where(env_db > trim_silence_db)[0]
    if active_frames.size == 0:
        return None

    active_median_db = float(np.median(env_db[active_frames]))
    active_start = max(0, int(active_frames[0]) * hop)
    active_end = min(mono.size, int(active_frames[-1]) * hop + win)
    active_mono = mono[active_start:active_end]
    active_len = active_mono.size

    min_seg_samples = max(1, int(round(sr_i * (min_segment_ms / 1000.0))))
    min_speech_sec = min_speech_ms / 1000.0
    if active_len < min_seg_samples * n_segs:
        return None

    active_env_db = _rms_envelope_db(active_mono, sr_i, window_ms=window_ms, hop_ms=hop_ms)
    active_mask = (active_env_db > trim_silence_db).astype(np.float64)
    # Cumulative active speech time (seconds) indexed by frame boundary [0..len(active_env_db)]
    cum_speech_sec = np.concatenate(([0.0], np.cumsum(active_mask) * (hop_ms / 1000.0)))
    total_speech_sec = float(cum_speech_sec[-1])
    if total_speech_sec < min_speech_sec * n_segs:
        return None

    valleys = _extract_candidate_valleys(
        active_env_db,
        active_median_db=active_median_db,
        trim_silence_db=trim_silence_db,
        min_valley_depth_db=min_valley_depth_db,
        hop_ms=hop_ms,
        win_samples=win,
        hop_samples=hop,
        min_pause_ms=100,
    )
    n_cuts_needed = n_segs - 1
    if len(valleys) < n_cuts_needed:
        return None

    weights = [max(1, estimate_aksharas(seg.target_text or "", target_lang)) for seg in segments]
    total_weight = float(sum(weights))
    target_shares = [w / total_weight for w in weights]

    def _speech_at(sample_idx: int) -> float:
        frame_idx = max(0, min(active_env_db.size, int(round(sample_idx / hop))))
        return float(cum_speech_sec[frame_idx])

    def _seg_cost(seg_idx: int, s_sample: int, e_sample: int) -> float | None:
        if e_sample - s_sample < min_seg_samples:
            return None
        spk_sec = _speech_at(e_sample) - _speech_at(s_sample)
        if spk_sec < min_speech_sec:
            return None
        actual_share = spk_sec / total_speech_sec
        tgt = target_shares[seg_idx]
        rel_err = (actual_share - tgt) / max(0.08, tgt)
        return rel_err * rel_err

    # DP over valley endpoints: nodes = [start(0), v_0..v_{M-1}, end(active_len)]
    # dp[k][j] = min cost choosing k cuts (defining k segments) where the k-th cut is valley j.
    m = len(valleys)
    inf = float("inf")
    dp = [[inf] * m for _ in range(n_cuts_needed)]
    parent = [[-1] * m for _ in range(n_cuts_needed)]

    for j in range(m):
        cut_s, pause_sec, _ = valleys[j]
        cost0 = _seg_cost(0, 0, cut_s)
        if cost0 is not None:
            pause_bonus = 0.25 * min(1.5, pause_sec)
            dp[0][j] = cost0 - pause_bonus

    for k in range(1, n_cuts_needed):
        for j in range(k, m):
            cut_j, pause_sec, _ = valleys[j]
            pause_bonus = 0.25 * min(1.5, pause_sec)
            best_val = inf
            best_prev = -1
            for prev in range(k - 1, j):
                if dp[k - 1][prev] >= inf:
                    continue
                seg_c = _seg_cost(k, valleys[prev][0], cut_j)
                if seg_c is None:
                    continue
                cand = dp[k - 1][prev] + seg_c - pause_bonus
                if cand < best_val:
                    best_val = cand
                    best_prev = prev
            dp[k][j] = best_val
            parent[k][j] = best_prev

    best_total = inf
    best_last = -1
    for j in range(n_cuts_needed - 1, m):
        if dp[n_cuts_needed - 1][j] >= inf:
            continue
        last_c = _seg_cost(n_segs - 1, valleys[j][0], active_len)
        if last_c is None:
            continue
        cand = dp[n_cuts_needed - 1][j] + last_c
        if cand < best_total:
            best_total = cand
            best_last = j

    if best_last < 0:
        return None

    chosen_valley_idxs = [0] * n_cuts_needed
    cur = best_last
    for k in range(n_cuts_needed - 1, -1, -1):
        chosen_valley_idxs[k] = cur
        cur = parent[k][cur]

    cut_samples = [0, *[valleys[idx][0] for idx in chosen_valley_idxs], active_len]
    peak_floor_lin = 10.0 ** (min_slice_peak_dbfs / 20.0)
    slices: list[np.ndarray] = []
    fade_len = max(0, int(round(sr_i * (fade_ms / 1000.0))))
    for idx in range(n_segs):
        s = cut_samples[idx]
        e = cut_samples[idx + 1]
        if e - s < min_seg_samples:
            return None
        slc = active_mono[s:e].copy()
        if float(np.max(np.abs(slc))) <= peak_floor_lin:
            return None
        spk_sec = _speech_at(e) - _speech_at(s)
        if spk_sec > 0.0 and weights[idx] >= 6:
            ak_rate = weights[idx] / spk_sec
            if ak_rate < min_ak_per_sec or ak_rate > max_ak_per_sec:
                return None
        if fade_len > 1 and slc.size > fade_len * 4:
            ramp = np.linspace(0.0, 1.0, fade_len, dtype=np.float64)
            slc[:fade_len] *= ramp
            slc[-fade_len:] *= ramp[::-1]
        slices.append(slc)

    return slices, sr_i
