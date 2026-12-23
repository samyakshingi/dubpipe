"""Offline tests for Telegram 48 MB preview proxy helper."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from flowrelay.utils.preview_proxy import prepare_telegram_preview


def _make_sample_mp4(out_mp4: Path) -> None:
    cmd = [
        shutil.which("ffmpeg") or "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=320x240:d=2.0:r=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2.0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg CLI required")
async def test_preview_proxy_passthrough_and_real_transcode(tmp_path: Path) -> None:
    master = tmp_path / "master.mp4"
    previews_dir = tmp_path / "previews"
    _make_sample_mp4(master)
    orig_bytes = master.read_bytes()

    # Under 48 MB -> untouched passthrough
    chosen, is_proxy = await prepare_telegram_preview(master, 7, previews_dir, max_mb=48)
    assert chosen == master.resolve()
    assert is_proxy is False
    assert not (previews_dir / "prev_7.mp4").exists()

    # Tiny limit (0 MB) -> real FFmpeg 720p proxy, master byte-for-byte untouched
    proxy, is_proxy2 = await prepare_telegram_preview(master, 7, previews_dir, max_mb=0)
    assert is_proxy2 is True
    assert proxy == (previews_dir / "prev_7.mp4").resolve()
    assert proxy.is_file() and proxy.stat().st_size > 0
    assert master.read_bytes() == orig_bytes
