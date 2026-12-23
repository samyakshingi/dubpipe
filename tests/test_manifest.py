"""Tests for JobManifest v2.1, ActingDirection bounds, atomic persistence, and segment edits."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dubpipe.exceptions import ManifestError
from dubpipe.models.manifest import (
    ActingDirection,
    JobManifest,
    Segment,
    load_manifest,
    mark_segment_edited,
    save_manifest,
)


def _sample_manifest() -> JobManifest:
    return JobManifest(
        job_id="job_001",
        input_video="input.mp4",
        segments=[
            Segment(
                id=1,
                start_ms=0,
                end_ms=3200,
                source_text="Hello world.",
                target_text="नमस्ते दुनिया।",
                acting=ActingDirection(
                    emotion="suspenseful",
                    parler_caption="Aman speaking with suspense.",
                    exaggeration=0.72,
                    cfg_weight=0.0,
                    speaking_pace="normal",
                ),
            ),
            Segment(
                id=2,
                start_ms=3300,
                end_ms=6000,
                source_text="It moved closer.",
                target_text="वो और पास आ गया।",
            ),
        ],
    )


def test_manifest_atomic_roundtrip(tmp_path: Path) -> None:
    manifest = _sample_manifest()
    manifest_path = tmp_path / "manifest.json"
    save_manifest(manifest, manifest_path)

    assert manifest_path.is_file()
    assert not manifest_path.with_suffix(".json.tmp").exists()

    loaded = load_manifest(manifest_path)
    assert loaded.schema_version == "2.1"
    assert loaded.dubbing_style == "light_hinglish"
    assert loaded.segments[0].acting.emotion == "suspenseful"
    assert loaded.segments[0].acting.exaggeration == 0.72
    assert loaded.segments[0].acting.cfg_weight == 0.0
    assert loaded.segments[1].rewrite_attempts == 0


def test_acting_direction_bounds() -> None:
    with pytest.raises(ValidationError):
        ActingDirection(exaggeration=0.1)
    with pytest.raises(ValidationError):
        ActingDirection(exaggeration=1.8)
    with pytest.raises(ValidationError):
        ActingDirection(cfg_weight=-0.1)
    with pytest.raises(ValidationError):
        ActingDirection(cfg_weight=1.2)


def test_segment_rejects_invalid_bounds() -> None:
    with pytest.raises(ValidationError):
        Segment(id=1, start_ms=1000, end_ms=1000, source_text="bad")
    with pytest.raises(ValidationError):
        Segment(id=1, start_ms=2000, end_ms=1500, source_text="bad")


def test_mark_segment_edited_only_stales_target_segment() -> None:
    manifest = _sample_manifest()
    for seg in manifest.segments:
        seg.status.translation = "completed"
        seg.status.tts = "completed"
        seg.status.alignment = "completed"
        seg.status.quality = "completed"

    mark_segment_edited(manifest, 1, "सुनो दुनिया।")

    seg1, seg2 = manifest.segments
    assert seg1.target_text == "सुनो दुनिया।"
    assert seg1.status.translation == "completed"
    assert seg1.status.tts == "stale"
    assert seg1.status.alignment == "stale"
    assert seg1.status.quality == "stale"

    assert seg2.status.translation == "completed"
    assert seg2.status.tts == "completed"
    assert seg2.status.alignment == "completed"
    assert seg2.status.quality == "completed"

    with pytest.raises(ManifestError):
        mark_segment_edited(manifest, 99, "missing")
