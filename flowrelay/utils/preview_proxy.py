"""Telegram Bot API 50 MB upload guard: passthrough master <=48 MB or 720p review proxy."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("PreviewProxy")


async def prepare_telegram_preview(
    master_mp4: Path,
    job_id: int,
    previews_dir: Path,
    max_mb: int = 48,
) -> tuple[Path, bool]:
    """Return `(master_mp4, False)` if <= `max_mb`, else transcode a 720p Telegram review proxy.

    The proxy is strictly for Telegram DM review; Instagram publishing always uses the
    untouched lossless `-c:v copy` master MP4.
    """
    src = Path(master_mp4).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Master MP4 not found for preview: {src}")

    limit_bytes = max(0, int(max_mb)) * 1024 * 1024
    if src.stat().st_size <= limit_bytes:
        return src, False

    out_dir = Path(previews_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_proxy = out_dir / f"prev_{int(job_id)}.mp4"
    tmp_proxy = out_dir / f"prev_{int(job_id)}.tmp.mp4"

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src),
        "-vf",
        "scale=-2:720",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(tmp_proxy),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_b = await proc.communicate()
    if proc.returncode != 0 or not tmp_proxy.is_file():
        if tmp_proxy.exists():
            tmp_proxy.unlink(missing_ok=True)
        err_tail = stderr_b.decode("utf-8", errors="replace")[-600:]
        raise RuntimeError(
            f"FFmpeg 720p preview proxy failed for Job #{job_id} (exit {proc.returncode}): {err_tail}"
        )

    tmp_proxy.replace(out_proxy)
    logger.info(
        "Generated 720p review proxy for Job #%d (%d bytes -> %d bytes).",
        job_id,
        src.stat().st_size,
        out_proxy.stat().st_size,
    )
    return out_proxy, True
