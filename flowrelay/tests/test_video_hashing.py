"""Offline tests for 3-frame perceptual video hashing avoiding black-intro collisions."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from flowrelay.utils.hashing import (
    are_video_hashes_duplicate,
    compute_media_hashes,
    get_ffmpeg_binary,
)


def _make_black_intro_reel(out_mp4: Path, *, middle_filter: str, tail_color: str) -> None:
    ffmpeg_bin = get_ffmpeg_binary()
    filter_complex = (
        f"[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]"
    )
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x160:d=1.2:r=10",
        "-f",
        "lavfi",
        "-i",
        f"{middle_filter}=s=160x160:d=1.0:r=10",
        "-f",
        "lavfi",
        "-i",
        f"color=c={tail_color}:s=160x160:d=1.0:r=10",
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _make_short_clip(out_mp4: Path) -> None:
    ffmpeg_bin = get_ffmpeg_binary()
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=s=160x160:d=0.8:r=10",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg CLI required")
def test_multiframe_hashing_distinguishes_shared_black_intros(tmp_path: Path) -> None:
    vid_a = tmp_path / "reel_a.mp4"
    vid_b = tmp_path / "reel_b.mp4"
    vid_a_copy = tmp_path / "reel_a_copy.mp4"
    short_vid = tmp_path / "short.mp4"

    _make_black_intro_reel(vid_a, middle_filter="testsrc2", tail_color="blue")
    _make_black_intro_reel(vid_b, middle_filter="smptebars", tail_color="red")
    shutil.copy2(vid_a, vid_a_copy)
    _make_short_clip(short_vid)

    ha = compute_media_hashes(vid_a)
    hb = compute_media_hashes(vid_b)
    ha_copy = compute_media_hashes(vid_a_copy)
    hs = compute_media_hashes(short_vid)

    assert len(ha.frame_phashes) == 3
    assert len(hb.frame_phashes) == 3
    assert len(hs.frame_phashes) == 1
    assert ha.sha256_hash == ha_copy.sha256_hash
    assert are_video_hashes_duplicate(ha, ha_copy) is True
    assert are_video_hashes_duplicate(ha, hb) is False
    assert are_video_hashes_duplicate(ha.composite_phash, hb.composite_phash) is False
