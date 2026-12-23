"""Tests for Stage 2 orchestration, stem classification, OOM detection, and fallback plans."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from dubpipe.config import load_config
from dubpipe.models.manifest import JobManifest
from dubpipe.models.worker_io import WorkerResponse
from dubpipe.pipeline import s2_separate
from dubpipe_workers.separate_worker import (
    build_attempt_plan,
    classify_stems,
    mix_and_resample_to_48k_pcm24,
)
from dubpipe_workers.telemetry_helper import is_oom_error


def _write_wav(path: Path, data: np.ndarray, sr: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stereo = np.stack([data, data], axis=1) if data.ndim == 1 else data
    sf.write(str(path), stereo, sr, subtype="PCM_24")


def test_run_separate_populates_manifest_and_metrics(tmp_path: Path, monkeypatch: Any) -> None:
    sr = 48000
    t = np.linspace(0.0, 1.5, int(sr * 1.5), endpoint=False)
    env = 0.5 + 0.5 * np.sin(2.0 * np.pi * 2.0 * t)
    vocals = 0.4 * env * np.sin(2.0 * np.pi * 800.0 * t)
    bgm = 0.2 * np.sin(2.0 * np.pi * 100.0 * t)

    job_dir = tmp_path / "job"
    src_wav = job_dir / "work" / "source_audio.wav"
    _write_wav(src_wav, vocals + bgm, sr)

    def _fake_run_worker(**kwargs: Any) -> WorkerResponse:
        payload = kwargs["payload"]
        _write_wav(Path(payload["out_vocals_wav"]), vocals, sr)
        _write_wav(Path(payload["out_bgm_wav"]), bgm, sr)
        return WorkerResponse(
            status="ok",
            device_used="cuda",
            fallback_used=False,
            peak_vram_mb=1500.0,
            peak_ram_mb=1800.0,
            elapsed_sec=3.21,
            artifacts={
                "vocals_raw_wav": payload["out_vocals_wav"],
                "bgm_sfx_wav": payload["out_bgm_wav"],
            },
            payload={"model_used": payload["model"]},
        )

    monkeypatch.setattr(s2_separate, "run_worker", _fake_run_worker)

    manifest = JobManifest(job_id="sep_ok", input_video="input.mp4")
    manifest.artifacts.source_audio_wav = "work/source_audio.wav"
    cfg = load_config()

    s2_separate.run_separate(manifest, job_dir, cfg)

    assert manifest.artifacts.vocals_raw_wav == "work/vocals_raw.wav"
    assert manifest.artifacts.bgm_sfx_wav == "work/bgm_sfx.wav"
    assert manifest.separation_metrics is not None
    assert manifest.separation_metrics.model_used == cfg.separation.model
    assert manifest.separation_metrics.max_duration_drift_ms == 0
    assert manifest.separation_metrics.bleed_warning is False
    assert "separate" in manifest.telemetry
    assert manifest.telemetry["separate"].device_used == "cuda"
    assert manifest.telemetry["separate"].peak_vram_mb == 1500.0


def test_classify_stems_roformer_2_stem_and_demucs_4_stem() -> None:
    voc_2, bgm_2 = classify_stems(
        [
            Path("source_(Vocals)_model_bs_roformer.wav"),
            Path("source_(Instrumental)_model_bs_roformer.wav"),
        ]
    )
    assert "Vocals" in voc_2.name
    assert len(bgm_2) == 1
    assert "Instrumental" in bgm_2[0].name

    voc_4, bgm_4 = classify_stems(
        [
            Path("source_(Vocals)_htdemucs.wav"),
            Path("source_(Drums)_htdemucs.wav"),
            Path("source_(Bass)_htdemucs.wav"),
            Path("source_(Other)_htdemucs.wav"),
        ]
    )
    assert "Vocals" in voc_4.name
    assert len(bgm_4) == 3

    voc_nv, bgm_nv = classify_stems(
        [
            Path("clip_vocals.wav"),
            Path("clip_no_vocals.wav"),
        ]
    )
    assert voc_nv.name == "clip_vocals.wav"
    assert bgm_nv == [Path("clip_no_vocals.wav")]


def test_build_attempt_plan_and_oom_detection() -> None:
    cuda_plan = build_attempt_plan(
        "model_bs_roformer_ep_317_sdr_12.9755.ckpt", "htdemucs", "auto", True
    )
    assert cuda_plan == [
        ("model_bs_roformer_ep_317_sdr_12.9755.ckpt", "cuda"),
        ("htdemucs.yaml", "cuda"),
        ("htdemucs.yaml", "cpu"),
    ]

    cpu_plan = build_attempt_plan(
        "model_bs_roformer_ep_317_sdr_12.9755.ckpt", "htdemucs", "cpu", True
    )
    assert cpu_plan == [
        ("model_bs_roformer_ep_317_sdr_12.9755.ckpt", "cpu"),
        ("htdemucs.yaml", "cpu"),
    ]

    assert is_oom_error(RuntimeError("CUDA out of memory. Tried to allocate 512 MiB")) is True
    assert (
        is_oom_error(RuntimeError("BFCArena::AllocateRawInternal failed to allocate memory"))
        is True
    )
    assert is_oom_error(ValueError("bad stem filename")) is False


def test_mix_and_resample_to_48k_pcm24(tmp_path: Path) -> None:
    sr_in = 44100
    t = np.linspace(0.0, 0.5, int(sr_in * 0.5), endpoint=False)
    s1 = tmp_path / "drums.wav"
    s2 = tmp_path / "bass.wav"
    _write_wav(s1, 0.6 * np.sin(2.0 * np.pi * 120.0 * t), sr_in)
    _write_wav(s2, 0.6 * np.sin(2.0 * np.pi * 220.0 * t), sr_in)

    out_wav = tmp_path / "bgm_48k.wav"
    mix_and_resample_to_48k_pcm24([s1, s2], out_wav, 48000)

    info = sf.info(str(out_wav))
    assert info.samplerate == 48000
    assert info.channels == 2
    assert info.subtype == "PCM_24"
    assert abs(info.duration - 0.5) < 0.02
