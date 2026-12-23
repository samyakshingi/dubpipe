"""Translator provider implementations (Gemini primary, NLLB offline, OpenAI opt-in)."""

from dubpipe.providers.translators.gemini_api import GEMINI_DESCRIPTOR, GeminiTranslator
from dubpipe.providers.translators.nllb_local import NLLB_DESCRIPTOR, NLLBLocalTranslator
from dubpipe.providers.translators.openai_api import OPENAI_DESCRIPTOR, OpenAITranslator

__all__ = [
    "GEMINI_DESCRIPTOR",
    "GeminiTranslator",
    "NLLB_DESCRIPTOR",
    "NLLBLocalTranslator",
    "OPENAI_DESCRIPTOR",
    "OpenAITranslator",
]
