"""b1_demux.py — Extract lossless 48 kHz stereo pcm_s24le WAV from test_reel.mp4."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    TEST_REEL_PATH,
    inspect_audio_file,
    track_stage,
)


def main() -> int:
    out_wav = OUTPUT_DIR / "source_audio.wav"
    out_json = TELEMETRY_DIR / "b1_demux.json"

    with track_stage(
        stage="b1_demux",
        venv="system",
        model_id="ffmpeg_demux",
        output_json=out_json,
        poll_gpu=False,
    ) as tel:
        if not TEST_REEL_PATH.is_file():
            tel.status = "blocked"
            tel.error_message = f"Missing input reel: {TEST_REEL_PATH}"
            return 2

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            tel.status = "error"
            tel.error_message = "ffmpeg not found on PATH. Install FFmpeg (e.g., winget install Gyan.FFmpeg)."
            return 1

        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(TEST_REEL_PATH),
            "-vn",
            "-acodec",
            "pcm_s24le",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(out_wav),
        ]
        subprocess.run(cmd, check=True)
        audio_info = inspect_audio_file(out_wav)
        audio_info["size_bytes"] = out_wav.stat().st_size
        tel.output_files = [audio_info]
        tel.device_used = "cpu"
        tel.status = "ok"
        print(f"Demuxed {out_wav} ({audio_info['duration_sec']}s, {audio_info['size_bytes']} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
