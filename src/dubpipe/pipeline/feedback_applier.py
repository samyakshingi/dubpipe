"""Hybrid feedback applier: zero-cost direct syntax + Gemini natural-language patches."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from dubpipe.api_key_rotator.rotator import CyclicKeyRotator
from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError, ExternalAPIBlockedError
from dubpipe.models.manifest import (
    JobManifest,
    mark_segment_edited,
    save_manifest,
    set_voice_override,
)
from dubpipe.models.social import FeedbackPatch, SegmentEditOp
from dubpipe.pipeline.captioner import run_gemini_structured_json
from dubpipe.providers.cloud_base import HttpTransport
from dubpipe.providers.translators.gemini_api import _load_genre_style_guide_summary
from dubpipe.providers.translators.glossary import load_glossary, sanitize_target_tts_text
from dubpipe.providers.tts.voice_catalog import (
    format_voice_catalog_for_prompt,
    validate_voice_or_raise,
)
from dubpipe.quality.syllable_estimator import estimate_aksharas
from dubpipe.utils.paths import get_manifest_path, resolve_project_path

_VOICE_RE = re.compile(r"^voice\s*:\s*([A-Za-z0-9_-]+)$", re.IGNORECASE)
_SEG_RE = re.compile(r"^(?:seg(?:ment)?\s*)?#?(\d+)\s*[:\-=>]\s*(.+)$", re.IGNORECASE)


class _GeminiFeedbackPayload(BaseModel):
    voice_override: str | None = None
    segment_edits: list[SegmentEditOp] = Field(default_factory=list)
    change_summary: str


def _parse_direct_feedback(
    note: str,
    manifest: JobManifest,
    config: AppConfig,
) -> tuple[str | None, list[SegmentEditOp]] | None:
    """Parse note deterministically ONLY if every non-empty line matches direct syntax."""
    lines = [ln.strip() for ln in note.strip().splitlines() if ln.strip()]
    if not lines:
        return None

    parsed_voice: str | None = None
    raw_seg_edits: list[tuple[int, str]] = []
    for line in lines:
        vm = _VOICE_RE.match(line)
        if vm:
            parsed_voice = vm.group(1).strip()
            continue
        sm = _SEG_RE.match(line)
        if sm:
            seg_id = int(sm.group(1))
            new_text = sm.group(2).strip()
            if not new_text:
                return None
            raw_seg_edits.append((seg_id, new_text))
            continue
        return None

    canonical_voice: str | None = None
    if parsed_voice is not None:
        canonical_voice = validate_voice_or_raise(config.tts.provider, parsed_voice)

    valid_ids = {seg.id for seg in manifest.segments}
    glossary_dir = resolve_project_path(config.translation.glossary_dir)
    rules = load_glossary(glossary_dir, manifest.target_lang)

    merged: dict[int, SegmentEditOp] = {}
    for seg_id, raw_text in raw_seg_edits:
        if seg_id not in valid_ids:
            raise DubPipeError(
                f"Segment id={seg_id} not found in job '{manifest.job_id}' "
                f"(valid IDs: {sorted(valid_ids)})."
            )
        cleaned = sanitize_target_tts_text(raw_text, rules, manifest.target_lang)
        if not cleaned:
            raise DubPipeError(f"Edited text for segment {seg_id} is empty after sanitization.")
        merged[seg_id] = SegmentEditOp(segment_id=seg_id, new_target_text=cleaned)

    return canonical_voice, list(merged.values())


def _build_feedback_system_prompt(target_lang: str) -> str:
    genre_guide = _load_genre_style_guide_summary()
    voice_catalog = format_voice_catalog_for_prompt()
    return (
        "You are a senior DubPipe dubbing director interpreting a human reviewer's feedback "
        f"into surgical manifest edits (target_lang={target_lang}).\n"
        "RULES:\n"
        "1. Return strictly valid JSON matching the requested schema.\n"
        "2. Edit ONLY the specific segment(s) requested by the user; leave untouched lines out.\n"
        "3. When rewriting `new_target_text`, preserve native script ONLY (Devanagari for hi/mr, "
        "Tamil script for ta — ZERO raw Latin letters), fit naturally inside `slot_ms`, and keep "
        "story beats crisp and conversational.\n"
        "4. Only set `voice_override` if the user explicitly asked to change the narrator voice, "
        "and pick strictly from the approved catalog below (NEVER pick excluded voices like "
        "alec).\n"
        "5. Provide a concise 1-sentence `change_summary` suitable for Telegram confirmation.\n"
        f"{genre_guide}{voice_catalog}"
    )


def _interpret_nl_feedback(
    note: str,
    manifest: JobManifest,
    config: AppConfig,
    *,
    transport: HttpTransport | None,
    rotator: CyclicKeyRotator | None,
) -> tuple[str | None, list[SegmentEditOp], str, str]:
    if not config.execution.allow_external_translation:
        raise ExternalAPIBlockedError(
            "Natural-language feedback requires external Gemini access "
            "(execution.allow_external_translation=True). Use direct 'N: <new text>' or "
            "'voice: <name>' syntax offline."
        )

    current_voice = None
    if manifest.voice_casting is not None:
        current_voice = (
            manifest.voice_casting.gemini_voice
            if config.tts.provider == "gemini_tts_api"
            else manifest.voice_casting.speechify_voice
        )

    user_payload: dict[str, Any] = {
        "job_id": manifest.job_id,
        "target_lang": manifest.target_lang,
        "dubbing_style": manifest.dubbing_style,
        "active_tts_provider": config.tts.provider,
        "current_voice": current_voice,
        "user_feedback": note.strip(),
        "segments": [
            {
                "id": seg.id,
                "slot_ms": seg.end_ms - seg.start_ms,
                "source_text": seg.source_text,
                "target_text": seg.target_text,
                "estimated_aksharas": seg.estimated_aksharas,
                "emotion": seg.acting.emotion,
                "tts_direction": seg.acting.tts_direction,
                "speaking_pace": seg.acting.speaking_pace,
            }
            for seg in manifest.segments
        ],
    }

    raw_text, model_used = run_gemini_structured_json(
        config=config,
        system_prompt=_build_feedback_system_prompt(manifest.target_lang),
        user_payload=user_payload,
        response_schema=_GeminiFeedbackPayload.model_json_schema(),
        job_id=manifest.job_id,
        temperature=0.25,
        transport=transport,
        rotator=rotator,
    )

    try:
        parsed = _GeminiFeedbackPayload.model_validate_json(raw_text)
    except ValidationError as exc:
        raise DubPipeError(f"Failed to parse Gemini feedback patch: {exc}") from exc

    canonical_voice: str | None = None
    if parsed.voice_override is not None and parsed.voice_override.strip():
        canonical_voice = validate_voice_or_raise(config.tts.provider, parsed.voice_override)

    valid_ids = {seg.id for seg in manifest.segments}
    glossary_dir = resolve_project_path(config.translation.glossary_dir)
    rules = load_glossary(glossary_dir, manifest.target_lang)

    sanitized_edits: list[SegmentEditOp] = []
    for op in parsed.segment_edits:
        if op.segment_id not in valid_ids:
            raise DubPipeError(
                f"Feedback patch referenced unknown segment_id={op.segment_id} "
                f"(valid IDs: {sorted(valid_ids)})."
            )
        new_text: str | None = None
        if op.new_target_text is not None:
            cleaned = sanitize_target_tts_text(op.new_target_text, rules, manifest.target_lang)
            if not cleaned:
                raise DubPipeError(
                    f"Feedback patch produced empty text for segment {op.segment_id}."
                )
            new_text = cleaned
        if (
            new_text is None
            and op.new_emotion is None
            and op.new_tts_direction is None
            and op.new_speaking_pace is None
        ):
            continue
        sanitized_edits.append(
            SegmentEditOp(
                segment_id=op.segment_id,
                new_target_text=new_text,
                new_emotion=op.new_emotion.strip() if op.new_emotion else None,
                new_tts_direction=op.new_tts_direction.strip() if op.new_tts_direction else None,
                new_speaking_pace=op.new_speaking_pace,
            )
        )

    if canonical_voice is None and not sanitized_edits:
        raise DubPipeError(
            "Feedback produced no actionable edits; please specify line number or desired change."
        )

    summary = parsed.change_summary.strip() or _format_direct_summary(
        canonical_voice, sanitized_edits
    )
    return canonical_voice, sanitized_edits, summary, model_used


def _format_direct_summary(voice_override: str | None, edits: list[SegmentEditOp]) -> str:
    parts: list[str] = []
    if voice_override is not None:
        parts.append(f"pinned voice to {voice_override}")
    if edits:
        ids = ", ".join(str(op.segment_id) for op in edits)
        parts.append(f"updated segment(s) [{ids}]")
    return "; ".join(parts) if parts else "no changes"


def apply_user_feedback(
    manifest: JobManifest,
    job_dir: Path,
    note: str,
    config: AppConfig,
    *,
    transport: HttpTransport | None = None,
    rotator: CyclicKeyRotator | None = None,
) -> FeedbackPatch:
    """Parse direct or natural-language feedback, apply surgical stale marks, save atomically."""
    if not note or not note.strip():
        raise DubPipeError("Feedback note cannot be empty.")
    if not manifest.segments:
        raise DubPipeError(f"Job '{manifest.job_id}' has no segments to edit.")

    direct = _parse_direct_feedback(note, manifest, config)
    mode: str
    model_used: str | None
    if direct is not None:
        voice_override, segment_edits = direct
        if voice_override is None and not segment_edits:
            raise DubPipeError("Feedback note produced no actionable edits.")
        mode = "direct"
        model_used = None
        summary = _format_direct_summary(voice_override, segment_edits)
    else:
        voice_override, segment_edits, summary, model_used = _interpret_nl_feedback(
            note,
            manifest,
            config,
            transport=transport,
            rotator=rotator,
        )
        mode = "llm"

    before_status = dict(manifest.stage_status)
    if voice_override is not None:
        set_voice_override(manifest, voice_override, config.tts.provider)
    for op in segment_edits:
        est_ak = (
            estimate_aksharas(op.new_target_text, manifest.target_lang)
            if op.new_target_text is not None
            else None
        )
        mark_segment_edited(
            manifest,
            op.segment_id,
            op.new_target_text,
            emotion=op.new_emotion,
            tts_direction=op.new_tts_direction,
            speaking_pace=op.new_speaking_pace,
            estimated_aksharas=est_ak,
        )

    stages_invalidated = [
        stage
        for stage in ("synthesize", "align", "mix_remux")
        if manifest.stage_status.get(stage) == "stale"
        and before_status.get(stage) != manifest.stage_status.get(stage)
    ]
    save_manifest(manifest, get_manifest_path(job_dir))

    return FeedbackPatch(
        mode=mode,  # type: ignore[arg-type]
        voice_override=voice_override,
        segment_edits=segment_edits,
        change_summary=summary,
        stages_invalidated=stages_invalidated,
        model_used=model_used,
    )
