"""Offline unit tests for hybrid direct + NL feedback patching and voice override safety."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dubpipe.api_key_rotator.models import ExecutionResult
from dubpipe.config import load_config
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    VoiceCasting,
    load_manifest,
    save_manifest,
)
from dubpipe.pipeline.feedback_applier import apply_user_feedback
from dubpipe.pipeline.s5_translate import run_translate
from dubpipe.providers.base import ProviderDescriptor, TranslationResult
from dubpipe.providers.cloud_base import HttpResponse
from dubpipe.providers.registry import ProviderRegistry
from dubpipe.utils.paths import get_repo_root


def _make_manifest(job_id: str = "fb_job") -> JobManifest:
    m = JobManifest(
        job_id=job_id,
        input_video="reel.mp4",
        target_lang="hi",
        dubbing_style="light_hinglish",
        voice_casting=VoiceCasting(genre_tone="mystery_suspense", gemini_voice="Fenrir"),
        segments=[
            Segment(id=1, start_ms=0, end_ms=2500, source_text="One.", target_text="पहली लाइन।"),
            Segment(id=2, start_ms=2600, end_ms=5200, source_text="Two.", target_text="दूसरी लाइन।"),
            Segment(
                id=3, start_ms=5300, end_ms=8000, source_text="Three.", target_text="तीसरी लाइन।"
            ),
        ],
    )
    for st in (
        "ingest",
        "separate",
        "transcribe",
        "ref_clip",
        "translate",
        "synthesize",
        "align",
        "mix_remux",
    ):
        m.stage_status[st] = "completed"
    for seg in m.segments:
        seg.status.translation = "completed"
        seg.status.tts = "completed"
        seg.status.alignment = "completed"
        seg.status.quality = "completed"
    return m


class _FakeTransport:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls = 0

    def post_json(
        self, url: str, headers: dict[str, str], body: dict[str, Any], *, timeout: float = 60.0
    ) -> HttpResponse:
        del url, headers, body, timeout
        self.calls += 1
        return HttpResponse(
            status_code=200,
            headers={},
            json_body={
                "candidates": [{"content": {"parts": [{"text": json.dumps(self.payload)}]}}],
                "usageMetadata": {"totalTokenCount": 95},
            },
            raw_bytes=b"{}",
        )


class _FakeRotator:
    def __init__(self, model_name: str = "gemini-3.8-flash") -> None:
        self.model_name = model_name
        self.calls = 0

    def execute(
        self,
        *,
        provider: str,
        model_pool: list[str],
        job_id: str | None,
        fn: Any,
        worker_id: str | None = None,
        checkpoint_cb: Any = None,
    ) -> ExecutionResult:
        del model_pool, job_id, worker_id, checkpoint_cb
        self.calls += 1
        res = fn("FAKE_SECRET", self.model_name, None)
        return ExecutionResult(
            value=res.value,
            provider=provider,
            model_name=self.model_name,
            key_id=1,
            key_alias="GEMINI_API_KEY_1",
            lease_id="l1",
            attempts=1,
            latency_ms=15,
            http_status=200,
            tokens_used=95,
            fallback_model_used=False,
        )


def test_direct_multiline_syntax_zero_llm_and_surgical_stale(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    job_dir = tmp_path / "fb_direct"
    manifest = _make_manifest("fb_direct")
    save_manifest(manifest, job_dir / "manifest.json")
    rot = _FakeRotator()
    tr = _FakeTransport({})

    patch = apply_user_feedback(
        manifest,
        job_dir,
        "2: नया टेक्स्ट.\nvoice: Orus",
        cfg,
        transport=tr,
        rotator=rot,
    )

    assert patch.mode == "direct"
    assert patch.model_used is None
    assert patch.voice_override == "Orus"
    assert tr.calls == 0
    assert rot.calls == 0
    assert patch.stages_invalidated == ["synthesize", "align", "mix_remux"]

    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.voice_casting is not None
    assert reloaded.voice_casting.gemini_voice == "Orus"
    assert reloaded.voice_casting.manual_voice_override is True
    assert reloaded.stage_status["translate"] == "completed"
    assert reloaded.stage_status["synthesize"] == "stale"

    assert reloaded.segments[0].status.tts == "completed"
    assert reloaded.segments[1].target_text == "नया टेक्स्ट।"  # sanitized ASCII '.' -> '।'
    assert reloaded.segments[1].manual_override is True
    assert reloaded.segments[1].status.tts == "stale"
    assert reloaded.segments[2].status.tts == "completed"


def test_excluded_voice_alec_rejected_without_corrupting_manifest(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "compare_speechify.yaml")
    job_dir = tmp_path / "fb_alec"
    manifest = _make_manifest("fb_alec")
    save_manifest(manifest, job_dir / "manifest.json")
    orig_json = (job_dir / "manifest.json").read_text(encoding="utf-8")

    with pytest.raises(DubPipeError, match="alec"):
        apply_user_feedback(manifest, job_dir, "voice: alec", cfg)

    assert (job_dir / "manifest.json").read_text(encoding="utf-8") == orig_json


def test_nl_feedback_applies_only_targeted_segment_via_rotator(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    job_dir = tmp_path / "fb_nl"
    manifest = _make_manifest("fb_nl")
    save_manifest(manifest, job_dir / "manifest.json")

    tr = _FakeTransport(
        {
            "voice_override": None,
            "segment_edits": [
                {
                    "segment_id": 3,
                    "new_target_text": "तीसरी लाइन और डार्क।",
                    "new_emotion": "dread",
                    "new_tts_direction": "Hushed low-chest tension",
                    "new_speaking_pace": "slow",
                }
            ],
            "change_summary": "Made line 3 darker and slower with hushed dread.",
        }
    )
    rot = _FakeRotator(model_name="gemini-3.8-flash")

    patch = apply_user_feedback(
        manifest,
        job_dir,
        "make line 3 darker and punchier",
        cfg,
        transport=tr,
        rotator=rot,
    )

    assert patch.mode == "llm"
    assert patch.model_used == "gemini-3.8-flash"
    assert patch.change_summary == "Made line 3 darker and slower with hushed dread."
    assert tr.calls == 1
    assert rot.calls == 1

    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.segments[0].status.tts == "completed"
    assert reloaded.segments[1].status.tts == "completed"
    assert reloaded.segments[2].status.tts == "stale"
    assert reloaded.segments[2].manual_override is True
    assert reloaded.segments[2].target_text == "तीसरी लाइन और डार्क।"
    assert reloaded.segments[2].acting.emotion == "dread"
    assert reloaded.segments[2].acting.tts_direction == "Hushed low-chest tension"
    assert reloaded.segments[2].acting.speaking_pace == "slow"


def test_offline_blocks_nl_feedback_but_allows_direct_syntax(tmp_path: Path) -> None:
    cfg = load_config(offline=True)
    job_dir = tmp_path / "fb_off"
    manifest = _make_manifest("fb_off")
    save_manifest(manifest, job_dir / "manifest.json")

    with pytest.raises(ExternalAPIBlockedError):
        apply_user_feedback(manifest, job_dir, "make line 2 scarier", cfg)

    patch = apply_user_feedback(manifest, job_dir, "2: नया टेक्स्ट", cfg)
    assert patch.mode == "direct"
    reloaded = load_manifest(job_dir / "manifest.json")
    assert reloaded.segments[1].target_text == "नया टेक्स्ट"
    assert reloaded.segments[1].status.tts == "stale"


def test_stage5_preserves_manual_voice_override(tmp_path: Path) -> None:
    cfg = load_config(get_repo_root() / "configs" / "expressive_gemini.yaml")
    manifest = JobManifest(
        job_id="pin_s5",
        input_video="reel.mp4",
        voice_casting=VoiceCasting(
            gemini_voice="Orus", manual_voice_override=True, reason="pinned"
        ),
        segments=[Segment(id=1, start_ms=0, end_ms=2500, source_text="Hello.")],
    )

    desc = ProviderDescriptor(
        name="gemini_api",
        kind="translator",
        is_external=True,
        supported_langs=("hi",),
        license_note="test",
    )

    class _FakeTr:
        descriptor = desc
        last_model_used = "gemini-3.8-flash"
        models_used = ["gemini-3.8-flash"]
        model_fallback_reasons: list[str] = []
        last_voice_casting = VoiceCasting(
            genre_tone="what_if_explainer",
            gemini_voice="Fenrir",
            speechify_voice="aamir",
            reason="auto",
        )

        def reset_usage_tracking(self) -> None:
            return None

        def translate_segments(
            self, segments: list[Segment], *_args: Any, **_kwargs: Any
        ) -> list[TranslationResult]:
            return [TranslationResult(segment_id=segments[0].id, target_text="नमस्ते।")]

    reg = ProviderRegistry(cfg)
    reg.register_translator(desc, lambda _c: _FakeTr())

    out = run_translate(manifest, tmp_path, cfg, registry=reg)
    assert out.voice_casting is not None
    assert out.voice_casting.gemini_voice == "Orus"
    assert out.voice_casting.manual_voice_override is True
    assert out.voice_casting.genre_tone == "what_if_explainer"
    assert out.voice_casting.speechify_voice == "aamir"
