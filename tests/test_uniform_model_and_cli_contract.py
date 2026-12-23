"""Offline tests for uniform-model seam guard, --voice pinning, inspect --json, and exit 75."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf
from typer.testing import CliRunner

from dubpipe.cli import EXIT_PAUSED_NO_KEYS, app
from dubpipe.config import load_config
from dubpipe.exceptions import AllKeysExhaustedError
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    StageTelemetry,
    VoiceCasting,
    VoiceRef,
    load_manifest,
    save_manifest,
)
from dubpipe.models.quality import QualityCheckItem, QualityReport
from dubpipe.pipeline.s6_synthesize import run_synthesize
from dubpipe.providers.registry import ProviderRegistry
from dubpipe.providers.tts import GEMINI_TTS_DESCRIPTOR
from dubpipe.providers.tts.clip_utils import read_meta, write_meta_atomic
from dubpipe.utils.paths import get_repo_root

runner = CliRunner()


def _write_wav(path: Path, dur_sec: float = 1.0, sr: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sf.write(str(path), 0.35 * np.sin(2.0 * np.pi * 220.0 * t), sr, subtype="PCM_24")


def _make_synth_job(tmp_path: Path, job_id: str) -> tuple[JobManifest, Path]:
    job_dir = tmp_path / job_id
    _write_wav(job_dir / "work" / "voice_ref.wav", dur_sec=1.5)
    manifest = JobManifest(
        job_id=job_id,
        input_video="reel.mp4",
        consent_confirmed=True,
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Ref.",
            start_ms=0,
            end_ms=1500,
            duration_ms=1500,
        ),
        segments=[
            Segment(id=1, start_ms=0, end_ms=2000, source_text="One.", target_text="एक लाइन।"),
            Segment(id=2, start_ms=2800, end_ms=4800, source_text="Two.", target_text="दो लाइन।"),
        ],
    )
    for st in ("ingest", "separate", "transcribe", "ref_clip", "translate"):
        manifest.stage_status[st] = "completed"
    for seg in manifest.segments:
        seg.status.translation = "completed"
    save_manifest(manifest, job_dir / "manifest.json")
    return manifest, job_dir


class _StepdownGeminiTTS:
    descriptor = GEMINI_TTS_DESCRIPTOR

    def __init__(self, models_sequence: list[str]) -> None:
        self._seq = list(models_sequence)
        self._pool: list[str] | None = None
        self.last_model_used = models_sequence[0]
        self.models_used: list[str] = []
        self.model_fallback_reasons: list[str] = []
        self.calls: list[tuple[int, str]] = []

    def reset_usage_tracking(self) -> None:
        self.models_used.clear()
        self.model_fallback_reasons.clear()

    def set_model_pool(self, pool: list[str] | None) -> None:
        self._pool = list(pool) if pool else None

    def set_voice_override(self, _voice: str | None) -> None:
        return None

    def prepare_voice(self, *_args: Any) -> str:
        return "gemini_preset_fenrir"

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: Any = None,
        segment_id: int = 1,
        cache_hash: str | None = None,
        job_id: str | None = None,
        checkpoint_cb: Any = None,
    ) -> int:
        del text, voice_id, language, workspace_dir, acting, job_id, checkpoint_cb
        model = self._pool[0] if self._pool else self._seq.pop(0)
        self.last_model_used = model
        if model not in self.models_used:
            self.models_used.append(model)
        self.calls.append((segment_id, model))
        _write_wav(out_wav, dur_sec=1.0)
        write_meta_atomic(
            out_wav.with_suffix(".meta.json"),
            {
                "segment_id": segment_id,
                "cache_hash": cache_hash,
                "sample_rate": 24000,
                "raw_duration_ms": 1000,
                "model_id": model,
                "model_used": model,
            },
        )
        return 1000


def test_uniform_model_pause_on_stepdown(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    cfg.tts.synthesis_strategy = "segment_mode"
    cfg.tts.require_uniform_model = True
    cfg.tts.uniform_model_policy = "pause_on_stepdown"
    cfg.rotator.enabled = False

    manifest, job_dir = _make_synth_job(tmp_path, "seam_pause")
    fake = _StepdownGeminiTTS(["gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview"])
    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: fake)

    with pytest.raises(AllKeysExhaustedError):
        run_synthesize(manifest, job_dir, cfg, registry=reg)

    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.stage_status["synthesize"] == "paused_no_keys"
    assert reloaded.pause_state is not None
    assert reloaded.pause_state.paused_stage == "synthesize"
    assert reloaded.pause_state.reason == "uniform_model_stepdown_blocked"
    assert reloaded.segments[0].status.tts == "completed"
    assert reloaded.segments[1].status.tts != "completed"
    # Mismatched segment 2 clip must have been removed so resume won't recover it
    assert not (job_dir / "work" / "segs" / "seg_002_raw.wav").exists()
    assert not (job_dir / "work" / "segs" / "seg_002_raw.meta.json").exists()
    m1 = read_meta(job_dir / "work" / "segs" / "seg_001_raw.meta.json")
    assert m1 is not None and m1["model_used"] == "gemini-3.8-flash-tts"


def test_uniform_model_rerender_on_stepdown(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    cfg.tts.synthesis_strategy = "segment_mode"
    cfg.tts.require_uniform_model = True
    cfg.tts.uniform_model_policy = "rerender_on_stepdown"
    cfg.rotator.enabled = False

    manifest, job_dir = _make_synth_job(tmp_path, "seam_rerender")
    fake = _StepdownGeminiTTS(["gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview"])
    reg = ProviderRegistry(cfg)
    reg.register_tts(GEMINI_TTS_DESCRIPTOR, lambda _c: fake)

    out = run_synthesize(manifest, job_dir, cfg, registry=reg)
    assert all(seg.status.tts == "completed" for seg in out.segments)
    m1 = read_meta(job_dir / "work" / "segs" / "seg_001_raw.meta.json")
    m2 = read_meta(job_dir / "work" / "segs" / "seg_002_raw.meta.json")
    assert m1 is not None and m1["model_used"] == "gemini-3.1-flash-tts-preview"
    assert m2 is not None and m2["model_used"] == "gemini-3.1-flash-tts-preview"
    assert out.telemetry["synthesize"].model_id == "gemini-3.1-flash-tts-preview"
    assert out.telemetry["synthesize"].fallback_used is True


def test_cli_inspect_json_is_pure_and_accurate(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "json_job"
    out_mp4 = tmp_path / "final.mp4"
    out_mp4.write_bytes(b"fake_mp4")
    (job_dir / "social_caption.json").parent.mkdir(parents=True, exist_ok=True)
    (job_dir / "social_caption.json").write_text("{}", encoding="utf-8")

    qr = QualityReport(
        job_id="json_job",
        overall_passed=True,
        checks=[
            QualityCheckItem(name="av_sync", status="pass", message="ok"),
            QualityCheckItem(
                name="loudness", severity="warning", status="warn", message="-15.2 LUFS"
            ),
        ],
    )
    (job_dir / "quality_report.json").write_text(qr.model_dump_json(), encoding="utf-8")

    manifest = JobManifest(
        job_id="json_job",
        input_video="src.mp4",
        voice_casting=VoiceCasting(genre_tone="mystery_suspense", gemini_voice="Fenrir"),
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Ref.",
            start_ms=0,
            end_ms=1500,
            duration_ms=1500,
            provider_voice_id="gemini_preset_fenrir",
        ),
        segments=[
            Segment(id=1, start_ms=0, end_ms=2000, source_text="Hello.", target_text="नमस्ते।")
        ],
    )
    manifest.artifacts.output_video_mp4 = str(out_mp4)
    manifest.artifacts.quality_report_json = "quality_report.json"
    manifest.telemetry["translate"] = StageTelemetry(
        stage="translate", provider="gemini_api", model_id="gemini-3.8-flash"
    )
    manifest.telemetry["synthesize"] = StageTelemetry(
        stage="synthesize", provider="gemini_tts_api", model_id="gemini-3.8-flash-tts"
    )
    save_manifest(manifest, job_dir / "manifest.json")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n", encoding="utf-8")

    res = runner.invoke(app, ["inspect", "json_job", "--config", str(cfg_path), "--json"])
    assert res.exit_code == 0
    assert "\x1b[" not in res.stdout
    data = json.loads(res.stdout)
    assert data["job_id"] == "json_job"
    assert data["output_exists"] is True
    assert data["qc_passed"] is True
    assert data["qc_warning_count"] == 1
    assert data["voice_used"] == "gemini_preset_fenrir"
    assert data["genre_archetype"] == "mystery_suspense"
    assert data["is_paused_no_keys"] is False
    assert data["models_used"]["translate"] == "gemini-3.8-flash"
    assert data["social_caption_path"].endswith("social_caption.json")
    assert data["segment_count"] == 1


def test_cli_voice_validation_and_resume_exit_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expr_cfg = get_repo_root() / "configs" / "expressive_gemini.yaml"
    sp_cfg = get_repo_root() / "configs" / "compare_speechify.yaml"

    bad = runner.invoke(app, ["run", "dummy.mp4", "--voice", "alec", "--config", str(sp_cfg)])
    assert bad.exit_code == 2

    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "v_job"
    save_manifest(
        JobManifest(job_id="v_job", input_video="dummy.mp4", consent_confirmed=True),
        job_dir / "manifest.json",
    )
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n  allow_external_tts: true\n"
        f"tts:\n  provider: gemini_tts_api\n  fallback_provider: null\n",
        encoding="utf-8",
    )

    def _mock_pause(*_args: Any, **_kwargs: Any) -> None:
        raise AllKeysExhaustedError(
            "exhausted",
            provider="gemini",
            model_pool=["gemini-3.8-flash-tts"],
            earliest_recovery="2026-12-23T08:00:00+00:00",
        )

    monkeypatch.setattr("dubpipe.cli.PipelineOrchestrator.run", _mock_pause)

    res = runner.invoke(app, ["resume", "v_job", "--voice", "Orus", "--config", str(cfg_path)])
    assert res.exit_code == EXIT_PAUSED_NO_KEYS == 75
    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.voice_casting is not None
    assert reloaded.voice_casting.gemini_voice == "Orus"
    assert reloaded.voice_casting.manual_voice_override is True

    # Ensure expressive config loads cleanly with Fenrir accepted
    good_cfg = load_config(expr_cfg)
    assert good_cfg.tts.require_uniform_model is True
    assert good_cfg.tts.uniform_model_policy == "pause_on_stepdown"


def test_default_yaml_has_stage5_pool_and_stays_local_tts() -> None:
    cfg = load_config(get_repo_root() / "configs" / "default.yaml")
    assert cfg.execution.allow_external_tts is False
    assert cfg.tts.provider == "indic_parler_local"
    assert cfg.tts.require_uniform_model is False
    assert cfg.rotator.gemini_model_pool == [
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-2.5-flash",
    ]
