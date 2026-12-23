"""Unit tests for the global HiGHS LP timeline solver."""

from __future__ import annotations

import pytest

from dubpipe.exceptions import TimelineOverflowError
from dubpipe.models.manifest import Segment
from dubpipe.pipeline.timeline_solver import (
    identify_overflow_candidates,
    solve_with_overflow_policy,
)


def test_overflow_cascade_borrows_silence_cleanly() -> None:
    # Seg 1 slightly overflows 3000 ms, seg 2 fits, trailing silence exists after seg 3
    segs = [
        Segment(id=1, start_ms=0, end_ms=2800, source_text="a", actual_ms=3300),
        Segment(id=2, start_ms=3000, end_ms=5500, source_text="b", actual_ms=2500),
        Segment(id=3, start_ms=5800, end_ms=8000, source_text="c", actual_ms=2100),
    ]
    sol = solve_with_overflow_policy(
        segs, video_duration_ms=9000, min_stretch=0.90, max_stretch=1.15
    )
    assert sol.feasible is True
    assert not sol.relaxed_segment_ids
    for a, b in zip(sol.placements, sol.placements[1:], strict=False):
        assert a.solved_start_ms + a.solved_dur_ms <= b.solved_start_ms
    assert sol.placements[-1].solved_start_ms + sol.placements[-1].solved_dur_ms <= 9000
    assert all(0.90 <= p.stretch_ratio <= 1.15 for p in sol.placements)


def test_underflow_keeps_stretch_near_unity() -> None:
    segs = [
        Segment(id=1, start_ms=500, end_ms=4000, source_text="short", actual_ms=1800),
        Segment(id=2, start_ms=5000, end_ms=8000, source_text="also short", actual_ms=1500),
    ]
    sol = solve_with_overflow_policy(segs, video_duration_ms=10000)
    assert sol.feasible is True
    assert all(abs(p.stretch_ratio - 1.0) <= 0.01 for p in sol.placements)


def test_packed_reel_strict_raises_and_warn_and_relax_succeeds() -> None:
    # 6000 ms video, two 3500 ms clips -> 7000 ms total (~1.17x; >1.15x strict, <=1.25x relax)
    segs = [
        Segment(id=1, start_ms=0, end_ms=3000, source_text="one", actual_ms=3500),
        Segment(id=2, start_ms=3000, end_ms=6000, source_text="two", actual_ms=3500),
    ]
    cands = identify_overflow_candidates(segs, video_duration_ms=6000, max_stretch=1.15)
    assert len(cands) >= 1

    with pytest.raises(TimelineOverflowError) as exc_info:
        solve_with_overflow_policy(
            segs,
            video_duration_ms=6000,
            max_stretch=1.15,
            overflow_policy="strict",
        )
    assert exc_info.value.excess_ms > 0
    assert len(exc_info.value.overflow_segment_ids) >= 1

    relaxed = solve_with_overflow_policy(
        segs,
        video_duration_ms=6000,
        max_stretch=1.15,
        overflow_policy="warn_and_relax",
        emergency_max_stretch=1.25,
    )
    assert relaxed.feasible is True
    assert relaxed.pass_used == "relaxed_p3"
    assert len(relaxed.relaxed_segment_ids) >= 1
    assert all(p.stretch_ratio <= 1.25 for p in relaxed.placements)
