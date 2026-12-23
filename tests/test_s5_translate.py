"""Stage 5 tests: resumability, manual_override protection, NLLB path, and edit-segment CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.models.manifest import (
    ActingDirection,
    JobManifest,
    ProsodyMetrics,
    Segment,
    load_manifest,
    save_manifest,
)
from dubpipe.models.worker_io import WorkerResponse
from dubpipe.pipeline import s5_translate
from dubpipe.providers.base import TranslationResult
from dubpipe.providers.registry import ProviderRegistry
from dubpipe.providers.translators import GEMINI_DESCRIPTOR, nllb_local

runner = CliRunner()


class _FakeGeminiProvider:
    descriptor = GEMINI_DESCRIPTOR

    def __init__(self) -> None:
        self.calls: list[list[int]] = []

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
        context_segments: list[Segment] | None = None,
    ) -> list[TranslationResult]:
        self.calls.append([s.id for s in segments])
        return [
            TranslationResult(
                segment_id=s.id,
                target_text="नमस्ते दुनिया।",
                acting=ActingDirection(
                    emotion="curious_build",
                    parler_caption="Aman speaking with curious energy in a clear studio.",
                    exaggeration=0.72,
                    cfg_weight=0.0,
                    speaking_pace="normal",
                ),
            )
            for s in segments
        ]


def test_run_translate_resumes_and_preserves_manual_override(tmp_path: Path) -> None:
    cfg = load_config()
    fake = _FakeGeminiProvider()
    reg = ProviderRegistry(cfg)
    reg.register_translator(GEMINI_DESCRIPTOR, lambda _c: fake)

    manifest = JobManifest(
        job_id="s5_res",
        input_video="v.mp4",
        segments=[
            Segment(id=1, start_ms=0, end_ms=2500, source_text="Hello."),
            Segment(id=2, start_ms=2600, end_ms=5200, source_text="World."),
        ],
    )
    # Mark seg 1 completed with manual_override=True
    manifest.segments[0].target_text = "कस्टम लाइन।"
    manifest.segments[0].manual_override = True
    manifest.segments[0].status.translation = "completed"

    s5_translate.run_translate(manifest, tmp_path, cfg, registry=reg)
    assert fake.calls == [[2]]
    assert manifest.segments[0].target_text == "कस्टम लाइन।"
    assert manifest.segments[1].target_text == "नमस्ते दुनिया।"
    assert manifest.segments[1].estimated_aksharas == 6
    assert manifest.telemetry["translate"].provider == "gemini_api"

    # Second run skips completely
    s5_translate.run_translate(manifest, tmp_path, cfg, registry=reg)
    assert fake.calls == [[2]]


def test_run_translate_nllb_offline_with_prosody_acting(tmp_path: Path, monkeypatch: Any) -> None:
    def _fake_run_worker(**kwargs: Any) -> WorkerResponse:
        return WorkerResponse(
            status="ok",
            device_used="cuda",
            peak_vram_mb=0.0,
            peak_ram_mb=1100.0,
            elapsed_sec=1.5,
            payload={
                "model_used": "facebook/nllb-200-distilled-600M",
                "translations": ["जंगल में एक विशाल है।", "भाग दो के लिए पालन करें."],
            },
        )

    monkeypatch.setattr(nllb_local, "run_worker", _fake_run_worker)

    cfg = load_config(offline=True)
    manifest = JobManifest(
        job_id="s5_nllb",
        input_video="v.mp4",
        segments=[
            Segment(
                id=1,
                start_ms=0,
                end_ms=3000,
                source_text="There is a giant.",
                prosody=ProsodyMetrics(rms_dbfs=-25.0, syllables_per_sec=2.5),
            ),
            Segment(
                id=2,
                start_ms=3100,
                end_ms=5500,
                source_text="Follow for part two.",
                prosody=ProsodyMetrics(rms_dbfs=-15.0, syllables_per_sec=4.0),
            ),
        ],
    )
    s5_translate.run_translate(manifest, tmp_path, cfg)
    assert "जायंट" in (manifest.segments[0].target_text or "")
    assert "दैत्य" not in (manifest.segments[0].target_text or "")
    assert "फॉलो करो" in (manifest.segments[1].target_text or "")
    assert manifest.segments[0].acting.emotion == "hushed_tension"
    assert manifest.segments[1].acting.emotion == "intense_emphasis"
    assert manifest.telemetry["translate"].provider == "nllb_local"


def test_cli_edit_segment_sets_manual_override_and_stales_only_target(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "job_ed"
    manifest = JobManifest(
        job_id="job_ed",
        input_video="clip.mp4",
        segments=[
            Segment(id=1, start_ms=0, end_ms=3000, source_text="One.", target_text="एक।"),
            Segment(id=2, start_ms=3100, end_ms=6000, source_text="Two.", target_text="दो।"),
        ],
    )
    for seg in manifest.segments:
        seg.status.translation = "completed"
        seg.status.tts = "completed"
        seg.status.alignment = "completed"
        seg.status.quality = "completed"
    save_manifest(manifest, job_dir / "manifest.json")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n", encoding="utf-8")

    res = runner.invoke(
        app,
        [
            "edit-segment",
            "job_ed",
            "--seg",
            "1",
            "--text",
            "नमस्ते दुनिया।",
            "--emotion",
            "urgent",
            "--exaggeration",
            "0.85",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0
    reloaded = load_manifest(job_dir / "manifest.json")
    s1, s2 = reloaded.segments
    assert s1.manual_override is True
    assert s1.target_text == "नमस्ते दुनिया।"
    assert s1.estimated_aksharas == 6
    assert s1.acting.emotion == "urgent"
    assert s1.acting.exaggeration == 0.85
    assert s1.status.tts == "stale"
    assert s2.manual_override is False
    assert s2.status.tts == "completed"


def test_run_translate_pre_tts_sync_tightening_trims_over_budget(tmp_path: Path) -> None:
    class _VerboseThenTightGemini:
        descriptor = GEMINI_DESCRIPTOR

        def __init__(self) -> None:
            self.tighten_calls: list[list[tuple[int, int]]] = []

        def translate_segments(
            self,
            segments: list[Segment],
            source_lang: str,
            target_lang: str,
            workspace_dir: Path,
            style: str = "light_hinglish",
        ) -> list[TranslationResult]:
            return [
                TranslationResult(
                    segment_id=s.id,
                    target_text=(
                        "यह एक बहुत ही ज़्यादा लंबी और धीमी लाइन है जिसमें ढेर सारे एक्स्ट्रा शब्द भरे हैं।"
                    ),
                    acting=ActingDirection(emotion="tense"),
                )
                for s in segments
            ]

        def rewrite_segments_shorter(
            self,
            overflow_items: list[tuple[Segment, int]],
            source_lang: str,
            target_lang: str,
            style: str = "light_hinglish",
            context_segments: list[Segment] | None = None,
        ) -> list[TranslationResult]:
            self.tighten_calls.append([(s.id, max_ak) for s, max_ak in overflow_items])
            return [
                TranslationResult(
                    segment_id=s.id,
                    target_text="बिल्कुल सही टाइम।",
                    acting=ActingDirection(emotion="tense"),
                )
                for s, _ in overflow_items
            ]

    cfg = load_config()
    fake = _VerboseThenTightGemini()
    reg = ProviderRegistry(cfg)
    reg.register_translator(GEMINI_DESCRIPTOR, lambda _c: fake)
    manifest = JobManifest(
        job_id="s5_tight",
        input_video="v.mp4",
        segments=[Segment(id=1, start_ms=0, end_ms=2000, source_text="Right on time.")],
    )
    s5_translate.run_translate(manifest, tmp_path, cfg, registry=reg)
    assert fake.tighten_calls == [[(1, 12)]]
    assert manifest.segments[0].target_text == "बिल्कुल सही टाइम।"
