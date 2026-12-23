"""Opt-in expressive cloud TTS provider: Gemini TTS (preset studio voices, no voice cloning)."""

from __future__ import annotations

import base64
import io
import os
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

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

GEMINI_TTS_DESCRIPTOR = ProviderDescriptor(
    name="gemini_tts_api",
    kind="tts",
    is_external=True,
    supported_langs=(
        "hi",
        "mr",
        "ta",
        "te",
        "bn",
        "gu",
        "kn",
        "ml",
        "pa",
        "or",
        "ur",
        "en",
    ),
    license_note="Google Gemini TTS API (preset studio voices only — no voice cloning)",
)

_LANG_LABELS: dict[str, str] = {
    "hi": "Hindi/Hinglish",
    "mr": "Marathi",
    "ta": "Tamil",
    "te": "Telugu",
    "bn": "Bengali",
    "gu": "Gujarati",
    "kn": "Kannada",
    "ml": "Malayalam",
    "pa": "Punjabi",
    "or": "Odia",
    "ur": "Urdu",
    "en": "English",
}


def _parse_pcm_rate(mime_type: str | None, default_sr: int = 24000) -> int:
    if not mime_type:
        return default_sr
    match = re.search(r"rate=(\d+)", mime_type, flags=re.IGNORECASE)
    if match:
        val = int(match.group(1))
        if 8000 <= val <= 96000:
            return val
    return default_sr


def _decode_audio_to_wav(
    audio_bytes: bytes,
    mime_type: str | None,
    out_wav: Path,
) -> tuple[int, int]:
    """Decode Gemini PCM16 or WAV audio bytes and write atomic PCM_24 WAV.

    Returns (sample_rate, raw_duration_ms).
    """
    if not audio_bytes:
        raise DubPipeError("Gemini TTS returned empty audio payload.")

    is_riff_wav = audio_bytes[:4] == b"RIFF" or (
        mime_type is not None and "wav" in mime_type.lower()
    )
    if is_riff_wav:
        data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float64", always_2d=True)
        mono = data.mean(axis=1)
        sr_i = int(sr)
    else:
        if len(audio_bytes) % 2 != 0:
            audio_bytes = audio_bytes[:-1]
        if not audio_bytes:
            raise DubPipeError("Gemini TTS returned truncated PCM16 payload.")
        sr_i = _parse_pcm_rate(mime_type, default_sr=24000)
        pcm16 = np.frombuffer(audio_bytes, dtype="<i2").astype(np.float64)
        mono = pcm16 / 32768.0

    if mono.size == 0 or not np.all(np.isfinite(mono)):
        raise DubPipeError("Gemini TTS returned invalid/non-finite audio samples.")

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_wav.with_suffix(out_wav.suffix + ".tmp")
    sf.write(str(tmp_wav), np.clip(mono, -1.0, 1.0), sr_i, subtype="PCM_24", format="WAV")
    os.replace(tmp_wav, out_wav)
    dur_ms = int(round((mono.size / sr_i) * 1000.0))
    return sr_i, dur_ms


def _direction_text(acting: ActingDirection | None) -> str:
    if acting is None:
        return "expressive, natural storytelling"
    parts = [
        (acting.tts_direction or "").strip(),
        (acting.delivery_notes or "").strip(),
        acting.emotion.strip(),
    ]
    for p in parts:
        if p:
            return p
    return "expressive, natural storytelling"


_STUDIO_VOICE_LOCK = (
    "Tone: crisp, youthful Indian male creator in a warm close-mic studio podcast voice "
    "(natural Hinglish accent, conversational storytelling energy, zero hiss)."
)


def _build_segment_prompt(
    text: str,
    acting: ActingDirection | None,
    language: str,
    *,
    model_name: str = "",
) -> str:
    # gemini-3.*-tts rejects systemInstruction and may read prose notes inside contents aloud.
    if model_name.startswith("gemini-3"):
        return text.strip()
    lang_label = _LANG_LABELS.get(language, language)
    direction = _direction_text(acting)
    pace_hint = f" Pace: {acting.speaking_pace}." if acting and acting.speaking_pace else ""
    return (
        f"Speak ONLY the {lang_label} line below ({_STUDIO_VOICE_LOCK} Direction: "
        f"{direction}.{pace_hint}):\n"
        f"{text.strip()}"
    )


def _build_paragraph_prompt(
    requests: list[TTSSegmentRequest],
    language: str,
    *,
    model_name: str = "",
) -> str:
    script_block = "\n\n".join(req.text.strip() for req in requests)
    if model_name.startswith("gemini-3"):
        return script_block
    lang_label = _LANG_LABELS.get(language, language)
    cue_lines = [
        f"{idx}) {_direction_text(req.acting)} ({req.acting.speaking_pace})"
        for idx, req in enumerate(requests, start=1)
    ]
    cues_block = "; ".join(cue_lines)
    return (
        f"Perform ONLY the {len(requests)} {lang_label} paragraphs below as one consistent "
        f"youthful Indian male creator on the same close-mic studio podcast mic, with a clean "
        f"~0.4s silent pause between each paragraph. Do NOT read these notes aloud. "
        f"Notes: {cues_block}.\n\n"
        f"{script_block}"
    )


class GeminiTTSProvider:
    """Cloud expressive TTS backed by Gemini REST generateContent (responseModalities=['AUDIO'])."""

    descriptor: ProviderDescriptor = GEMINI_TTS_DESCRIPTOR

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: HttpTransport | None = None,
        rotator: CyclicKeyRotator | None = None,
        model_pool: list[str] | None = None,
    ) -> None:
        self.config = config
        self._injected_transport = transport is not None
        self.transport: HttpTransport = transport or HttpxTransport(
            max_retries=0, raise_on_network_error=True
        )
        self._rotator = rotator
        self._model_pool = list(model_pool) if model_pool else None
        self.last_elapsed_sec: float = 0.0
        self.last_model_used: str = config.tts.gemini_tts_model
        self.models_used: list[str] = []
        self.model_fallback_reasons: list[str] = []
        self.last_key_alias: str | None = None
        self._voice_override: str | None = None

    def set_voice_override(self, voice_name: str | None) -> None:
        self._voice_override = voice_name.strip() if voice_name and voice_name.strip() else None

    def set_model_pool(self, model_pool: list[str] | None) -> None:
        self._model_pool = list(model_pool) if model_pool else None

    def reset_usage_tracking(self) -> None:
        self.models_used.clear()
        self.model_fallback_reasons.clear()

    def _effective_model_pool(self) -> list[str]:
        if self._model_pool:
            return self._model_pool
        primary = self.config.tts.gemini_tts_model
        pool = list(self.config.rotator.gemini_tts_model_pool)
        if primary not in pool:
            return [primary, *pool]
        return pool

    def _endpoint_url(self, model_name: str | None = None) -> str:
        model = model_name or self.config.tts.gemini_tts_model
        return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def _resolve_rotator(self) -> CyclicKeyRotator | None:
        if self._rotator is not None:
            return self._rotator
        if self._injected_transport or not self.config.rotator.enabled:
            return None
        self._rotator = CyclicKeyRotator.from_config(self.config, sync_providers=("gemini",))
        return self._rotator

    def prepare_voice(
        self,
        ref_audio: Path,
        ref_text: str | None,
        workspace_dir: Path,
    ) -> str:
        """Return deterministic preset voice ID (Gemini TTS uses studio presets, no cloning)."""
        del ref_audio, ref_text, workspace_dir
        voice = (
            self._voice_override or self.config.tts.gemini_tts_voice
        ).strip().lower() or "charon"
        return f"gemini_preset_{voice}"

    def _call_tts_api(
        self,
        prompt_or_builder: str | Any,
        out_wav: Path,
        *,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> tuple[int, int]:
        voice_name = (self._voice_override or self.config.tts.gemini_tts_voice).strip() or "Charon"
        timeout_sec = float(min(180, self.config.execution.worker_timeout_sec))

        def _send_once(api_key: str, model_name: str, _lease: KeyLease | None) -> CallSuccess:
            text_prompt = (
                prompt_or_builder(model_name)
                if callable(prompt_or_builder)
                else str(prompt_or_builder)
            )
            payload: dict[str, Any] = {
                "contents": [{"parts": [{"text": text_prompt}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {
                                "voiceName": voice_name,
                            }
                        }
                    },
                },
            }
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            resp = self.transport.post_json(
                self._endpoint_url(model_name),
                headers,
                payload,
                timeout=timeout_sec,
            )
            if resp.status_code != 200 or not resp.json_body:
                err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                    api_key, "<REDACTED>"
                )
                raise ProviderCallError(
                    f"Gemini TTS API request failed (HTTP {resp.status_code}): {err_text[:400]}",
                    status_code=resp.status_code,
                    headers=resp.headers,
                    body_text=err_text,
                )
            cands = resp.json_body.get("candidates")
            cand0 = cands[0] if isinstance(cands, list) and cands else {}
            content = cand0.get("content") if isinstance(cand0, dict) else None
            parts = content.get("parts") if isinstance(content, dict) else None
            inline = parts[0].get("inlineData") if isinstance(parts, list) and parts else None
            if not isinstance(inline, dict) or not inline.get("data"):
                finish = cand0.get("finishReason") if isinstance(cand0, dict) else None
                fb = resp.json_body.get("promptFeedback")
                raise ProviderCallError(
                    f"Gemini TTS returned empty/no-audio candidate "
                    f"(finishReason={finish!r}, promptFeedback={fb!r})",
                    status_code=503,
                    headers=resp.headers,
                    body_text=f"finishReason={finish}",
                )
            usage = resp.json_body.get("usageMetadata") or {}
            tokens_used = int(usage.get("totalTokenCount") or 0) if isinstance(usage, dict) else 0
            return CallSuccess(value=resp, http_status=resp.status_code, tokens_used=tokens_used)

        rotator = self._resolve_rotator()
        t0 = time.perf_counter()
        if rotator is not None:
            try:
                exec_res = rotator.execute(
                    provider="gemini",
                    model_pool=self._effective_model_pool(),
                    job_id=job_id,
                    fn=_send_once,
                    checkpoint_cb=checkpoint_cb,
                )
            except (AllKeysExhaustedError, NonRetryablePayloadError):
                raise
            resp = exec_res.value
            self.last_model_used = exec_res.model_name
            self.last_key_alias = exec_res.key_alias
            if exec_res.model_name not in self.models_used:
                self.models_used.append(exec_res.model_name)
            if exec_res.fallback_model_used:
                primary = self._effective_model_pool()[0]
                rsn = f"model stepped {primary} -> {exec_res.model_name}"
                if rsn not in self.model_fallback_reasons:
                    self.model_fallback_reasons.append(rsn)
        else:
            env_var = self.config.translation.gemini_api_key_env
            api_key = require_env_key(env_var, self.descriptor.name)
            try:
                resp = _send_once(api_key, self.config.tts.gemini_tts_model, None).value
            except ProviderCallError as exc:
                raise DubPipeError(str(exc)) from None
            self.last_model_used = self.config.tts.gemini_tts_model
            if self.last_model_used not in self.models_used:
                self.models_used.append(self.last_model_used)
            self.last_key_alias = env_var
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)

        try:
            inline = resp.json_body["candidates"][0]["content"]["parts"][0]["inlineData"]
            b64_data = str(inline["data"])
            mime_type = inline.get("mimeType")
            audio_bytes = base64.b64decode(b64_data)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise DubPipeError(f"Failed to parse Gemini TTS audio response: {exc}") from exc

        return _decode_audio_to_wav(audio_bytes, str(mime_type) if mime_type else None, out_wav)

    def synthesize_paragraph(
        self,
        requests: list[TTSSegmentRequest],
        voice_id: str,
        language: str,
        workspace_dir: Path,
        out_wav: Path,
        *,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> int:
        """Synthesize a contiguous scene chunk in one expressive Gemini TTS call."""
        del voice_id, workspace_dir
        if not requests:
            raise DubPipeError("synthesize_paragraph called with empty requests list.")
        _, dur_ms = self._call_tts_api(
            lambda m: _build_paragraph_prompt(requests, language, model_name=m),
            out_wav,
            job_id=job_id,
            checkpoint_cb=checkpoint_cb,
        )
        return dur_ms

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
        """Synthesize one segment via Gemini TTS and write WAV + sidecar meta atomically."""
        del workspace_dir
        eff_acting = acting or ActingDirection()
        eff_hash = cache_hash or compute_tts_cache_hash(
            provider_name=self.descriptor.name,
            model_id=self.config.tts.gemini_tts_model,
            voice_id=voice_id,
            language=language,
            target_text=text,
            acting=eff_acting,
        )
        sr_i, dur_ms = self._call_tts_api(
            lambda m: _build_segment_prompt(text, eff_acting, language, model_name=m),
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
                "model_used": self.last_model_used,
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
        """Synthesize a batch of segments individually (used when segment_mode is active)."""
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
