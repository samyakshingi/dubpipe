"""Global HiGHS LP non-overlapping timeline solver for Stage 7."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import linprog

from dubpipe.exceptions import TimelineOverflowError
from dubpipe.models.manifest import Segment


@dataclass(frozen=True)
class SegmentPlacement:
    segment_id: int
    solved_start_ms: int
    solved_dur_ms: int
    actual_ms: int
    stretch_ratio: float


@dataclass(frozen=True)
class TimelineSolution:
    feasible: bool
    placements: list[SegmentPlacement] = field(default_factory=list)
    pass_used: str = "strict_p1"
    min_gap_used_ms: int = 50
    max_stretch_used: float = 1.15
    relaxed_segment_ids: list[int] = field(default_factory=list)


def _solve_lp_once(
    segments: list[Segment],
    video_duration_ms: int,
    *,
    min_stretch: float,
    max_stretch: float,
    min_gap_ms: int,
    pass_name: str,
) -> TimelineSolution | None:
    """Solve joint non-overlapping (s_i, d_i) using HiGHS LP.

    Variables x = [s_0..s_{N-1}, d_0..d_{N-1}, u_0..u_{N-1}, v_0..v_{N-1}]
    where u_i >= |s_i - orig_start_i|, v_i >= |d_i - actual_i|.
    Objective: min sum(4.0 * u_i + 1.5 * v_i) to lock visual-cut timing tightly.
    """
    n = len(segments)
    if n == 0:
        return TimelineSolution(
            feasible=True,
            pass_used=pass_name,
            min_gap_used_ms=min_gap_ms,
            max_stretch_used=max_stretch,
        )

    actuals = [float(s.actual_ms or (s.end_ms - s.start_ms)) for s in segments]
    orig_starts = [float(s.start_ms) for s in segments]

    # Quick feasibility bound check
    min_total = sum(a / max_stretch for a in actuals) + max(0, n - 1) * min_gap_ms
    if min_total > float(video_duration_ms) + 1e-3:
        return None

    c = np.concatenate(
        [
            np.zeros(n, dtype=np.float64),
            np.zeros(n, dtype=np.float64),
            np.full(n, 4.0, dtype=np.float64),
            np.full(n, 1.5, dtype=np.float64),
        ]
    )

    rows: list[np.ndarray] = []
    rhs: list[float] = []

    def _row() -> np.ndarray:
        return np.zeros(4 * n, dtype=np.float64)

    # 1. Last segment fits inside video_duration_ms: s_{N-1} + d_{N-1} <= video_duration_ms
    r_end = _row()
    r_end[n - 1] = 1.0
    r_end[2 * n - 1] = 1.0
    rows.append(r_end)
    rhs.append(float(video_duration_ms))

    # 2. Pairwise non-overlap: s_i + d_i - s_{i+1} <= -min_gap_ms
    for i in range(n - 1):
        r = _row()
        r[i] = 1.0
        r[n + i] = 1.0
        r[i + 1] = -1.0
        rows.append(r)
        rhs.append(-float(min_gap_ms))

    # 3. Absolute-value linearization for u_i and v_i
    for i in range(n):
        ru1 = _row()
        ru1[i] = 1.0
        ru1[2 * n + i] = -1.0
        rows.append(ru1)
        rhs.append(orig_starts[i])

        ru2 = _row()
        ru2[i] = -1.0
        ru2[2 * n + i] = -1.0
        rows.append(ru2)
        rhs.append(-orig_starts[i])

        rv1 = _row()
        rv1[n + i] = 1.0
        rv1[3 * n + i] = -1.0
        rows.append(rv1)
        rhs.append(actuals[i])

        rv2 = _row()
        rv2[n + i] = -1.0
        rv2[3 * n + i] = -1.0
        rows.append(rv2)
        rhs.append(-actuals[i])

    bounds: list[tuple[float, float | None]] = []
    # s_i >= 0
    for _ in range(n):
        bounds.append((0.0, float(video_duration_ms)))
    # actual_i / max_stretch <= d_i <= actual_i / min_stretch
    for a in actuals:
        lo = max(1.0, a / max_stretch)
        hi = max(lo, a / min_stretch)
        bounds.append((lo, hi))
    # u_i >= 0, v_i >= 0
    for _ in range(2 * n):
        bounds.append((0.0, None))

    res = linprog(
        c,
        A_ub=np.vstack(rows),
        b_ub=np.array(rhs, dtype=np.float64),
        bounds=bounds,
        method="highs",
    )
    if not res.success or res.x is None:
        return None

    x = res.x
    solved_starts = [max(0, int(round(x[i]))) for i in range(n)]
    # Enforce integer floor of actual_i / max_stretch so rounding never yields 1.1501x
    solved_durs = [
        max(
            int(math.ceil(actuals[i] / max_stretch)),
            int(round(x[n + i])),
        )
        for i in range(n)
    ]

    # Fix any 1 ms integer rounding collisions deterministically (right-to-left clamp at end)
    if solved_starts[-1] + solved_durs[-1] > video_duration_ms:
        overflow = (solved_starts[-1] + solved_durs[-1]) - video_duration_ms
        if solved_starts[-1] >= overflow:
            solved_starts[-1] -= overflow
        else:
            solved_starts[-1] = 0
            solved_durs[-1] = max(1, video_duration_ms)

    for i in range(n - 2, -1, -1):
        max_end = solved_starts[i + 1]
        if solved_starts[i] + solved_durs[i] > max_end:
            shift = (solved_starts[i] + solved_durs[i]) - max_end
            if solved_starts[i] >= shift:
                solved_starts[i] -= shift
            else:
                solved_starts[i] = 0
                solved_durs[i] = max(1, max_end)

    placements: list[SegmentPlacement] = []
    for i, seg in enumerate(segments):
        actual_i = int(round(actuals[i]))
        d_i = max(1, solved_durs[i])
        ratio = round(actual_i / d_i, 4)
        # Snap near-unity ratios cleanly to 1.00
        if abs(ratio - 1.0) < 0.005:
            ratio = 1.0
        placements.append(
            SegmentPlacement(
                segment_id=seg.id,
                solved_start_ms=solved_starts[i],
                solved_dur_ms=d_i,
                actual_ms=actual_i,
                stretch_ratio=ratio,
            )
        )

    return TimelineSolution(
        feasible=True,
        placements=placements,
        pass_used=pass_name,
        min_gap_used_ms=min_gap_ms,
        max_stretch_used=max_stretch,
    )


def solve_strict_timeline(
    segments: list[Segment],
    video_duration_ms: int,
    *,
    min_stretch: float = 0.90,
    max_stretch: float = 1.15,
    min_gap_ms: int = 50,
) -> TimelineSolution:
    """Run Passes 1 and 2 (strict max_stretch); return feasible=False if neither fits."""
    sol = _solve_lp_once(
        segments,
        video_duration_ms,
        min_stretch=min_stretch,
        max_stretch=max_stretch,
        min_gap_ms=min_gap_ms,
        pass_name="strict_p1",
    )
    if sol is not None:
        return sol

    tight_gap = min(20, min_gap_ms)
    sol2 = _solve_lp_once(
        segments,
        video_duration_ms,
        min_stretch=min_stretch,
        max_stretch=max_stretch,
        min_gap_ms=tight_gap,
        pass_name="strict_p2_tight_gap",
    )
    if sol2 is not None:
        return sol2

    return TimelineSolution(feasible=False, pass_used="infeasible_strict")


def solve_with_overflow_policy(
    segments: list[Segment],
    video_duration_ms: int,
    *,
    min_stretch: float = 0.90,
    max_stretch: float = 1.15,
    min_gap_ms: int = 50,
    overflow_policy: str = "warn_and_relax",
    emergency_max_stretch: float = 1.25,
) -> TimelineSolution:
    """Run Passes 1-2, then apply Pass 3 overflow policy (strict or warn_and_relax)."""
    strict_sol = solve_strict_timeline(
        segments,
        video_duration_ms,
        min_stretch=min_stretch,
        max_stretch=max_stretch,
        min_gap_ms=min_gap_ms,
    )
    if strict_sol.feasible:
        return strict_sol

    candidates = identify_overflow_candidates(segments, video_duration_ms, max_stretch)
    overflow_ids = [sid for sid, _ in candidates]
    excess_by_seg = {
        s.id: max(0, int(round((s.actual_ms or 0) / max_stretch)) - (s.end_ms - s.start_ms))
        for s in segments
        if s.id in overflow_ids
    }
    total_min = (
        sum((s.actual_ms or 0) / max_stretch for s in segments) + max(0, len(segments) - 1) * 20
    )
    total_excess = max(0, int(round(total_min - video_duration_ms)))

    if overflow_policy == "strict":
        raise TimelineOverflowError(
            f"Strict timeline infeasible at max_stretch={max_stretch:.2f} "
            f"(excess={total_excess} ms, segments={overflow_ids}).",
            overflow_segment_ids=overflow_ids,
            excess_ms=total_excess,
            excess_by_segment=excess_by_seg,
        )

    relaxed_sol = _solve_lp_once(
        segments,
        video_duration_ms,
        min_stretch=min_stretch,
        max_stretch=emergency_max_stretch,
        min_gap_ms=min(20, min_gap_ms),
        pass_name="relaxed_p3",
    )
    if relaxed_sol is None:
        raise TimelineOverflowError(
            f"Even relaxed timeline infeasible at emergency_max_stretch="
            f"{emergency_max_stretch:.2f} (segments={overflow_ids}).",
            overflow_segment_ids=overflow_ids,
            excess_ms=total_excess,
            excess_by_segment=excess_by_seg,
        )

    relaxed_ids = [p.segment_id for p in relaxed_sol.placements if p.stretch_ratio > max_stretch]
    return TimelineSolution(
        feasible=True,
        placements=relaxed_sol.placements,
        pass_used=relaxed_sol.pass_used,
        min_gap_used_ms=relaxed_sol.min_gap_used_ms,
        max_stretch_used=relaxed_sol.max_stretch_used,
        relaxed_segment_ids=relaxed_ids,
    )


def identify_overflow_candidates(
    segments: list[Segment],
    video_duration_ms: int,
    max_stretch: float = 1.15,
) -> list[tuple[int, int]]:
    """Return (segment_id, target_max_ms) for segments exceeding local slot or global budget."""
    n = len(segments)
    if n == 0:
        return []

    global_min_total = (
        sum((s.actual_ms or (s.end_ms - s.start_ms)) / max_stretch for s in segments)
        + max(0, n - 1) * 20
    )
    scale_factor = (
        min(
            1.0,
            (video_duration_ms - max(0, n - 1) * 20)
            / max(
                1.0, sum((s.actual_ms or (s.end_ms - s.start_ms)) / max_stretch for s in segments)
            ),
        )
        if global_min_total > video_duration_ms
        else 1.0
    )

    candidates: list[tuple[int, int]] = []
    for i, seg in enumerate(segments):
        actual_ms = seg.actual_ms or (seg.end_ms - seg.start_ms)
        min_dur_ms = actual_ms / max_stretch
        slot_ms = max(1, seg.end_ms - seg.start_ms)
        left_bound = 0 if i == 0 else segments[i - 1].end_ms
        right_bound = video_duration_ms if i == n - 1 else segments[i + 1].start_ms
        avail_with_slack = max(1, right_bound - left_bound - 20)

        if min_dur_ms > avail_with_slack or (
            global_min_total > video_duration_ms and min_dur_ms > slot_ms
        ):
            target_ms = max(350, int(round(slot_ms * max_stretch * scale_factor)))
            candidates.append((seg.id, target_ms))

    # If globally infeasible yet no single segment tripped slot_ms, target the longest ratios
    if not candidates and global_min_total > video_duration_ms:
        ranked = sorted(
            segments,
            key=lambda s: (s.actual_ms or 0) / max(1, s.end_ms - s.start_ms),
            reverse=True,
        )
        for seg in ranked[: max(1, min(5, len(ranked)))]:
            slot_ms = max(1, seg.end_ms - seg.start_ms)
            candidates.append((seg.id, max(350, int(round(slot_ms * max_stretch * scale_factor)))))

    return candidates
