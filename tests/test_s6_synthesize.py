"""Stage 6 tests: consent guard, batch synthesis, crash recovery, and acting-edit regen."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from typer.testing import CliRunner

from dubpipe.cli import app
from dubpipe.config import load_config
from dubpipe.exceptions import ConsentRequiredError
from dubpipe.models.manifest import (
    ActingDirection,
    JobManifest,
    Segment,
    VoiceRef,
    load_manifest,
    save_manifest,
)
from dubpipe.pipeline import s6_synthesize
from dubpipe.providers.base import TTSSegmentRequest, TTSSegmentResult
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.providers.tts import INDIC_PARLER_DESCRIPTOR
from dubpipe.providers.tts.clip_utils import compute_tts_cache_hash, write_meta_atomic

runner = CliRunner()


def _write_speech_like_wav(path: Path, dur_sec: float = 1.0, sr: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    sig = 0.5 * np.sin(2.0 * np.pi * 220.0 * t)
    sf.write(str(path), sig, sr, subtype="PCM_24")


class _FakeLocalTTS:
    descriptor = INDIC_PARLER_DESCRIPTOR

    def __init__(self) -> None:
        self.dispatched_ids: list[list[int]] = []

    def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
        return "voice_hash_abc"

    def synthesize_batch(
        self,
        requests: list[TTSSegmentRequest],
        voice_id: str,
        language: str,
        workspace_dir: Path,
    ) -> list[TTSSegmentResult]:
        self.dispatched_ids.append([r.segment_id for r in requests])
        results: list[TTSSegmentResult] = []
        for req in requests:
            out_wav = Path(req.out_wav)
            _write_speech_like_wav(out_wav, dur_sec=1.0, sr=24000)
            write_meta_atomic(
                out_wav.with_suffix(".meta.json"),
                {
                    "segment_id": req.segment_id,
                    "cache_hash": req.cache_hash,
                    "sample_rate": 24000,
                    "raw_duration_ms": 1000,
                },
            )
            results.append(
                TTSSegmentResult(
                    segment_id=req.segment_id,
                    wav_path=str(out_wav),
                    cache_hash=req.cache_hash,
                    sample_rate=24000,
                    raw_duration_ms=1000,
                )
            )
        return results

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
    ) -> int:
        raise NotImplementedError


def _make_manifest(job_dir: Path, *, consent: bool = True) -> JobManifest:
    ref_wav = job_dir / "work" / "voice_ref.wav"
    _write_speech_like_wav(ref_wav, dur_sec=2.0)
    manifest = JobManifest(
        job_id=job_dir.name,
        input_video="clip.mp4",
        consent_confirmed=consent,
        voice_ref=VoiceRef(
            selected_path="work/voice_ref.wav",
            selected_transcript="Reference sentence.",
            start_ms=0,
            end_ms=2000,
            duration_ms=2000,
        ),
        segments=[
            Segment(id=1, start_ms=0, end_ms=2000, source_text="One.", target_text="एक लाइन।"),
            Segment(id=2, start_ms=2100, end_ms=4200, source_text="Two.", target_text="दो लाइन।"),
            Segment(
                id=3, start_ms=4300, end_ms=6500, source_text="Three.", target_text="तीन लाइन।"
            ),
        ],
    )
    for seg in manifest.segments:
        seg.status.translation = "completed"
    return manifest


def test_consent_guard_and_registry_allows_local_tts(tmp_path: Path) -> None:
    cfg = load_config()
    assert cfg.execution.allow_external_tts is False
    provider = create_default_registry(cfg).get_tts()
    assert provider.descriptor.name == "indic_parler_local"

    manifest = _make_manifest(tmp_path, consent=False)
    with pytest.raises(ConsentRequiredError):
        s6_synthesize.run_synthesize(manifest, tmp_path, cfg)


def test_full_batch_zero_work_resume_and_crash_recovery(tmp_path: Path) -> None:
    cfg = load_config()
    fake = _FakeLocalTTS()
    reg = ProviderRegistry(cfg)
    reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: fake)

    job_dir = tmp_path / "job_full"
    manifest = _make_manifest(job_dir, consent=True)

    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)
    assert fake.dispatched_ids == [[1, 2, 3]]
    assert all(s.status.tts == "completed" and s.actual_ms is not None for s in manifest.segments)

    # Zero-work second run
    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)
    assert fake.dispatched_ids == [[1, 2, 3]]

    # Crash recovery: seg 1 has valid wav+meta on disk, manifest was still pending for 1-3
    crash_dir = tmp_path / "job_crash"
    crash_manifest = _make_manifest(crash_dir, consent=True)
    seg1_wav = crash_dir / "work" / "segs" / "seg_001_raw.wav"
    _write_speech_like_wav(seg1_wav, dur_sec=1.0)
    h1 = compute_tts_cache_hash(
        provider_name=INDIC_PARLER_DESCRIPTOR.name,
        model_id=cfg.tts.parler_model,
        voice_id="voice_hash_abc",
        language=crash_manifest.target_lang,
        target_text=crash_manifest.segments[0].target_text or "",
        acting=crash_manifest.segments[0].acting,
    )
    write_meta_atomic(
        seg1_wav.with_suffix(".meta.json"),
        {"segment_id": 1, "cache_hash": h1, "sample_rate": 24000, "raw_duration_ms": 1000},
    )
    fake2 = _FakeLocalTTS()
    reg2 = ProviderRegistry(cfg)
    reg2.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: fake2)

    s6_synthesize.run_synthesize(crash_manifest, crash_dir, cfg, registry=reg2)
    assert fake2.dispatched_ids == [[2, 3]]
    assert crash_manifest.segments[0].status.tts == "completed"


def test_edit_segment_acting_regenerates_only_edited_segment(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "job_act"
    cfg = load_config()
    fake = _FakeLocalTTS()
    reg = ProviderRegistry(cfg)
    reg.register_tts(INDIC_PARLER_DESCRIPTOR, lambda _c: fake)

    manifest = _make_manifest(job_dir, consent=True)
    s6_synthesize.run_synthesize(manifest, job_dir, cfg, registry=reg)
    manifest.stage_status["synthesize"] = "completed"
    save_manifest(manifest, job_dir / "manifest.json")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n", encoding="utf-8")

    res = runner.invoke(
        app,
        [
            "edit-segment",
            "job_act",
            "--seg",
            "2",
            "--exaggeration",
            "0.95",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0

    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.stage_status["synthesize"] == "stale"
    assert reloaded.segments[1].acting.exaggeration == 0.95

    s6_synthesize.run_synthesize(reloaded, job_dir, cfg, registry=reg)
    assert fake.dispatched_ids == [[1, 2, 3], [2]]
