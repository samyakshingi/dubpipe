"""Integration tests for Stage 3, Stage 4, edit-transcript, and select-ref CLI commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from typer.testing import CliRunner

from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.models.manifest import (
    JobManifest,
    VoiceRef,
    VoiceRefCandidate,
    load_manifest,
    save_manifest,
)
from dubpipe.models.worker_io import WorkerResponse
from dubpipe.pipeline import s3_transcribe

runner = CliRunner()


def _write_tone_wav(path: Path, dur_sec: float = 10.0, sr: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = 0.35 * np.sin(2.0 * np.pi * 150.0 * t)
    sf.write(str(path), np.stack([sig, sig], axis=1), sr, subtype="PCM_24")


def test_run_transcribe_with_mocked_worker(tmp_path: Path, monkeypatch: Any) -> None:
    job_dir = tmp_path / "job"
    voc_wav = job_dir / "work" / "vocals_raw.wav"
    _write_tone_wav(voc_wav, dur_sec=6.0)

    def _fake_worker(**kwargs: Any) -> WorkerResponse:
        out_json = Path(kwargs["payload"]["out_asr_raw_json"])
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(
            json.dumps(
                {
                    "language": "en",
                    "language_probability": 0.99,
                    "duration_sec": 6.0,
                    "raw_segments": [
                        {
                            "id": 1,
                            "start_ms": 0,
                            "end_ms": 2500,
                            "text": "The giant never moved.",
                            "avg_logprob": -0.15,
                            "no_speech_prob": 0.01,
                            "words": [
                                {
                                    "word": "The",
                                    "start_ms": 0,
                                    "end_ms": 400,
                                    "probability": 0.99,
                                },
                                {
                                    "word": "giant",
                                    "start_ms": 420,
                                    "end_ms": 1000,
                                    "probability": 0.98,
                                },
                                {
                                    "word": "never",
                                    "start_ms": 1020,
                                    "end_ms": 1600,
                                    "probability": 0.99,
                                },
                                {
                                    "word": "moved.",
                                    "start_ms": 1620,
                                    "end_ms": 2500,
                                    "probability": 0.99,
                                },
                            ],
                        },
                        {
                            "id": 2,
                            "start_ms": 2800,
                            "end_ms": 5400,
                            "text": "Nobody here ever lies.",
                            "avg_logprob": -0.85,
                            "no_speech_prob": 0.02,
                            "words": [
                                {
                                    "word": "Nobody",
                                    "start_ms": 2800,
                                    "end_ms": 3400,
                                    "probability": 0.9,
                                },
                                {
                                    "word": "here",
                                    "start_ms": 3420,
                                    "end_ms": 3900,
                                    "probability": 0.9,
                                },
                                {
                                    "word": "ever",
                                    "start_ms": 3920,
                                    "end_ms": 4600,
                                    "probability": 0.8,
                                },
                                {
                                    "word": "lies.",
                                    "start_ms": 4620,
                                    "end_ms": 5400,
                                    "probability": 0.85,
                                },
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        return WorkerResponse(
            status="ok",
            device_used="cuda",
            peak_vram_mb=950.0,
            peak_ram_mb=1800.0,
            elapsed_sec=2.5,
            artifacts={"asr_raw_json": str(out_json)},
            payload={"model_used": "large-v3-turbo"},
        )

    monkeypatch.setattr(s3_transcribe, "run_worker", _fake_worker)

    manifest = JobManifest(job_id="s3_test", input_video="x.mp4")
    manifest.artifacts.vocals_raw_wav = "work/vocals_raw.wav"
    s3_transcribe.run_transcribe(manifest, job_dir, load_config())

    assert len(manifest.segments) == 2
    assert manifest.segments[0].prosody is not None
    assert manifest.segments[0].prosody.f0_median_hz is not None
    assert manifest.segments[0].prosody.pause_after_ms == 300
    assert manifest.segments[1].asr_confidence == -0.85
    assert manifest.telemetry["transcribe"].device_used == "cuda"


def test_cli_edit_transcript_and_select_ref_stale_invalidation(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "job_cli"
    cand_dir = job_dir / "work" / "ref_candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    _write_tone_wav(cand_dir / "cand_01.wav", dur_sec=1.0, sr=24000)
    _write_tone_wav(cand_dir / "cand_02.wav", dur_sec=1.2, sr=24000)
    _write_tone_wav(job_dir / "work" / "voice_ref.wav", dur_sec=1.0, sr=24000)

    from dubpipe.models.manifest import Segment

    manifest = JobManifest(
        job_id="job_cli",
        input_video="clip.mp4",
        segments=[
            Segment(id=1, start_ms=0, end_ms=3000, source_text="First line."),
            Segment(id=2, start_ms=3100, end_ms=6000, source_text="Second line."),
        ],
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="First line.",
            start_ms=0,
            end_ms=3000,
            duration_ms=3000,
            peak_dbfs=-3.0,
            candidates=[
                VoiceRefCandidate(
                    index=1,
                    start_ms=0,
                    end_ms=3000,
                    transcript="First line.",
                    score=90.0,
                    wav_path="work/ref_candidates/cand_01.wav",
                    peak_dbfs=-3.0,
                ),
                VoiceRefCandidate(
                    index=2,
                    start_ms=3100,
                    end_ms=6000,
                    transcript="Second line.",
                    score=85.0,
                    wav_path="work/ref_candidates/cand_02.wav",
                    peak_dbfs=-3.0,
                ),
            ],
        ),
    )
    for st in ("ingest", "separate", "transcribe", "ref_clip", "translate", "synthesize"):
        manifest.stage_status[st] = "completed"  # type: ignore[index]
    save_manifest(manifest, job_dir / "manifest.json")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n", encoding="utf-8")

    # Edit segment 1 (inside ref window 0-3000) -> marks ref_clip & translate..mix stale
    res_edit = runner.invoke(
        app,
        [
            "edit-transcript",
            "job_cli",
            "--seg",
            "1",
            "--text",
            "Fixed line.",
            "--config",
            str(cfg_path),
        ],
    )
    assert res_edit.exit_code == 0
    m1 = load_manifest(job_dir / "manifest.json")
    assert m1.segments[0].source_text == "Fixed line."
    assert m1.segments[0].status.translation == "stale"
    assert m1.stage_status["ref_clip"] == "stale"
    assert m1.stage_status["translate"] == "stale"
    assert m1.stage_status["synthesize"] == "stale"

    # Re-mark synthesize completed, then switch ref candidate -> only synthesize..mix go stale
    m1.stage_status["translate"] = "completed"
    m1.stage_status["synthesize"] = "completed"
    save_manifest(m1, job_dir / "manifest.json")

    res_sel = runner.invoke(
        app, ["select-ref", "job_cli", "--candidate", "2", "--config", str(cfg_path)]
    )
    assert res_sel.exit_code == 0
    m2 = load_manifest(job_dir / "manifest.json")
    assert m2.voice_ref is not None
    assert m2.voice_ref.selected_transcript == "Second line."
    assert m2.voice_ref.provider_voice_id is None
    assert m2.stage_status["translate"] == "completed"
    assert m2.stage_status["synthesize"] == "stale"
