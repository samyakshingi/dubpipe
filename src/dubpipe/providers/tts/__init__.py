"""TTS provider implementations (Indic Parler local + opt-in cloud TTS plugins)."""

from dubpipe.providers.tts.cartesia_api import CARTESIA_TTS_DESCRIPTOR, CartesiaTTSProvider
from dubpipe.providers.tts.elevenlabs_api import (
    ELEVENLABS_TTS_DESCRIPTOR,
    ElevenLabsTTSProvider,
)
from dubpipe.providers.tts.gemini_tts_api import (
    GEMINI_TTS_DESCRIPTOR,
    GeminiTTSProvider,
)
from dubpipe.providers.tts.indic_parler_local import (
    INDIC_PARLER_DESCRIPTOR,
    IndicParlerLocalTTS,
)
from dubpipe.providers.tts.sarvam_api import SARVAM_TTS_DESCRIPTOR, SarvamTTSProvider
from dubpipe.providers.tts.speechify_api import (
    SPEECHIFY_TTS_DESCRIPTOR,
    SpeechifyTTSProvider,
)

__all__ = [
    "CARTESIA_TTS_DESCRIPTOR",
    "CartesiaTTSProvider",
    "ELEVENLABS_TTS_DESCRIPTOR",
    "ElevenLabsTTSProvider",
    "GEMINI_TTS_DESCRIPTOR",
    "GeminiTTSProvider",
    "INDIC_PARLER_DESCRIPTOR",
    "IndicParlerLocalTTS",
    "SARVAM_TTS_DESCRIPTOR",
    "SarvamTTSProvider",
    "SPEECHIFY_TTS_DESCRIPTOR",
    "SpeechifyTTSProvider",
]
