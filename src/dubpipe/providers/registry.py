"""Config-driven ProviderRegistry enforcing granular external API guards."""

from __future__ import annotations

from collections.abc import Callable

from dubpipe.config import AppConfig, validate_provider_allowed
from dubpipe.exceptions import DubPipeError
from dubpipe.providers.base import ProviderDescriptor, TranslatorProvider, TTSProvider

TranslatorFactory = Callable[[AppConfig], TranslatorProvider]
TTSFactory = Callable[[AppConfig], TTSProvider]


class ProviderRegistry:
    """Registry that validates external API guards before instantiating any provider."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._translators: dict[str, tuple[ProviderDescriptor, TranslatorFactory]] = {}
        self._tts: dict[str, tuple[ProviderDescriptor, TTSFactory]] = {}

    def register_translator(
        self,
        descriptor: ProviderDescriptor,
        factory: TranslatorFactory,
    ) -> None:
        if descriptor.kind != "translator":
            raise DubPipeError(
                f"Cannot register '{descriptor.name}' (kind='{descriptor.kind}') as translator."
            )
        self._translators[descriptor.name] = (descriptor, factory)

    def register_tts(
        self,
        descriptor: ProviderDescriptor,
        factory: TTSFactory,
    ) -> None:
        if descriptor.kind != "tts":
            raise DubPipeError(
                f"Cannot register '{descriptor.name}' (kind='{descriptor.kind}') as tts."
            )
        self._tts[descriptor.name] = (descriptor, factory)

    def get_translator(self, name: str | None = None) -> TranslatorProvider:
        target = name or self.config.translation.provider
        if target not in self._translators:
            raise DubPipeError(f"Translator provider '{target}' is not registered.")
        descriptor, factory = self._translators[target]
        validate_provider_allowed(descriptor, self.config)
        return factory(self.config)

    def get_tts(self, name: str | None = None) -> TTSProvider:
        target = name or self.config.tts.provider
        if target not in self._tts:
            raise DubPipeError(f"TTS provider '{target}' is not registered.")
        descriptor, factory = self._tts[target]
        validate_provider_allowed(descriptor, self.config)
        return factory(self.config)

    def list_translators(self) -> list[ProviderDescriptor]:
        return [desc for desc, _ in self._translators.values()]

    def list_tts(self) -> list[ProviderDescriptor]:
        return [desc for desc, _ in self._tts.values()]

    def list_providers(self) -> list[ProviderDescriptor]:
        return [*self.list_translators(), *self.list_tts()]


def create_default_registry(config: AppConfig) -> ProviderRegistry:
    """Create a ProviderRegistry populated with built-in local and opt-in cloud providers."""
    from dubpipe.providers.translators import (
        GEMINI_DESCRIPTOR,
        NLLB_DESCRIPTOR,
        OPENAI_DESCRIPTOR,
        GeminiTranslator,
        NLLBLocalTranslator,
        OpenAITranslator,
    )
    from dubpipe.providers.tts import (
        CARTESIA_TTS_DESCRIPTOR,
        ELEVENLABS_TTS_DESCRIPTOR,
        GEMINI_TTS_DESCRIPTOR,
        INDIC_PARLER_DESCRIPTOR,
        SARVAM_TTS_DESCRIPTOR,
        SPEECHIFY_TTS_DESCRIPTOR,
        CartesiaTTSProvider,
        ElevenLabsTTSProvider,
        GeminiTTSProvider,
        IndicParlerLocalTTS,
        SarvamTTSProvider,
        SpeechifyTTSProvider,
    )

    registry = ProviderRegistry(config)
    registry.register_translator(GEMINI_DESCRIPTOR, lambda cfg: GeminiTranslator(cfg))
    registry.register_translator(NLLB_DESCRIPTOR, lambda cfg: NLLBLocalTranslator(cfg))
    registry.register_translator(OPENAI_DESCRIPTOR, lambda cfg: OpenAITranslator(cfg))
    registry.register_tts(INDIC_PARLER_DESCRIPTOR, lambda cfg: IndicParlerLocalTTS(cfg))
    registry.register_tts(GEMINI_TTS_DESCRIPTOR, lambda cfg: GeminiTTSProvider(cfg))
    registry.register_tts(SPEECHIFY_TTS_DESCRIPTOR, lambda cfg: SpeechifyTTSProvider(cfg))
    registry.register_tts(SARVAM_TTS_DESCRIPTOR, lambda cfg: SarvamTTSProvider(cfg))
    registry.register_tts(CARTESIA_TTS_DESCRIPTOR, lambda cfg: CartesiaTTSProvider(cfg))
    registry.register_tts(ELEVENLABS_TTS_DESCRIPTOR, lambda cfg: ElevenLabsTTSProvider(cfg))
    return registry
