"""Pydantic v2 schemas for social captions, feedback patches, and JSON inspection."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SocialCaption(BaseModel):
    """Structured social-media caption payload persisted to social_caption.json."""

    job_id: str
    target_lang: str
    headline: str
    caption: str
    hashtags: list[str] = Field(default_factory=list)
    full_caption_text: str
    virality_score: float = Field(ge=0.0, le=10.0)
    confidence_score: float = Field(ge=0.0, le=1.0)
    model_used: str
    generated_at_utc: str


class SegmentEditOp(BaseModel):
    """Single surgical edit operation applied to one dubbed segment."""

    segment_id: int = Field(ge=1)
    new_target_text: str | None = None
    new_emotion: str | None = None
    new_tts_direction: str | None = None
    new_speaking_pace: Literal["slow", "normal", "fast"] | None = None


class FeedbackPatch(BaseModel):
    """Result of parsing and applying direct or natural-language user feedback."""

    mode: Literal["direct", "llm"]
    voice_override: str | None = None
    segment_edits: list[SegmentEditOp] = Field(default_factory=list)
    change_summary: str
    stages_invalidated: list[str] = Field(default_factory=list)
    model_used: str | None = None


class InspectSummary(BaseModel):
    """Stable machine-readable job summary emitted by `dubpipe inspect --json`."""

    job_id: str
    schema_version: str
    target_lang: str
    input_video: str
    output_video: str
    output_exists: bool
    stage_status: dict[str, str]
    is_paused_no_keys: bool
    pause_state: dict[str, Any] | None = None
    voice_used: str | None = None
    genre_archetype: str | None = None
    models_used: dict[str, str] = Field(default_factory=dict)
    qc_passed: bool | None = None
    qc_warning_count: int = 0
    qc_warnings: list[str] = Field(default_factory=list)
    social_caption_path: str | None = None
    segment_count: int = 0
    segments: list[dict[str, Any]] = Field(default_factory=list)
