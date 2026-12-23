"""Stage 1 ingest tests using real ffmpeg-generated synthetic MP4 fixtures."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest
from dubpipe.pipeline.s1_ingest import run_ingest
from dubpipe.utils.ffmpeg import check_binary


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _generate_mp4_with_audio(out_path: Path) -> None:
    ffmpeg = str(check_binary("ffmpeg"))
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x240:r=30:d=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100:duration=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _generate_video_only_mp4(out_path: Path) -> None:
    ffmpeg = str(check_binary("ffmpeg"))
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x240:r=30:d=1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def test_run_ingest_extracts_48k_pcm24_and_leaves_input_untouched(tmp_path: Path) -> None:
    input_mp4 = tmp_path / "sample.mp4"
    _generate_mp4_with_audio(input_mp4)
    before_hash = _sha256(input_mp4)
    before_mtime = input_mp4.stat().st_mtime_ns

    job_dir = tmp_path / "job"
    manifest = JobManifest(job_id="ingest_ok", input_video=str(input_mp4))
    cfg = load_config()

    run_ingest(manifest, job_dir, cfg)

    assert _sha256(input_mp4) == before_hash
    assert input_mp4.stat().st_mtime_ns == before_mtime
    assert manifest.video_meta is not None
    assert 1900 <= manifest.video_meta.duration_ms <= 2200
    assert manifest.video_meta.width == 320
    assert manifest.video_meta.height == 240
    assert manifest.video_meta.fps == 30.0
    assert manifest.video_meta.audio_lufs is not None
    assert manifest.artifacts.source_audio_wav == "work/source_audio.wav"
    assert "ingest" in manifest.telemetry
    assert manifest.telemetry["ingest"].device_used == "cpu"

    out_wav = job_dir / "work" / "source_audio.wav"
    info = sf.info(str(out_wav))
    assert info.samplerate == 48000
    assert info.channels == 2
    assert info.subtype == "PCM_24"


def test_run_ingest_rejects_video_without_audio(tmp_path: Path) -> None:
    input_mp4 = tmp_path / "no_audio.mp4"
    _generate_video_only_mp4(input_mp4)

    manifest = JobManifest(job_id="ingest_no_audio", input_video=str(input_mp4))
    with pytest.raises(DubPipeError, match="no audio stream"):
        run_ingest(manifest, tmp_path / "job", load_config())
