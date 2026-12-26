"""Pydantic v2 request and response schemas for the FlowRelay Web Studio REST API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class AuthResponse(BaseModel):
    authenticated: bool
    expires_at: str | None = None
    ist_now: str | None = None


class FeedbackRequest(BaseModel):
    note: str = Field(..., min_length=1, max_length=2000)


class RedubRequest(BaseModel):
    mode: Literal["gemini", "speechify", "full"] = "gemini"
    voice: str | None = None


class CaptionUpdateRequest(BaseModel):
    headline: str | None = Field(default=None, max_length=300)
    caption: str | None = Field(default=None, max_length=5000)
    hashtags: list[str] | None = None
    publish_instagram: bool | None = None
    publish_youtube: bool | None = None


class ApproveRequest(BaseModel):
    publish_instagram: bool | None = None
    publish_youtube: bool | None = None


class DelayRequest(BaseModel):
    hours: int | None = Field(default=2, ge=1, le=720)
    target_publish_time_ist: str | None = None


class KeyResetRequest(BaseModel):
    provider: str | None = None
    model: str | None = None
    alias_or_id: str | None = None


class BrandCreateRequest(BaseModel):
    brand_name: str = Field(..., min_length=1, max_length=120)
    tone_prompt: str | None = Field(default=None, max_length=2000)
    is_active: bool = True
    dub_enabled: bool = True
    dub_config_path: str = "configs/expressive_gemini.yaml"
    dub_target_lang: str = Field(default="hi", max_length=16)
    dub_style: str = Field(default="light_hinglish", max_length=64)
    dub_voice: str = Field(default="auto", max_length=64)
    publish_instagram: bool = True
    publish_youtube: bool = True


class BrandUpdateRequest(BaseModel):
    brand_name: str | None = Field(default=None, min_length=1, max_length=120)
    tone_prompt: str | None = Field(default=None, max_length=2000)
    is_active: bool | None = None
    dub_enabled: bool | None = None
    dub_config_path: str | None = None
    dub_target_lang: str | None = Field(default=None, max_length=16)
    dub_style: str | None = Field(default=None, max_length=64)
    dub_voice: str | None = Field(default=None, max_length=64)
    publish_instagram: bool | None = None
    publish_youtube: bool | None = None


class GenericActionResponse(BaseModel):
    ok: bool = True
    message: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
