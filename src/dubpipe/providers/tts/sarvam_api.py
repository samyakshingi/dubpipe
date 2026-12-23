"""Optional opt-in TTSProvider: Sarvam AI Indic TTS plugin (requires allow_external_tts)."""

from __future__ import annotations

import base64
import io
import os
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection
from dubpipe.providers.base import ProviderDescriptor
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key
from dubpipe.providers.tts.clip_utils import write_meta_atomic

# VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
DEFAULT_SARVAM_BASE_URL = "https://api.sarvam.ai"
DEFAULT_SARVAM_MODEL = "bulbul:v2"

SARVAM_TTS_DESCRIPTOR = ProviderDescriptor(
    name="sarvam_api",
    kind="tts",
    is_external=True,
    supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or"),
    license_note=(
        "Sarvam AI API (opt-in; requires allow_external_tts & consent — verify current endpoint)"
    ),
)

_SARVAM_LANG_CODES: dict[str, str] = {
    "hi": "hi-IN",
    "mr": "mr-IN",
    "ta": "ta-IN",
    "te": "te-IN",
    "bn": "bn-IN",
    "gu": "gu-IN",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "pa": "pa-IN",
    "or": "od-IN",
}


def _write_wav_bytes(audio_bytes: bytes, out_wav: Path) -> tuple[int, int]:
    if not audio_bytes:
        raise DubPipeError("Sarvam TTS returned empty audio bytes.")
    data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float64", always_2d=True)
    mono = data.mean(axis=1)
    if mono.size == 0 or not np.all(np.isfinite(mono)):
        raise DubPipeError("Sarvam TTS returned invalid audio samples.")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_wav.with_suffix(out_wav.suffix + ".tmp")
    sf.write(str(tmp), np.clip(mono, -1.0, 1.0), int(sr), subtype="PCM_24", format="WAV")
    os.replace(tmp, out_wav)
    return int(sr), int(round((mono.size / int(sr)) * 1000.0))


class SarvamTTSProvider:
    """Opt-in Sarvam AI REST TTS plugin."""

    descriptor: ProviderDescriptor = SARVAM_TTS_DESCRIPTOR

    def __init__(self, config: AppConfig, *, transport: HttpTransport | None = None) -> None:
        self.config = config
        self.transport: HttpTransport = transport or HttpxTransport()
        self.last_elapsed_sec: float = 0.0
        self.last_model_used: str = config.cloud.sarvam.model or DEFAULT_SARVAM_MODEL

    def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
        del ref_audio, ref_text, workspace_dir
        speaker = (self.config.cloud.sarvam.default_speaker or "anushka").strip().lower()
        return f"sarvam_speaker_{speaker}"

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
        *,
        segment_id: int | None = None,
        cache_hash: str | None = None,
    ) -> int:
        del workspace_dir
        cfg_s = self.config.cloud.sarvam
        api_key = require_env_key(cfg_s.api_key_env, self.descriptor.name)
        lang_code = _SARVAM_LANG_CODES.get(language)
        if not lang_code:
            raise DubPipeError(f"Sarvam TTS does not support language '{language}'.")
        speaker = voice_id.removeprefix("sarvam_speaker_") or cfg_s.default_speaker or "anushka"
        pace = {"slow": 0.92, "normal": 1.0, "fast": 1.08}.get(
            acting.speaking_pace if acting else "normal", 1.0
        )
        base_url = (cfg_s.base_url or DEFAULT_SARVAM_BASE_URL).rstrip("/")
        url = f"{base_url}/text-to-speech"
        headers = {"api-subscription-key": api_key, "Content-Type": "application/json"}
        payload = {
            "inputs": [text.strip()],
            "target_language_code": lang_code,
            "speaker": speaker,
            "model": cfg_s.model or DEFAULT_SARVAM_MODEL,
            "pace": pace,
        }
        t0 = time.perf_counter()
        resp = self.transport.post_json(url, headers, payload, timeout=cfg_s.timeout_sec)
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)
        self.last_model_used = cfg_s.model or DEFAULT_SARVAM_MODEL
        if resp.status_code != 200 or not resp.json_body:
            err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                api_key, "<REDACTED>"
            )
            raise DubPipeError(
                f"Sarvam TTS request failed (HTTP {resp.status_code}): {err_text[:400]}"
            )
        try:
            audios = resp.json_body["audios"]
            audio_bytes = base64.b64decode(str(audios[0]))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise DubPipeError(f"Failed to parse Sarvam TTS audio payload: {exc}") from exc

        sr_i, dur_ms = _write_wav_bytes(audio_bytes, out_wav)
        if segment_id is not None and cache_hash is not None:
            write_meta_atomic(
                out_wav.with_suffix(".meta.json"),
                {
                    "segment_id": segment_id,
                    "cache_hash": cache_hash,
                    "sample_rate": sr_i,
                    "raw_duration_ms": dur_ms,
                },
            )
        return dur_ms
