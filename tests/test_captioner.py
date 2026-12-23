"""Offline unit tests for social caption generation and CLI exit-75 pause contract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dubpipe.api_key_rotator.models import ExecutionResult
from dubpipe.cli import EXIT_PAUSED_NO_KEYS, app
from dubpipe.config import load_config
from dubpipe.exceptions import AllKeysExhaustedError, ExternalAPIBlockedError
from dubpipe.models.manifest import (
    JobManifest,
    Segment,
    VideoMeta,
    VoiceCasting,
    save_manifest,
)
from dubpipe.models.social import SocialCaption
from dubpipe.pipeline.captioner import generate_social_caption
from dubpipe.providers.cloud_base import HttpResponse

runner = CliRunner()


def _make_manifest(job_id: str = "cap_job") -> JobManifest:
    m = JobManifest(
        job_id=job_id,
        input_video="reel.mp4",
        target_lang="hi",
        dubbing_style="light_hinglish",
        video_meta=VideoMeta(duration_ms=42000),
        voice_casting=VoiceCasting(genre_tone="mystery_suspense", gemini_voice="Fenrir"),
        segments=[
            Segment(
                id=1,
                start_ms=0,
                end_ms=3000,
                source_text="The train stopped at midnight.",
                target_text="आधी रात को ट्रेन अचानक रुक गई।",
            ),
            Segment(
                id=2,
                start_ms=3200,
                end_ms=6500,
                source_text="No one was on the platform.",
                target_text="पूरे प्लेटफॉर्म पे कोई नहीं था।",
            ),
        ],
    )
    m.stage_status["translate"] = "completed"
    return m


class _FakeTransport:
    def __init__(self, payload: dict[str, Any], secret_guard: str) -> None:
        self.payload = payload
        self.secret_guard = secret_guard
        self.captured_headers: dict[str, str] = {}
        self.captured_body: dict[str, Any] = {}

    def post_json(
        self, url: str, headers: dict[str, str], body: dict[str, Any], *, timeout: float = 60.0
    ) -> HttpResponse:
        del url, timeout
        self.captured_headers = dict(headers)
        self.captured_body = dict(body)
        return HttpResponse(
            status_code=200,
            headers={},
            json_body={
                "candidates": [{"content": {"parts": [{"text": json.dumps(self.payload)}]}}],
                "usageMetadata": {"totalTokenCount": 120},
            },
            raw_bytes=b"{}",
        )


class _FakeRotator:
    def __init__(self, model_name: str = "gemini-3.8-flash", *, exhaust: bool = False) -> None:
        self.model_name = model_name
        self.exhaust = exhaust
        self.calls: list[tuple[str, list[str], str | None]] = []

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
        del worker_id, checkpoint_cb
        self.calls.append((provider, list(model_pool), job_id))
        if self.exhaust:
            raise AllKeysExhaustedError(
                "All keys exhausted",
                provider=provider,
                model_pool=model_pool,
                earliest_recovery="2026-12-23T08:00:00+00:00",
                last_key_id=2,
            )
        call_res = fn("FAKE_API_KEY_SECRET_XYZ", self.model_name, None)
        return ExecutionResult(
            value=call_res.value,
            provider=provider,
            model_name=self.model_name,
            key_id=1,
            key_alias="GEMINI_API_KEY_1",
            lease_id="lease_1",
            attempts=1,
            latency_ms=42,
            http_status=call_res.http_status,
            tokens_used=call_res.tokens_used,
            fallback_model_used=False,
        )


def test_generate_social_caption_validates_normalizes_and_saves(tmp_path: Path) -> None:
    cfg = load_config()
    manifest = _make_manifest()
    job_dir = tmp_path / "cap_job"
    fake_json = {
        "headline": "Midnight Metro Twist You Didn't Expect",
        "caption": "आधी रात को ट्रेन रुकी और प्लेटफॉर्म खाली था...\nपार्ट टू के लिए फॉलो करो!",
        "hashtags": [
            "HindiHorror",
            "#hindistor ies",
            "#hindihorror",  # duplicate case-insensitive
            "   ",
            "ReelsIndia",
            "MysteryReel",
        ],
        "virality_score": 8.4,
        "confidence_score": 0.91,
    }
    transport = _FakeTransport(fake_json, "FAKE_API_KEY_SECRET_XYZ")
    rotator = _FakeRotator(model_name="gemini-3.8-flash")

    result = generate_social_caption(
        manifest,
        job_dir,
        cfg,
        brand_tone="Dark cinematic Hinglish storytelling",
        max_hashtags=3,
        transport=transport,
        rotator=rotator,
    )

    assert isinstance(result, SocialCaption)
    assert result.job_id == "cap_job"
    assert result.model_used == "gemini-3.8-flash"
    assert result.hashtags == ["#HindiHorror", "#hindistories", "#ReelsIndia"]
    assert result.full_caption_text.endswith("#HindiHorror #hindistories #ReelsIndia")
    assert len(rotator.calls) == 1
    assert rotator.calls[0][0] == "gemini"
    assert rotator.calls[0][1][0] == "gemini-3.8-flash"

    prompt_text = transport.captured_body["contents"][0]["parts"][0]["text"]
    assert "आधी रात को ट्रेन अचानक रुक गई।" in prompt_text
    assert "Dark cinematic Hinglish storytelling" in prompt_text
    assert "FAKE_API_KEY_SECRET_XYZ" not in prompt_text

    saved_path = job_dir / "social_caption.json"
    assert saved_path.is_file()
    raw_saved = saved_path.read_text(encoding="utf-8")
    assert "FAKE_API_KEY_SECRET_XYZ" not in raw_saved
    reloaded = SocialCaption.model_validate_json(raw_saved)
    assert reloaded.headline == result.headline


def test_caption_cli_exits_75_json_on_exhausted_rotator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_root = tmp_path / "workspaces"
    job_dir = ws_root / "cap_pause"
    save_manifest(_make_manifest("cap_pause"), job_dir / "manifest.json")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        f"execution:\n  workspaces_dir: {ws_root.as_posix()}\n  allow_external_translation: true\n",
        encoding="utf-8",
    )

    def _raise_exhausted(*_args: Any, **_kwargs: Any) -> SocialCaption:
        raise AllKeysExhaustedError(
            "Daily quota exhausted across all Gemini keys",
            provider="gemini",
            model_pool=["gemini-3.8-flash", "gemini-3.5-flash"],
            earliest_recovery="2026-12-23T08:00:00+00:00",
            last_key_id=3,
        )

    monkeypatch.setattr("dubpipe.cli.generate_social_caption", _raise_exhausted)

    res = runner.invoke(app, ["caption", "cap_pause", "--config", str(cfg_path), "--json"])
    assert res.exit_code == EXIT_PAUSED_NO_KEYS == 75
    payload = json.loads(res.stdout)
    assert payload["status"] == "paused_no_keys"
    assert payload["job_id"] == "cap_pause"
    assert payload["next_retry_at"] == "2026-12-23T08:00:00+00:00"
    assert not (job_dir / "social_caption.json").exists()


def test_caption_blocked_under_offline_mode(tmp_path: Path) -> None:
    cfg = load_config(offline=True)
    manifest = _make_manifest("cap_off")
    with pytest.raises(ExternalAPIBlockedError):
        generate_social_caption(manifest, tmp_path / "cap_off", cfg)
