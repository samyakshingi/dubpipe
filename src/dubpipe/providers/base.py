"""Provider-agnostic Protocols for translation and TTS backends."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from dubpipe.models.manifest import ActingDirection, Segment


@dataclass(frozen=True)
class ProviderDescriptor:
    name: str
    kind: Literal["translator", "tts"]
    is_external: bool
    supported_langs: tuple[str, ...]
    license_note: str


class TranslationResult(BaseModel):
    segment_id: int = Field(ge=1)
    target_text: str
    acting: ActingDirection = Field(default_factory=ActingDirection)


class TTSSegmentRequest(BaseModel):
    segment_id: int = Field(ge=1)
    text: str
    out_wav: str
    cache_hash: str
    acting: ActingDirection = Field(default_factory=ActingDirection)
    global_f0_hz: float | None = None


class TTSSegmentResult(BaseModel):
    segment_id: int = Field(ge=1)
    wav_path: str
    cache_hash: str
    sample_rate: int = Field(gt=0)
    raw_duration_ms: int = Field(ge=0)


@runtime_checkable
class TranslatorProvider(Protocol):
    descriptor: ProviderDescriptor

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
    ) -> list[TranslationResult]: ...


@runtime_checkable
class TTSProvider(Protocol):
    descriptor: ProviderDescriptor

    def prepare_voice(
        self,
        ref_audio: Path,
        ref_text: str | None,
        workspace_dir: Path,
    ) -> str: ...

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
    ) -> int: ...
