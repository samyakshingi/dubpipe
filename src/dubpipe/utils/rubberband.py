"""Formant-preserving time-stretching via rubberband CLI or FFmpeg librubberband fallback."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.utils.ffmpeg import run_ffmpeg

logger = logging.getLogger(__name__)


def resolve_rubberband_backend(config: AppConfig) -> tuple[str, Path | None]:
    """Return ('rubberband_cli', exe) if available, else ('ffmpeg_librubberband', None)."""
    for candidate in (config.binaries.rubberband, "rubberband-r3"):
        found = shutil.which(candidate)
        if found:
            return "rubberband_cli", Path(found)
    return "ffmpeg_librubberband", None


def time_stretch_wav(
    in_wav: Path,
    out_wav: Path,
    stretch_ratio: float,
    config: AppConfig,
) -> Path:
    """Time-stretch audio with formant preservation where stretch_ratio = actual_ms / solved_dur_ms.

    Values > 1.0 speed up (shorten) the clip; values < 1.0 slow down (lengthen) the clip.
    """
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if abs(stretch_ratio - 1.0) < 0.005:
        if in_wav.resolve() != out_wav.resolve():
            shutil.copy2(in_wav, out_wav)
        return out_wav

    if stretch_ratio <= 0:
        raise ValueError(f"stretch_ratio must be positive, got {stretch_ratio}")

    backend, exe = resolve_rubberband_backend(config)
    tmp_wav = out_wav.with_suffix(out_wav.suffix + ".tmp")

    if backend == "rubberband_cli" and exe is not None:
        cmd = [
            str(exe),
            "--formant",
            "--tempo",
            f"{stretch_ratio:.5f}",
            str(in_wav),
            str(tmp_wav),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    else:
        logger.warning(
            "Standalone rubberband CLI not on PATH; using FFmpeg librubberband filter "
            "(tempo=%.5f, formant=preserved).",
            stretch_ratio,
        )
        run_ffmpeg(
            [
                "-i",
                in_wav,
                "-af",
                f"rubberband=tempo={stretch_ratio:.5f}:formant=preserved:pitchq=quality",
                "-acodec",
                "pcm_s24le",
                "-f",
                "wav",
                tmp_wav,
            ],
            binary=config.binaries.ffmpeg,
            overwrite=True,
            timeout_sec=config.execution.worker_timeout_sec,
        )

    os.replace(tmp_wav, out_wav)
    return out_wav
