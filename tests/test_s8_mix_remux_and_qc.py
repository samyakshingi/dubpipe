"""Synthetic 4s FFmpeg MP4 end-to-end test for Stage 8 mix/remux and all 12 QC checks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    SeparationMetrics,
    VideoMeta,
)
from dubpipe.models.quality import QualityReport
from dubpipe.pipeline.s8_mix_remux import run_mix_remux
from dubpipe.providers.tts.clip_utils import write_meta_atomic
from dubpipe.quality.evaluator import evaluate_job_quality
from dubpipe.utils.ffmpeg import check_binary, run_ffprobe_json


def _make_synthetic_mp4(out_mp4: Path, dur_sec: int = 4) -> None:
    ffmpeg = str(check_binary("ffmpeg"))
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=navy:s=320x240:r=30:d={dur_sec}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={dur_sec}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(out_mp4),
        ],
        check=True,
        capture_output=True,
    )


def _write_stereo(path: Path, mono: np.ndarray, sr: int = 48000, subtype: str = "PCM_24") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.stack([mono, mono], axis=1), sr, subtype=subtype)


def _prepare_job(tmp_path: Path) -> tuple[JobManifest, Path, Path]:
    in_mp4 = tmp_path / "source_reel.mp4"
    _make_synthetic_mp4(in_mp4, dur_sec=4)

    job_dir = tmp_path / "workspaces" / "job_s8"
    work = job_dir / "work"
    segs_dir = work / "segs"
    segs_dir.mkdir(parents=True, exist_ok=True)

    sr = 48000
    t_full = np.linspace(0.0, 3.8, int(sr * 3.8), endpoint=False)  # intentionally 200 ms shorter
    voc = 0.25 * np.sin(2.0 * np.pi * 520.0 * t_full)
    bgm = 0.08 * np.sin(2.0 * np.pi * 110.0 * t_full)
    _write_stereo(work / "source_audio.wav", voc + bgm, sr)
    _write_stereo(work / "dub_vocals_aligned.wav", voc, sr)
    _write_stereo(work / "bgm_sfx.wav", bgm, sr)

    t_seg = np.linspace(0.0, 1.5, int(sr * 1.5), endpoint=False)
    for sid in (1, 2):
        seg_wav = segs_dir / f"seg_{sid:03d}_raw.wav"
        _write_stereo(seg_wav, 0.4 * np.sin(2.0 * np.pi * 300.0 * t_seg), sr)
        write_meta_atomic(
            seg_wav.with_suffix(".meta.json"),
            {
                "segment_id": sid,
                "cache_hash": f"h{sid}",
                "sample_rate": sr,
                "actual_ms": 1500,
                "peak_dbfs": -7.9,
                "internal_silence_ratio": 0.05,
            },
        )

    manifest = JobManifest(
        job_id="job_s8",
        input_video=str(in_mp4),
        target_lang="hi",
        consent_confirmed=True,
        video_meta=VideoMeta(
            duration_ms=4000,
            width=320,
            height=240,
            fps=30.0,
            video_codec="h264",
            audio_codec="aac",
            audio_sample_rate=48000,
            audio_channels=1,
            audio_lufs=-14.0,
        ),
        separation_metrics=SeparationMetrics(
            model_used="test_roformer",
            source_duration_ms=4000,
            vocals_duration_ms=4000,
            bgm_duration_ms=4000,
            max_duration_drift_ms=0,
            vocals_rms_dbfs=-15.0,
            bgm_rms_dbfs=-25.0,
            vocal_to_bgm_ratio_db=10.0,
            residual_vocal_bleed_ratio=0.02,
            bleed_warning=False,
        ),
        segments=[
            Segment(
                id=1,
                start_ms=0,
                end_ms=1800,
                source_text="Hello.",
                target_text="नमस्ते।",
                tts_wav="work/segs/seg_001_raw.wav",
                actual_ms=1500,
                solved_start_ms=0,
                stretch_ratio=1.0,
            ),
            Segment(
                id=2,
                start_ms=2000,
                end_ms=3800,
                source_text="World.",
                target_text="दुनिया।",
                tts_wav="work/segs/seg_002_raw.wav",
                actual_ms=1500,
                solved_start_ms=2000,
                stretch_ratio=1.0,
            ),
        ],
    )
    manifest.artifacts.source_audio_wav = "work/source_audio.wav"
    manifest.artifacts.dubbed_track_wav = "work/dub_vocals_aligned.wav"
    manifest.artifacts.bgm_sfx_wav = "work/bgm_sfx.wav"
    for seg in manifest.segments:
        seg.status.translation = "completed"
        seg.status.tts = "completed"
        seg.status.alignment = "completed"
    return manifest, job_dir, in_mp4


def test_s8_mix_remux_copy_identity_and_12_qc_checks(tmp_path: Path) -> None:
    manifest, job_dir, in_mp4 = _prepare_job(tmp_path)
    cfg = load_config()
    cfg.execution.outputs_dir = str(tmp_path / "outputs")

    run_mix_remux(manifest, job_dir, cfg)

    out_mp4 = Path(manifest.artifacts.output_video_mp4 or "")
    assert out_mp4.is_file()
    assert out_mp4.resolve() != in_mp4.resolve()

    probe_in = run_ffprobe_json(in_mp4)
    probe_out = run_ffprobe_json(out_mp4)
    v_in = next(s for s in probe_in["streams"] if s["codec_type"] == "video")
    v_out = next(s for s in probe_out["streams"] if s["codec_type"] == "video")
    assert v_out["codec_name"] == v_in["codec_name"]
    assert v_out["width"] == v_in["width"]
    assert v_out["height"] == v_in["height"]
    assert v_out["avg_frame_rate"] == v_in["avg_frame_rate"]

    qr_path = job_dir / "quality_report.json"
    qr = QualityReport.model_validate(json.loads(qr_path.read_text(encoding="utf-8")))
    assert len(qr.checks) == 12
    assert qr.overall_passed is True
    check_map = {c.name: c for c in qr.checks}
    assert check_map["av_sync_and_video_integrity"].passed is True
    assert check_map["tts_segment_clipping"].passed is True
    assert check_map["tts_internal_silence_ratio"].passed is True


def test_qc_negative_guards_catch_clipping_and_dead_silence(tmp_path: Path) -> None:
    manifest, job_dir, _ = _prepare_job(tmp_path)
    cfg = load_config()
    cfg.execution.outputs_dir = str(tmp_path / "outputs")
    run_mix_remux(manifest, job_dir, cfg)

    # Inject +0.1 dBFS clipped seg 1 and 50% internal silence ratio on seg 2
    sr = 48000
    hot = 1.012 * np.sin(2.0 * np.pi * 440.0 * np.linspace(0.0, 1.0, sr, endpoint=False))
    sf.write(str(job_dir / "work/segs/seg_001_raw.wav"), hot, sr, subtype="FLOAT")
    write_meta_atomic(
        job_dir / "work/segs/seg_002_raw.meta.json",
        {
            "segment_id": 2,
            "cache_hash": "h2",
            "sample_rate": sr,
            "actual_ms": 1500,
            "peak_dbfs": -6.0,
            "internal_silence_ratio": 0.50,
        },
    )

    qr = evaluate_job_quality(manifest, job_dir, cfg)
    check_map = {c.name: c for c in qr.checks}
    assert check_map["tts_segment_clipping"].passed is False
    assert check_map["tts_segment_clipping"].status == "warn"
    assert check_map["tts_internal_silence_ratio"].passed is False
    assert check_map["tts_internal_silence_ratio"].status == "warn"
    assert check_map["tts_internal_silence_ratio"].threshold == "<= 0.42"

    # Intentional dramatic pause (0.39) passes recalibrated <= 0.42 threshold.
    write_meta_atomic(
        job_dir / "work/segs/seg_002_raw.meta.json",
        {
            "segment_id": 2,
            "cache_hash": "h2",
            "sample_rate": sr,
            "actual_ms": 1500,
            "peak_dbfs": -6.0,
            "internal_silence_ratio": 0.39,
        },
    )
    qr2 = evaluate_job_quality(manifest, job_dir, cfg)
    assert {c.name: c for c in qr2.checks}["tts_internal_silence_ratio"].passed is True


def test_sfx_bleed_gate_suppresses_whispers_and_preserves_loud_sfx() -> None:
    from dubpipe.pipeline.s8_mix_remux import _compute_ducking_gain

    sr = 48000
    n = sr * 2
    vocals = np.zeros((n, 2), dtype=np.float64)  # silent Hindi gap during orig speech
    bgm = np.zeros((n, 2), dtype=np.float64)
    # First 1.0s: faint English bleed (-58 dBFS); second 1.0s: loud SFX spike (-26 dBFS)
    bgm[:sr] = 10.0 ** (-58.0 / 20.0)
    bgm[sr:] = 10.0 ** (-26.0 / 20.0)
    segs = [Segment(id=1, start_ms=0, end_ms=2000, source_text="test")]

    gain_gated = _compute_ducking_gain(
        vocals, segs, sr, bgm_stereo=bgm, sfx_bleed_gate=True, bleed_gate_db=-24.0
    )
    # Quiet bleed middle (0.5s) is attenuated strongly (~-24 dB => linear < 0.1)
    assert float(gain_gated[sr // 2, 0]) < 0.12
    # Loud SFX releases smoothly toward 0 dB (>0.82 at +0.5s, >0.95 at +0.9s)
    assert float(gain_gated[sr + sr // 2, 0]) > 0.82
    assert float(gain_gated[sr + int(0.9 * sr), 0]) > 0.95

    # Normal music bed (sfx_bleed_gate=False) stays completely untouched (1.0)
    gain_music = _compute_ducking_gain(vocals, segs, sr, bgm_stereo=bgm, sfx_bleed_gate=False)
    assert float(gain_music[sr // 2, 0]) == 1.0
