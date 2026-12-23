"""Social caption generator routed through DubPipe's shared Gemini api_key_rotator."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from dubpipe.api_key_rotator.models import CallSuccess, KeyLease, ProviderCallError
from dubpipe.api_key_rotator.rotator import CyclicKeyRotator
from dubpipe.config import AppConfig
from dubpipe.exceptions import (
    AllKeysExhaustedError,
    DubPipeError,
    ExternalAPIBlockedError,
    NonRetryablePayloadError,
)
from dubpipe.models.manifest import JobManifest
from dubpipe.models.social import SocialCaption
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key


class _GeminiCaptionPayload(BaseModel):
    headline: str
    caption: str
    hashtags: list[str] = Field(default_factory=list)
    virality_score: float = Field(ge=0.0, le=10.0)
    confidence_score: float = Field(ge=0.0, le=1.0)


def _effective_gemini_model_pool(config: AppConfig) -> list[str]:
    primary = config.translation.gemini_model
    pool = list(config.rotator.gemini_model_pool)
    if not pool:
        return [primary]
    if primary not in pool:
        return [primary, *pool]
    return pool


def _resolve_gemini_rotator(
    config: AppConfig,
    *,
    injected_transport: bool,
    rotator: CyclicKeyRotator | None,
) -> CyclicKeyRotator | None:
    if rotator is not None:
        return rotator
    if injected_transport or not config.rotator.enabled:
        return None
    return CyclicKeyRotator.from_config(config, sync_providers=("gemini",))


def run_gemini_structured_json(
    *,
    config: AppConfig,
    system_prompt: str,
    user_payload: dict[str, Any],
    response_schema: dict[str, Any],
    job_id: str | None = None,
    temperature: float = 0.4,
    transport: HttpTransport | None = None,
    rotator: CyclicKeyRotator | None = None,
) -> tuple[str, str]:
    """Execute one structured-JSON Gemini call via the shared CyclicKeyRotator.

    Returns ``(raw_json_text, model_used)``. Never duplicates rotator state or leaks secrets.
    """
    active_transport: HttpTransport = transport or HttpxTransport(
        max_retries=0, raise_on_network_error=True
    )
    model_pool = _effective_gemini_model_pool(config)
    timeout_sec = float(min(75, config.execution.worker_timeout_sec))

    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [
            {"role": "user", "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}]}
        ],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "responseJsonSchema": response_schema,
        },
    }

    def _send_once(api_key: str, model_name: str, _lease: KeyLease | None) -> CallSuccess:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        )
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        resp = active_transport.post_json(url, headers, payload, timeout=timeout_sec)
        if resp.status_code != 200 or not resp.json_body:
            err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                api_key, "<REDACTED>"
            )
            raise ProviderCallError(
                f"Gemini API request failed (HTTP {resp.status_code}): {err_text[:400]}",
                status_code=resp.status_code,
                headers=resp.headers,
                body_text=err_text,
            )
        cands = resp.json_body.get("candidates")
        cand0 = cands[0] if isinstance(cands, list) and cands else {}
        content = cand0.get("content") if isinstance(cand0, dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        txt = parts[0].get("text") if isinstance(parts, list) and parts else None
        if not isinstance(txt, str) or not txt.strip():
            finish = cand0.get("finishReason") if isinstance(cand0, dict) else None
            raise ProviderCallError(
                f"Gemini returned empty/no-text candidate (finishReason={finish!r})",
                status_code=503,
                headers=resp.headers,
                body_text=f"finishReason={finish}",
            )
        usage = resp.json_body.get("usageMetadata") or {}
        tokens_used = int(usage.get("totalTokenCount") or 0) if isinstance(usage, dict) else 0
        return CallSuccess(value=txt, http_status=resp.status_code, tokens_used=tokens_used)

    active_rotator = _resolve_gemini_rotator(
        config, injected_transport=transport is not None, rotator=rotator
    )
    if active_rotator is not None:
        try:
            exec_res = active_rotator.execute(
                provider="gemini",
                model_pool=model_pool,
                job_id=job_id,
                fn=_send_once,
            )
        except (AllKeysExhaustedError, NonRetryablePayloadError):
            raise
        return str(exec_res.value), exec_res.model_name

    env_var = config.translation.gemini_api_key_env
    api_key = require_env_key(env_var, "gemini_api")
    primary_model = model_pool[0]
    try:
        call_res = _send_once(api_key, primary_model, None)
    except ProviderCallError as exc:
        raise DubPipeError(str(exc)) from None
    return str(call_res.value), primary_model


def _normalize_hashtags(raw_tags: list[str], max_hashtags: int) -> list[str]:
    if max_hashtags <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        cleaned = re.sub(r"\s+", "", str(tag).strip()).lstrip("#")
        cleaned = re.sub(r"[^\w\u0900-\u097F\u0B80-\u0BFF]", "", cleaned)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(f"#{cleaned}")
        if len(out) >= max_hashtags:
            break
    return out


def _save_social_caption_atomic(caption: SocialCaption, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(caption.model_dump_json(indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, out_path)
    return out_path


def _build_caption_system_prompt(target_lang: str, max_hashtags: int) -> str:
    return (
        "You are an expert Indian Instagram Reels social-media strategist writing "
        "scroll-stopping captions tailored to the actual dubbed script "
        f"(target_lang={target_lang}).\n"
        "RULES:\n"
        "1. Output strictly valid JSON matching the requested schema.\n"
        "2. `headline`: punchy 4-10 word reel title/hook grounded in the story.\n"
        "3. `caption`: 2-4 crisp short lines in natural Indian Hinglish (or the reel's "
        "target_lang) matching the dubbed script's tone and ending with a natural CTA. "
        "Zero generic clickbait clichés (never say 'Discover amazing new content!').\n"
        f"4. `hashtags`: up to {max_hashtags} high-relevance niche + Indian creator hashtags.\n"
        "5. `virality_score`: honest 0.0-10.0 estimate based on hook strength and twist.\n"
        "6. `confidence_score`: honest 0.0-1.0 confidence score based on script completeness.\n"
        "7. Never invent plot points absent from the dubbed transcript."
    )


def generate_social_caption(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    brand_tone: str | None = None,
    max_hashtags: int = 10,
    *,
    transport: HttpTransport | None = None,
    rotator: CyclicKeyRotator | None = None,
) -> SocialCaption:
    """Generate and atomically save `social_caption.json` from the dubbed transcript."""
    script_lines = [
        f"{seg.id}. {seg.target_text.strip()}"
        for seg in manifest.segments
        if seg.target_text and seg.target_text.strip()
    ]
    if not script_lines:
        raise DubPipeError(
            f"Job '{manifest.job_id}' has no dubbed target_text; complete Stage 5 first."
        )
    if not config.execution.allow_external_translation:
        raise ExternalAPIBlockedError(
            "Social caption generation requires external Gemini access "
            "(execution.allow_external_translation=True)."
        )

    genre_tone = manifest.voice_casting.genre_tone if manifest.voice_casting else None
    user_payload: dict[str, Any] = {
        "job_id": manifest.job_id,
        "target_lang": manifest.target_lang,
        "dubbing_style": manifest.dubbing_style,
        "genre_archetype": genre_tone,
        "duration_ms": manifest.video_meta.duration_ms if manifest.video_meta else None,
        "brand_tone": brand_tone.strip() if brand_tone and brand_tone.strip() else None,
        "max_hashtags": max(0, int(max_hashtags)),
        "dubbed_script": script_lines,
    }

    raw_text, model_used = run_gemini_structured_json(
        config=config,
        system_prompt=_build_caption_system_prompt(manifest.target_lang, max(0, int(max_hashtags))),
        user_payload=user_payload,
        response_schema=_GeminiCaptionPayload.model_json_schema(),
        job_id=manifest.job_id,
        temperature=0.55,
        transport=transport,
        rotator=rotator,
    )

    try:
        parsed = _GeminiCaptionPayload.model_validate_json(raw_text)
    except ValidationError as exc:
        raise DubPipeError(f"Failed to parse Gemini social caption response: {exc}") from exc

    headline = parsed.headline.strip()
    caption_body = parsed.caption.strip()
    if not headline or not caption_body:
        raise DubPipeError("Gemini returned an empty headline or caption.")

    hashtags = _normalize_hashtags(parsed.hashtags, max(0, int(max_hashtags)))
    full_text = f"{caption_body}\n\n{' '.join(hashtags)}" if hashtags else caption_body

    social = SocialCaption(
        job_id=manifest.job_id,
        target_lang=manifest.target_lang,
        headline=headline,
        caption=caption_body,
        hashtags=hashtags,
        full_caption_text=full_text,
        virality_score=round(float(parsed.virality_score), 2),
        confidence_score=round(float(parsed.confidence_score), 3),
        model_used=model_used,
        generated_at_utc=dt.datetime.now(dt.UTC).isoformat(),
    )
    _save_social_caption_atomic(social, job_dir / "social_caption.json")
    return social
