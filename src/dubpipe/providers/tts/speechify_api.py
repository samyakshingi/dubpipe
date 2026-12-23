"""Opt-in Speechify API TTS provider (simba-3.5 with SSML prosody & break tags)."""

from __future__ import annotations

import base64
import html
import io
import os
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
import yaml

from dubpipe.api_key_rotator.models import (
    CallSuccess,
    CheckpointCallback,
    KeyLease,
    ProviderCallError,
)
from dubpipe.api_key_rotator.rotator import CyclicKeyRotator
from dubpipe.config import AppConfig
from dubpipe.exceptions import (
    AllKeysExhaustedError,
    DubPipeError,
    NonRetryablePayloadError,
)
from dubpipe.models.manifest import ActingDirection
from dubpipe.providers.base import ProviderDescriptor, TTSSegmentRequest, TTSSegmentResult
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key
from dubpipe.providers.tts.clip_utils import compute_tts_cache_hash, write_meta_atomic
from dubpipe.utils.paths import resolve_project_path

SPEECHIFY_TTS_DESCRIPTOR = ProviderDescriptor(
    name="speechify_api",
    kind="tts",
    is_external=True,
    supported_langs=("hi", "en", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "ur"),
    license_note="Speechify Developer API (simba-3.5; cloning requires paid plan + live consent)",
)

_LOCALE_MAP: dict[str, str] = {
    "hi": "hi-IN",
    "mr": "mr-IN",
    "ta": "ta-IN",
    "te": "te-IN",
    "bn": "bn-IN",
    "gu": "gu-IN",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "pa": "pa-IN",
    "ur": "ur-IN",
    "en": "en-IN",
}

_SPEECHIFY_VERSION = "2026-09-13"


def apply_tts_pronunciation_fixes(text: str, fixes: dict[str, str] | None) -> str:
    """Replace whole-word English terms known to mispronounce in Hindi cloud TTS."""
    if not fixes:
        return text
    out = text
    for src, dst in fixes.items():
        if src and dst:
            out = re.sub(rf"\b{re.escape(src)}\b", dst, out)
    return out


def _load_pronunciation_fixes(config: AppConfig, language: str) -> dict[str, str]:
    path = resolve_project_path(config.translation.glossary_dir) / f"{language}.yaml"
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        fixes = raw.get("tts_pronunciation_fixes") or {}
        return {str(k): str(v) for k, v in fixes.items()} if isinstance(fixes, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def build_speechify_ssml(text: str, acting: ActingDirection | None = None) -> str:
    """Wrap spoken text in simba-3.5-supported SSML (<prosody> and <break> only)."""
    cleaned = text.strip().replace("—", ", ")
    escaped = html.escape(cleaned, quote=False)
    escaped = escaped.replace("...", '<break time="220ms"/>')

    if acting is None:
        return f"<speak>{escaped}</speak>"

    pace = acting.speaking_pace
    rate_pct = {"slow": -7, "normal": 0, "fast": 7}.get(pace, 0)
    pitch_pct = 0
    volume = "medium"

    blob = f"{acting.emotion} {acting.tts_direction or ''} {acting.delivery_notes or ''}".lower()
    if any(k in blob for k in ("horror", "dread", "chilling", "terrified", "creepy", "hushed")):
        pitch_pct = -4
        rate_pct -= 3
        volume = "soft"
    elif any(k in blob for k in ("fear", "tense", "uneasy", "anxious", "suspense")):
        pitch_pct = -2
    elif any(k in blob for k in ("panic", "urgent", "shock", "desperate", "excited", "burst")):
        pitch_pct = 3
        rate_pct += 4
        volume = "loud"
    elif any(k in blob for k in ("deadpan", "ironic", "sarcastic", "dry")):
        pitch_pct = -2
    elif any(k in blob for k in ("warm", "relieved", "casual")):
        pitch_pct = 1

    rate_pct = max(-18, min(18, rate_pct))
    pitch_pct = max(-8, min(8, pitch_pct))
    attrs = [f'rate="{rate_pct:+d}%"', f'pitch="{pitch_pct:+d}%"']
    if volume != "medium":
        attrs.append(f'volume="{volume}"')
    return f"<speak><prosody {' '.join(attrs)}>{escaped}</prosody></speak>"


def _decode_speechify_audio(audio_bytes: bytes, out_wav: Path) -> tuple[int, int]:
    if not audio_bytes:
        raise DubPipeError("Speechify API returned empty audio bytes.")
    data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float64", always_2d=True)
    mono = data.mean(axis=1)
    sr_i = int(sr)
    if mono.size == 0 or not np.all(np.isfinite(mono)):
        raise DubPipeError("Speechify API returned invalid audio samples.")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_wav.with_suffix(out_wav.suffix + ".tmp")
    sf.write(str(tmp_wav), np.clip(mono, -1.0, 1.0), sr_i, subtype="PCM_24", format="WAV")
    os.replace(tmp_wav, out_wav)
    return sr_i, int(round((mono.size / sr_i) * 1000.0))


class SpeechifyTTSProvider:
    """Cloud TTS backed by Speechify REST API (/v1/audio/speech, simba-3.5)."""

    descriptor: ProviderDescriptor = SPEECHIFY_TTS_DESCRIPTOR

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: HttpTransport | None = None,
        rotator: CyclicKeyRotator | None = None,
    ) -> None:
        self.config = config
        self._injected_transport = transport is not None
        self.transport: HttpTransport = transport or HttpxTransport(
            max_retries=0, raise_on_network_error=True
        )
        self._rotator = rotator
        self.last_elapsed_sec: float = 0.0
        self.last_model_used: str = config.tts.speechify_model
        self.last_key_alias: str | None = None
        self._voice_override: str | None = None

    def set_voice_override(self, voice_id: str | None) -> None:
        self._voice_override = voice_id.strip() if voice_id and voice_id.strip() else None

    def _resolve_rotator(self) -> CyclicKeyRotator | None:
        if self._rotator is not None:
            return self._rotator
        if self._injected_transport or not self.config.rotator.enabled:
            return None
        self._rotator = CyclicKeyRotator.from_config(self.config, sync_providers=("speechify",))
        return self._rotator

    def prepare_voice(
        self,
        ref_audio: Path,
        ref_text: str | None,
        workspace_dir: Path,
    ) -> str:
        """Return deterministic preset voice ID (no voice cloning on free tier)."""
        del ref_audio, ref_text, workspace_dir
        voice = (self._voice_override or self.config.tts.speechify_voice).strip().lower() or "aadi"
        return f"speechify_preset_{voice}"

    def _call_speechify(
        self,
        ssml_input: str,
        language: str,
        out_wav: Path,
        *,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> tuple[int, int]:
        voice_id = (self._voice_override or self.config.tts.speechify_voice).strip() or "aadi"
        locale = _LOCALE_MAP.get(language, "hi-IN")
        url = "https://api.speechify.ai/v1/audio/speech"
        timeout_sec = float(min(180, self.config.execution.worker_timeout_sec))

        def _send_once(api_key: str, model_name: str, _lease: KeyLease | None) -> CallSuccess:
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Speechify-Version": _SPEECHIFY_VERSION,
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": model_name,
                "voice_id": voice_id,
                "audio_format": "wav",
                "language": locale,
                "input": ssml_input,
            }
            resp = self.transport.post_json(url, headers, payload, timeout=timeout_sec)
            if resp.status_code != 200 or not resp.json_body:
                err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                    api_key, "<REDACTED>"
                )
                raise ProviderCallError(
                    f"Speechify TTS request failed (HTTP {resp.status_code}): {err_text[:400]}",
                    status_code=resp.status_code,
                    headers=resp.headers,
                    body_text=err_text,
                )
            chars = int(resp.json_body.get("billable_characters_count") or len(ssml_input))
            return CallSuccess(value=resp, http_status=resp.status_code, tokens_used=chars)

        rotator = self._resolve_rotator()
        t0 = time.perf_counter()
        if rotator is not None:
            try:
                exec_res = rotator.execute(
                    provider="speechify",
                    model_pool=[self.config.tts.speechify_model],
                    job_id=job_id,
                    fn=_send_once,
                    checkpoint_cb=checkpoint_cb,
                )
            except (AllKeysExhaustedError, NonRetryablePayloadError):
                raise
            resp = exec_res.value
            self.last_model_used = exec_res.model_name
            self.last_key_alias = exec_res.key_alias
        else:
            api_key = require_env_key("SPEECHIFY_API_KEY", self.descriptor.name)
            try:
                resp = _send_once(api_key, self.config.tts.speechify_model, None).value
            except ProviderCallError as exc:
                raise DubPipeError(str(exc)) from None
            self.last_model_used = self.config.tts.speechify_model
            self.last_key_alias = "SPEECHIFY_API_KEY"
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)

        try:
            audio_b64 = str(resp.json_body["audio_data"])
            audio_bytes = base64.b64decode(audio_b64)
        except (KeyError, TypeError, ValueError) as exc:
            raise DubPipeError(f"Failed to parse Speechify audio response: {exc}") from exc

        return _decode_speechify_audio(audio_bytes, out_wav)

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
        *,
        segment_id: int = 1,
        cache_hash: str | None = None,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> int:
        """Synthesize one segment via Speechify API and persist WAV + meta atomically."""
        del workspace_dir
        eff_acting = acting or ActingDirection()
        eff_hash = cache_hash or compute_tts_cache_hash(
            provider_name=self.descriptor.name,
            model_id=self.config.tts.speechify_model,
            voice_id=voice_id,
            language=language,
            target_text=text,
            acting=eff_acting,
        )
        fixes = _load_pronunciation_fixes(self.config, language)
        ssml = build_speechify_ssml(apply_tts_pronunciation_fixes(text, fixes), eff_acting)
        sr_i, dur_ms = self._call_speechify(
            ssml,
            language,
            out_wav,
            job_id=job_id,
            checkpoint_cb=checkpoint_cb,
        )
        write_meta_atomic(
            out_wav.with_suffix(".meta.json"),
            {
                "segment_id": segment_id,
                "cache_hash": eff_hash,
                "sample_rate": sr_i,
                "raw_duration_ms": dur_ms,
                "provider": self.descriptor.name,
                "model_id": self.last_model_used,
                "voice_id": voice_id,
                "key_alias": self.last_key_alias,
                "synthesis_mode": "segment_mode",
            },
        )
        return dur_ms

    def synthesize_batch(
        self,
        requests: list[TTSSegmentRequest],
        voice_id: str,
        language: str,
        workspace_dir: Path,
        *,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> list[TTSSegmentResult]:
        results: list[TTSSegmentResult] = []
        for req in requests:
            out_wav = Path(req.out_wav)
            dur_ms = self.synthesize_segment(
                req.text,
                voice_id,
                language,
                out_wav,
                workspace_dir,
                acting=req.acting,
                segment_id=req.segment_id,
                cache_hash=req.cache_hash,
                job_id=job_id,
                checkpoint_cb=checkpoint_cb,
            )
            results.append(
                TTSSegmentResult(
                    segment_id=req.segment_id,
                    wav_path=str(out_wav),
                    cache_hash=req.cache_hash,
                    sample_rate=24000,
                    raw_duration_ms=dur_ms,
                )
            )
        return results
