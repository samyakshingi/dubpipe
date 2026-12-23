"""Optional opt-in TranslatorProvider: OpenAI-compatible Chat Completions dubbing adapter."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection, Segment
from dubpipe.providers.base import ProviderDescriptor, TranslationResult
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key
from dubpipe.providers.translators.glossary import (
    load_glossary,
    sanitize_target_tts_text,
    validate_target_script,
)
from dubpipe.utils.paths import resolve_project_path

# VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"

OPENAI_DESCRIPTOR = ProviderDescriptor(
    name="openai_api",
    kind="translator",
    is_external=True,
    supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or", "ur"),
    license_note="OpenAI-compatible API (opt-in; requires allow_external_translation & API key)",
)


class _OpenAIDubbingItem(BaseModel):
    segment_id: int
    target_text: str
    emotion: str = "natural"
    delivery_notes: str = ""
    parler_caption: str = ""
    tts_direction: str = ""
    exaggeration: float = Field(default=0.7, ge=0.25, le=1.5)
    cfg_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    speaking_pace: Literal["slow", "normal", "fast"] = "normal"


class _OpenAIDubbingResponse(BaseModel):
    reel_genre_tone: str = "explainer"
    segments: list[_OpenAIDubbingItem]


class OpenAITranslator:
    """Opt-in OpenAI-compatible structured-JSON dubbing translator."""

    descriptor: ProviderDescriptor = OPENAI_DESCRIPTOR

    def __init__(self, config: AppConfig, *, transport: HttpTransport | None = None) -> None:
        self.config = config
        self.transport: HttpTransport = transport or HttpxTransport()
        self.last_elapsed_sec: float = 0.0
        self.last_model_used: str = config.cloud.openai.model or DEFAULT_OPENAI_MODEL

    def _post_and_parse(
        self,
        *,
        requested_segments: list[Segment],
        user_payload: dict[str, Any],
        target_lang: str,
        style: str,
        shorten_mode: bool,
    ) -> list[TranslationResult]:
        cfg_oa = self.config.cloud.openai
        api_key = require_env_key(cfg_oa.api_key_env, self.descriptor.name)
        base_url = (cfg_oa.base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        model = cfg_oa.model or DEFAULT_OPENAI_MODEL
        url = f"{base_url}/chat/completions"
        punct_hint = (
            "Use standard '.', '?', '!' (never Devanagari '।')."
            if target_lang == "ta"
            else "End declarative lines with Devanagari danda '।'."
        )
        mode_note = "Shorten lines strictly to fit target_max_aksharas." if shorten_mode else ""
        system_msg = (
            f"You are an expert Indian dubbing director adapting English reels into natural "
            f"spoken {target_lang} (style={style}). Return strict JSON matching "
            f'{{"reel_genre_tone": str, "segments": [{{"segment_id": int, '
            f'"target_text": str, "emotion": str, "delivery_notes": str, '
            f'"parler_caption": str, "tts_direction": str, "exaggeration": float, '
            f'"cfg_weight": float, "speaking_pace": "slow"|"normal"|"fast"}}]}}. '
            f"Write strictly in native script. {punct_hint} {mode_note}".strip()
        )
        payload = {
            "model": model,
            "temperature": 0.4,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        t0 = time.perf_counter()
        resp = self.transport.post_json(url, headers, payload, timeout=cfg_oa.timeout_sec)
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)
        self.last_model_used = model
        if resp.status_code != 200 or not resp.json_body:
            err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                api_key, "<REDACTED>"
            )
            raise DubPipeError(
                f"OpenAI API request failed (HTTP {resp.status_code}): {err_text[:400]}"
            )
        try:
            raw_content = resp.json_body["choices"][0]["message"]["content"]
            parsed = _OpenAIDubbingResponse.model_validate_json(str(raw_content))
        except (KeyError, IndexError, TypeError, ValidationError) as exc:
            raise DubPipeError(f"Failed to parse OpenAI dubbing response: {exc}") from exc

        expected_ids = [s.id for s in requested_segments]
        seen: dict[int, _OpenAIDubbingItem] = {}
        for item in parsed.segments:
            if item.segment_id in seen:
                raise DubPipeError(f"Duplicate segment_id={item.segment_id} returned by OpenAI.")
            seen[item.segment_id] = item
        if set(expected_ids) != set(seen.keys()):
            raise DubPipeError(
                f"OpenAI segment_id mismatch (expected={expected_ids}, got={list(seen.keys())})."
            )

        rules = load_glossary(
            resolve_project_path(self.config.translation.glossary_dir), target_lang
        )
        results: list[TranslationResult] = []
        for sid in expected_ids:
            item = seen[sid]
            cleaned = sanitize_target_tts_text(item.target_text, rules, target_lang)
            ok, ratio = validate_target_script(cleaned, target_lang)
            if not ok:
                raise DubPipeError(
                    f"OpenAI output for segment {sid} failed script check "
                    f"(lang={target_lang}, ratio={ratio:.2f}): {cleaned!r}"
                )
            results.append(
                TranslationResult(
                    segment_id=sid,
                    target_text=cleaned,
                    acting=ActingDirection(
                        emotion=item.emotion.strip() or "natural",
                        delivery_notes=item.delivery_notes.strip() or None,
                        parler_caption=item.parler_caption.strip() or None,
                        tts_direction=item.tts_direction.strip() or None,
                        exaggeration=max(0.25, min(1.5, float(item.exaggeration))),
                        cfg_weight=max(0.0, min(1.0, float(item.cfg_weight))),
                        speaking_pace=item.speaking_pace,
                    ),
                )
            )
        return results

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
        *,
        context_segments: list[Segment] | None = None,
    ) -> list[TranslationResult]:
        if not segments:
            return []
        del workspace_dir
        ctx = context_segments if context_segments is not None else segments
        payload = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "style": style,
            "story_context_readonly": [
                {"segment_id": s.id, "source_text": s.source_text} for s in ctx
            ],
            "target_segments": [
                {
                    "segment_id": s.id,
                    "slot_ms": s.end_ms - s.start_ms,
                    "source_text": s.source_text,
                }
                for s in segments
            ],
        }
        return self._post_and_parse(
            requested_segments=segments,
            user_payload=payload,
            target_lang=target_lang,
            style=style,
            shorten_mode=False,
        )

    def rewrite_segments_shorter(
        self,
        overflow_items: list[tuple[Segment, int]],
        source_lang: str,
        target_lang: str,
        style: str = "light_hinglish",
        *,
        context_segments: list[Segment] | None = None,
    ) -> list[TranslationResult]:
        if not overflow_items:
            return []
        segs = [s for s, _ in overflow_items]
        ctx = context_segments if context_segments is not None else segs
        payload = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "style": style,
            "story_context_readonly": [
                {"segment_id": s.id, "source_text": s.source_text} for s in ctx
            ],
            "target_segments": [
                {
                    "segment_id": s.id,
                    "source_text": s.source_text,
                    "current_target_text": s.target_text,
                    "target_max_aksharas": max_ak,
                }
                for s, max_ak in overflow_items
            ],
        }
        return self._post_and_parse(
            requested_segments=segs,
            user_payload=payload,
            target_lang=target_lang,
            style=style,
            shorten_mode=True,
        )
