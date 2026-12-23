"""Optional opt-in TTSProvider: Cartesia Sonic multilingual cloning plugin."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection
from dubpipe.providers.base import ProviderDescriptor
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key
from dubpipe.providers.tts.clip_utils import write_meta_atomic

# VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
DEFAULT_CARTESIA_BASE_URL = "https://api.cartesia.ai"
DEFAULT_CARTESIA_MODEL = "sonic-multilingual"
DEFAULT_CARTESIA_VERSION = "2024-06-10"

CARTESIA_TTS_DESCRIPTOR = ProviderDescriptor(
    name="cartesia_api",
    kind="tts",
    is_external=True,
    supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "en"),
    license_note=(
        "Cartesia Sonic API (opt-in; requires allow_external_tts & consent — verify endpoint)"
    ),
)


def _write_wav_bytes(audio_bytes: bytes, out_wav: Path) -> tuple[int, int]:
    if not audio_bytes:
        raise DubPipeError("Cartesia TTS returned empty audio bytes.")
    data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float64", always_2d=True)
    mono = data.mean(axis=1)
    if mono.size == 0 or not np.all(np.isfinite(mono)):
        raise DubPipeError("Cartesia TTS returned invalid audio samples.")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_wav.with_suffix(out_wav.suffix + ".tmp")
    sf.write(str(tmp), np.clip(mono, -1.0, 1.0), int(sr), subtype="PCM_24", format="WAV")
    os.replace(tmp, out_wav)
    return int(sr), int(round((mono.size / int(sr)) * 1000.0))


class CartesiaTTSProvider:
    """Opt-in Cartesia Sonic REST TTS plugin with optional instant voice cloning."""

    descriptor: ProviderDescriptor = CARTESIA_TTS_DESCRIPTOR

    def __init__(self, config: AppConfig, *, transport: HttpTransport | None = None) -> None:
        self.config = config
        self.transport: HttpTransport = transport or HttpxTransport()
        self.last_elapsed_sec: float = 0.0
        self.last_model_used: str = config.cloud.cartesia.model or DEFAULT_CARTESIA_MODEL

    def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str:
        del ref_text, workspace_dir
        cfg_c = self.config.cloud.cartesia
        if cfg_c.default_voice_id.strip():
            return cfg_c.default_voice_id.strip()
        api_key = require_env_key(cfg_c.api_key_env, self.descriptor.name)
        base_url = (cfg_c.base_url or DEFAULT_CARTESIA_BASE_URL).rstrip("/")
        url = f"{base_url}/voices/clone"
        headers = {
            "X-API-Key": api_key,
            "Cartesia-Version": cfg_c.api_version or DEFAULT_CARTESIA_VERSION,
        }
        with open(ref_audio, "rb") as fh:
            resp = self.transport.post_multipart(
                url,
                headers,
                data={"name": f"dubpipe_{ref_audio.stem}"},
                files={"clip": (ref_audio.name, fh, "audio/wav")},
                timeout=cfg_c.timeout_sec,
            )
        if resp.status_code != 200 or not resp.json_body or not resp.json_body.get("id"):
            err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                api_key, "<REDACTED>"
            )
            raise DubPipeError(
                f"Cartesia voice clone failed (HTTP {resp.status_code}): {err_text[:400]}"
            )
        return str(resp.json_body["id"])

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
        cfg_c = self.config.cloud.cartesia
        api_key = require_env_key(cfg_c.api_key_env, self.descriptor.name)
        base_url = (cfg_c.base_url or DEFAULT_CARTESIA_BASE_URL).rstrip("/")
        url = f"{base_url}/tts/bytes"
        headers = {
            "X-API-Key": api_key,
            "Cartesia-Version": cfg_c.api_version or DEFAULT_CARTESIA_VERSION,
            "Content-Type": "application/json",
        }
        voice_obj: dict[str, Any] = {"mode": "id", "id": voice_id}
        if acting is not None:
            voice_obj["__experimental_controls"] = {"speed": acting.speaking_pace}
        payload = {
            "model_id": cfg_c.model or DEFAULT_CARTESIA_MODEL,
            "transcript": text.strip(),
            "language": language,
            "voice": voice_obj,
            "output_format": {
                "container": "wav",
                "encoding": "pcm_s16le",
                "sample_rate": 24000,
            },
        }
        t0 = time.perf_counter()
        resp = self.transport.post_json(url, headers, payload, timeout=cfg_c.timeout_sec)
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)
        self.last_model_used = cfg_c.model or DEFAULT_CARTESIA_MODEL
        if resp.status_code != 200 or not resp.raw_bytes:
            err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                api_key, "<REDACTED>"
            )
            raise DubPipeError(
                f"Cartesia TTS request failed (HTTP {resp.status_code}): {err_text[:400]}"
            )

        sr_i, dur_ms = _write_wav_bytes(resp.raw_bytes, out_wav)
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
