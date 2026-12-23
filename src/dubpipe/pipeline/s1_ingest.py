"""Stage 1 handler: probe input reel, validate non-silent audio, demux to 48 kHz PCM24."""

from __future__ import annotations

import time
from fractions import Fraction
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest, StageTelemetry, VideoMeta
from dubpipe.utils.audio import assert_non_silent_audio, measure_wav_stats
from dubpipe.utils.ffmpeg import run_ffmpeg, run_ffprobe_json


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    try:
        frac = Fraction(rate_str)
        if frac.denominator == 0 or frac <= 0:
            return None
        return round(float(frac), 3)
    except (ValueError, ZeroDivisionError):
        return None


def _parse_duration_ms(raw_duration: str | float | int | None) -> int | None:
    if raw_duration is None:
        return None
    try:
        val = float(raw_duration)
        if val <= 0:
            return None
        return max(1, round(val * 1000))
    except (TypeError, ValueError):
        return None


def run_ingest(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest:
    """Probe input video and extract read-only lossless 48 kHz stereo PCM24 audio."""
    t0 = time.perf_counter()
    input_path = Path(manifest.input_video)
    if not input_path.is_file():
        raise DubPipeError(f"Input video file not found: '{input_path}'")

    probe = run_ffprobe_json(input_path, binary=config.binaries.ffprobe)
    streams = probe.get("streams") or []
    fmt = probe.get("format") or {}

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if audio_stream is None:
        raise DubPipeError("Input reel has no audio stream.")
    if video_stream is None:
        raise DubPipeError("Input reel has no video stream.")

    duration_ms = _parse_duration_ms(video_stream.get("duration")) or _parse_duration_ms(
        fmt.get("duration")
    )
    if duration_ms is None:
        duration_ms = _parse_duration_ms(audio_stream.get("duration"))

    work_dir = job_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    source_wav = work_dir / "source_audio.wav"

    run_ffmpeg(
        [
            "-i",
            input_path,
            "-vn",
            "-acodec",
            "pcm_s24le",
            "-ar",
            "48000",
            "-ac",
            "2",
            source_wav,
        ],
        binary=config.binaries.ffmpeg,
        overwrite=True,
        timeout_sec=config.execution.worker_timeout_sec,
    )

    stats = measure_wav_stats(source_wav)
    assert_non_silent_audio(stats)

    if duration_ms is None:
        duration_ms = int(stats["duration_ms"])

    raw_sr = audio_stream.get("sample_rate")
    raw_ch = audio_stream.get("channels")
    manifest.video_meta = VideoMeta(
        duration_ms=duration_ms,
        width=int(video_stream["width"]) if video_stream.get("width") is not None else None,
        height=int(video_stream["height"]) if video_stream.get("height") is not None else None,
        fps=_parse_fps(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate")),
        video_codec=video_stream.get("codec_name"),
        audio_codec=audio_stream.get("codec_name"),
        audio_sample_rate=int(raw_sr) if raw_sr is not None else None,
        audio_channels=int(raw_ch) if raw_ch is not None else None,
        audio_lufs=stats.get("integrated_lufs"),
    )
    manifest.artifacts.source_audio_wav = "work/source_audio.wav"
    manifest.telemetry["ingest"] = StageTelemetry(
        stage="ingest",
        worker_name="s1_ingest",
        venv="core",
        model_id=None,
        status="ok",
        device_used="cpu",
        fallback_used=False,
        elapsed_sec=round(time.perf_counter() - t0, 2),
    )
    return manifest
