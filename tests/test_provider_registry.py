"""Tests for ProviderRegistry enforcing granular external API guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from dubpipe.config import AppConfig, load_config
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError
from dubpipe.models.manifest import ActingDirection, Segment
from dubpipe.providers.base import ProviderDescriptor, TranslationResult
from dubpipe.providers.registry import ProviderRegistry


class _FakeTranslator:
    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
    ) -> list[TranslationResult]:
        return [TranslationResult(segment_id=s.id, target_text=s.source_text) for s in segments]


class _FakeTTS:
    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor

    def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
        return "voice_1"

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
    ) -> int:
        return 1000


def _build_registry(cfg: AppConfig) -> ProviderRegistry:
    reg = ProviderRegistry(cfg)
    cloud_tr = ProviderDescriptor("gemini_api", "translator", True, ("en", "hi"), "API")
    local_tr = ProviderDescriptor("nllb_local", "translator", False, ("en", "hi"), "CC BY-NC 4.0")
    local_tts = ProviderDescriptor("indic_parler_local", "tts", False, ("hi",), "Apache-2.0")
    cloud_tts = ProviderDescriptor("gemini_tts", "tts", True, ("hi",), "API")

    reg.register_translator(cloud_tr, lambda _c: _FakeTranslator(cloud_tr))
    reg.register_translator(local_tr, lambda _c: _FakeTranslator(local_tr))
    reg.register_tts(local_tts, lambda _c: _FakeTTS(local_tts))
    reg.register_tts(cloud_tts, lambda _c: _FakeTTS(cloud_tts))
    return reg


def test_default_allows_external_translator_blocks_external_tts() -> None:
    reg = _build_registry(load_config())
    assert reg.get_translator("gemini_api").descriptor.name == "gemini_api"
    assert reg.get_translator("nllb_local").descriptor.name == "nllb_local"
    assert reg.get_tts("indic_parler_local").descriptor.name == "indic_parler_local"
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts("gemini_tts")


def test_offline_blocks_all_external_providers() -> None:
    reg = _build_registry(load_config(offline=True))
    assert reg.get_translator().descriptor.name == "nllb_local"
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_translator("gemini_api")
    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts("gemini_tts")


def test_factory_not_called_when_blocked() -> None:
    called = False

    def _boom_factory(_c: AppConfig) -> _FakeTTS:
        nonlocal called
        called = True
        return _FakeTTS(cloud_tts)

    reg = ProviderRegistry(load_config())
    cloud_tts = ProviderDescriptor("gemini_tts", "tts", True, ("hi",), "API")
    reg.register_tts(cloud_tts, _boom_factory)

    with pytest.raises(ExternalAPIBlockedError):
        reg.get_tts("gemini_tts")
    assert called is False


def test_unknown_provider_raises() -> None:
    reg = ProviderRegistry(load_config())
    with pytest.raises(DubPipeError):
        reg.get_translator("missing")
    with pytest.raises(DubPipeError):
        reg.get_tts("missing")
