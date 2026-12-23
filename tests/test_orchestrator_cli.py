"""Tests for PipelineOrchestrator resumability, consent guard, and Typer CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.exceptions import ConsentRequiredError
from dubpipe.models.manifest import (
    STAGE_ORDER,
    JobManifest,
    StageName,
    load_manifest,
    save_manifest,
)
from dubpipe.pipeline.orchestrator import PipelineOrchestrator

runner = CliRunner()


def _make_handlers(log: list[StageName]) -> dict[StageName, object]:
    handlers: dict[StageName, object] = {}
    for stage in STAGE_ORDER:

        def _h(_m: JobManifest, _ws: Path, s: StageName = stage) -> None:
            log.append(s)

        handlers[stage] = _h
    return handlers


def test_orchestrator_stop_after_and_resume(tmp_path: Path) -> None:
    cfg = load_config()
    log: list[StageName] = []
    orch = PipelineOrchestrator(cfg, stage_handlers=_make_handlers(log))  # type: ignore[arg-type]

    manifest = JobManifest(job_id="j1", input_video="v.mp4", consent_confirmed=True)
    orch.run(manifest, tmp_path, stop_after="transcribe")
    assert log == ["ingest", "separate", "transcribe"]

    reloaded = load_manifest(tmp_path / "manifest.json")
    assert reloaded.stage_status["transcribe"] == "completed"
    assert reloaded.stage_status["ref_clip"] == "pending"

    orch.run(reloaded, tmp_path)
    assert log == list(STAGE_ORDER)
    final = load_manifest(tmp_path / "manifest.json")
    assert all(final.stage_status[s] == "completed" for s in STAGE_ORDER)


def test_orchestrator_consent_guard(tmp_path: Path) -> None:
    cfg = load_config()
    log: list[StageName] = []
    orch = PipelineOrchestrator(cfg, stage_handlers=_make_handlers(log))  # type: ignore[arg-type]

    manifest = JobManifest(job_id="j2", input_video="v.mp4", consent_confirmed=False)
    with pytest.raises(ConsentRequiredError):
        orch.run(manifest, tmp_path)
    assert log == ["ingest", "separate", "transcribe", "ref_clip", "translate"]
    saved = load_manifest(tmp_path / "manifest.json")
    assert saved.stage_status["translate"] == "completed"
    assert saved.stage_status["synthesize"] == "pending"


def test_cli_doctor_masks_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "SUPER_SECRET_TEST_KEY_123456"
    monkeypatch.setenv("GEMINI_API_KEY", secret)

    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0
    assert secret not in res.output
    assert "PRESENT (masked)" in res.output
    assert "indic_parler_local" in res.output

    res_off = runner.invoke(app, ["doctor", "--offline"])
    assert res_off.exit_code == 0
    assert "nllb_local" in res_off.output


def test_cli_inspect_existing_manifest(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "demo_job"
    manifest = JobManifest(job_id="demo_job", input_video="clip.mp4", consent_confirmed=True)
    save_manifest(manifest, job_dir / "manifest.json")

    cfg_path = tmp_path / "test.yaml"
    cfg_path.write_text(f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n", encoding="utf-8")

    res = runner.invoke(app, ["inspect", "demo_job", "--config", str(cfg_path)])
    assert res.exit_code == 0
    assert "demo_job" in res.output
    assert "schema v2.1" in res.output
