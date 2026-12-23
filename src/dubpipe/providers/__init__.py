"""Provider protocols and config-guarded registry."""

from dubpipe.providers.base import (
    ProviderDescriptor,
    TranslationResult,
    TranslatorProvider,
    TTSProvider,
)
from dubpipe.providers.registry import ProviderRegistry

__all__ = [
    "ProviderDescriptor",
    "ProviderRegistry",
    "TTSProvider",
    "TranslationResult",
    "TranslatorProvider",
]
