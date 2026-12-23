"""Stage 6 handler: consent-gated TTS with paragraph mode, checkpointing, and pause/fallback."""

from __future__ import annotations

import inspect
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.api_key_rotator.db import RotatorDB
from dubpipe.config import AppConfig
from dubpipe.exceptions import (
    AllKeysExhaustedError,
    ConsentRequiredError,
    DubPipeError,
    ExternalAPIBlockedError,
    NonRetryablePayloadError,
)
from dubpipe.models.manifest import (
    JobManifest,
    PauseState,
    Segment,
    StageTelemetry,
    save_manifest,
)
from dubpipe.pipeline.paragraph_chunker import build_paragraph_chunks, split_paragraph_wav
from dubpipe.providers.base import TTSProvider, TTSSegmentRequest
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.providers.tts.clip_utils import (
    compute_tts_cache_hash,
    postprocess_and_validate_clip,
    read_meta,
    write_meta_atomic,
)
from dubpipe.providers.tts.voice_catalog import resolve_tts_voice
from dubpipe.utils.paths import get_manifest_path, resolve_project_path

logger = logging.getLogger(__name__)


class _UniformModelStepdownError(Exception):
    """Internal signal raised when Stage 6 detects a mid-reel TTS model change."""

    def __init__(
        self,
        *,
        expected_model: str,
        stepped_down_model: str,
        next_retry_at: str | None = None,
    ) -> None:
        self.expected_model = expected_model
        self.stepped_down_model = stepped_down_model
        self.next_retry_at = next_retry_at
        super().__init__(
            f"uniform_model_stepdown_blocked: expected '{expected_model}', "
            f"got '{stepped_down_model}'"
        )


def _lookup_primary_recovery(
    provider: TTSProvider,
    config: AppConfig,
    expected_model: str,
) -> str | None:
    rot_provider = "gemini" if "gemini" in provider.descriptor.name else provider.descriptor.name
    rot = getattr(provider, "_rotator", None)
    try:
        if rot is not None and hasattr(rot, "db"):
            return rot.db.get_earliest_recovery(rot_provider, [expected_model])
        if config.rotator.enabled:
            db_path = resolve_project_path(config.rotator.db_path)
            if db_path.is_file():
                return RotatorDB(db_path).get_earliest_recovery(rot_provider, [expected_model])
    except Exception:
        return None
    return None


def _ensure_meta_model_used(meta_path: Path, actual_model: str) -> None:
    meta = read_meta(meta_path)
    if meta is not None and not meta.get("model_used"):
        meta["model_used"] = actual_model
        write_meta_atomic(meta_path, meta)


def _detect_existing_model_used(manifest: JobManifest, segs_dir: Path) -> str | None:
    for seg in manifest.segments:
        if seg.status.tts != "completed":
            continue
        _, meta_path = _segment_paths(segs_dir, seg.id)
        meta = read_meta(meta_path)
        if meta and isinstance(meta.get("model_used"), str) and meta["model_used"].strip():
            return meta["model_used"].strip()
    return None


def _unlink_quietly(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def _active_tts_model_id(config: AppConfig, provider_name: str) -> str:
    if provider_name == "indic_parler_local":
        return config.tts.parler_model
    if provider_name == "gemini_tts_api":
        return config.tts.gemini_tts_model
    if provider_name == "speechify_api":
        return config.tts.speechify_model
    if provider_name == "indicf5_local":
        return config.tts.indicf5_model
    return provider_name


def _segment_paths(segs_dir: Path, seg_id: int) -> tuple[Path, Path]:
    wav_path = segs_dir / f"seg_{seg_id:03d}_raw.wav"
    meta_path = segs_dir / f"seg_{seg_id:03d}_raw.meta.json"
    return wav_path, meta_path


def _collect_pending_and_recover(
    manifest: JobManifest,
    *,
    provider_name: str,
    model_id: str,
    voice_id: str,
    segs_dir: Path,
    config: AppConfig,
    global_f0_hz: float | None,
    force_all: bool = False,
) -> tuple[list[TTSSegmentRequest], dict[int, str], int]:
    """Scan cache hashes, recover valid clips, and return pending TTS requests."""
    pending_requests: list[TTSSegmentRequest] = []
    expected_hashes: dict[int, str] = {}
    recovered_count = 0

    for seg in manifest.segments:
        target_text = (seg.target_text or "").strip()
        if not target_text:
            raise DubPipeError(f"Segment {seg.id} has empty target_text.")
        cache_hash = compute_tts_cache_hash(
            provider_name=provider_name,
            model_id=model_id,
            voice_id=voice_id,
            language=manifest.target_lang,
            target_text=target_text,
            acting=seg.acting,
        )
        expected_hashes[seg.id] = cache_hash
        wav_path, meta_path = _segment_paths(segs_dir, seg.id)
        meta = read_meta(meta_path)

        if (
            not force_all
            and wav_path.is_file()
            and wav_path.stat().st_size > 0
            and meta is not None
            and meta.get("cache_hash") == cache_hash
        ):
            if seg.status.tts != "completed" or seg.actual_ms is None:
                if "actual_ms" not in meta or "internal_silence_ratio" not in meta:
                    meta = postprocess_and_validate_clip(
                        wav_path,
                        meta_path,
                        trim_silence_db=config.tts.trim_silence_db,
                        max_internal_silence_ms=config.tts.max_internal_silence_ms,
                        pad_silence_ms=config.tts.pad_silence_ms,
                        target_peak_dbfs=config.tts.target_peak_dbfs,
                        max_clip_duration_sec=config.tts.max_clip_duration_sec,
                    )
                seg.tts_wav = f"work/segs/{wav_path.name}"
                seg.actual_ms = int(meta["actual_ms"])
                seg.status.tts = "completed"
                recovered_count += 1
            continue

        pending_requests.append(
            TTSSegmentRequest(
                segment_id=seg.id,
                text=target_text,
                out_wav=str(wav_path.resolve()),
                cache_hash=cache_hash,
                acting=seg.acting,
                global_f0_hz=global_f0_hz,
            )
        )

    return pending_requests, expected_hashes, recovered_count


def _filter_kwargs(fn: Callable[..., object], candidates: dict[str, object]) -> dict[str, object]:
    sig = inspect.signature(fn)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return candidates
    return {k: v for k, v in candidates.items() if k in sig.parameters}


def _call_synthesize_segment(
    provider: TTSProvider,
    req: TTSSegmentRequest,
    voice_id: str,
    language: str,
    job_dir: Path,
    *,
    job_id: str,
    checkpoint_cb: Callable[[Exception, int | None, str | None], None] | None,
) -> None:
    kwargs = _filter_kwargs(
        provider.synthesize_segment,
        {
            "acting": req.acting,
            "segment_id": req.segment_id,
            "cache_hash": req.cache_hash,
            "job_id": job_id,
            "checkpoint_cb": checkpoint_cb,
        },
    )
    provider.synthesize_segment(
        req.text,
        voice_id,
        language,
        Path(req.out_wav),
        job_dir,
        **kwargs,
    )


def _finalize_clip(
    seg: Segment,
    wav_path: Path,
    meta_path: Path,
    config: AppConfig,
) -> None:
    updated_meta = postprocess_and_validate_clip(
        wav_path,
        meta_path,
        trim_silence_db=config.tts.trim_silence_db,
        max_internal_silence_ms=config.tts.max_internal_silence_ms,
        pad_silence_ms=config.tts.pad_silence_ms,
        target_peak_dbfs=config.tts.target_peak_dbfs,
        max_clip_duration_sec=config.tts.max_clip_duration_sec,
    )
    seg.tts_wav = f"work/segs/{wav_path.name}"
    seg.actual_ms = int(updated_meta["actual_ms"])
    seg.status.tts = "completed"
    if seg.status.alignment == "completed":
        seg.status.alignment = "stale"
    if seg.status.quality == "completed":
        seg.status.quality = "stale"


def _synthesize_paragraph_mode(
    provider: TTSProvider,
    pending_requests: list[TTSSegmentRequest],
    manifest: JobManifest,
    seg_by_id: dict[int, Segment],
    *,
    ordered_segment_ids: list[int],
    voice_id: str,
    model_id: str,
    language: str,
    job_dir: Path,
    segs_dir: Path,
    config: AppConfig,
    checkpoint_cb: Callable[[Exception, int | None, str | None], None] | None,
    expected_model: str | None = None,
) -> list[str]:
    """Synthesize contiguous scene chunks, checkpoint after each chunk, and slice via DP."""
    chunks_dir = segs_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunks = build_paragraph_chunks(
        pending_requests,
        seg_by_id,
        ordered_segment_ids=ordered_segment_ids,
        max_segments=config.tts.paragraph_max_segments,
        max_gap_ms=config.tts.paragraph_max_gap_ms,
        max_slot_sec=config.tts.paragraph_max_slot_sec,
    )
    logger.info(
        "Stage 6 paragraph_mode: grouped %d pending segments into %d scene chunks via %s.",
        len(pending_requests),
        len(chunks),
        provider.descriptor.name,
    )

    manifest_path = get_manifest_path(job_dir)
    chunk_fallbacks: list[str] = []
    active_expected_model = expected_model

    def _check_seam(actual_model: str, cleanup_paths: list[Path]) -> None:
        nonlocal active_expected_model
        if not config.tts.require_uniform_model:
            if active_expected_model is None:
                active_expected_model = actual_model
            return
        if active_expected_model is None:
            active_expected_model = actual_model
            return
        if actual_model != active_expected_model:
            for p in cleanup_paths:
                _unlink_quietly(p)
            next_retry = _lookup_primary_recovery(provider, config, active_expected_model)
            raise _UniformModelStepdownError(
                expected_model=active_expected_model,
                stepped_down_model=actual_model,
                next_retry_at=next_retry,
            )

    for chunk in chunks:
        if len(chunk.requests) == 1:
            req = chunk.requests[0]
            _call_synthesize_segment(
                provider,
                req,
                voice_id,
                language,
                job_dir,
                job_id=manifest.job_id,
                checkpoint_cb=checkpoint_cb,
            )
            wp, mp = _segment_paths(segs_dir, req.segment_id)
            actual_model = str(getattr(provider, "last_model_used", None) or model_id)
            _check_seam(actual_model, [wp, mp])
            if wp.is_file() and mp.is_file():
                _ensure_meta_model_used(mp, actual_model)
                _finalize_clip(seg_by_id[req.segment_id], wp, mp, config)
                save_manifest(manifest, manifest_path)
            continue

        chunk_wav = chunks_dir / f"chunk_{chunk.chunk_id:03d}.wav"
        para_fn = provider.synthesize_paragraph  # type: ignore[attr-defined]
        para_kwargs = _filter_kwargs(
            para_fn,
            {"job_id": manifest.job_id, "checkpoint_cb": checkpoint_cb},
        )
        para_fn(
            chunk.requests,
            voice_id,
            language,
            job_dir,
            chunk_wav,
            **para_kwargs,
        )
        actual_chunk_model = str(getattr(provider, "last_model_used", None) or model_id)
        _check_seam(actual_chunk_model, [chunk_wav])

        sliced = split_paragraph_wav(chunk_wav, chunk.segments, language)
        if sliced is None:
            seg_ids = [r.segment_id for r in chunk.requests]
            reason = (
                f"chunk {chunk.chunk_id} (segments {seg_ids}) lacked clean pause valleys "
                "or failed speech-rate check; fell back to segment_mode"
            )
            logger.warning("Stage 6: %s", reason)
            chunk_fallbacks.append(reason)
            for req in chunk.requests:
                _call_synthesize_segment(
                    provider,
                    req,
                    voice_id,
                    language,
                    job_dir,
                    job_id=manifest.job_id,
                    checkpoint_cb=checkpoint_cb,
                )
                wp, mp = _segment_paths(segs_dir, req.segment_id)
                actual_model = str(getattr(provider, "last_model_used", None) or model_id)
                _check_seam(actual_model, [wp, mp])
                if wp.is_file() and mp.is_file():
                    _ensure_meta_model_used(mp, actual_model)
                    _finalize_clip(seg_by_id[req.segment_id], wp, mp, config)
                    save_manifest(manifest, manifest_path)
            continue

        arrays, sr_i = sliced
        for req, slc in zip(chunk.requests, arrays, strict=True):
            out_wav = Path(req.out_wav)
            meta_path = out_wav.with_suffix(".meta.json")
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            tmp_wav = out_wav.with_suffix(out_wav.suffix + ".tmp")
            sf.write(str(tmp_wav), np.clip(slc, -1.0, 1.0), sr_i, subtype="PCM_24", format="WAV")
            os.replace(tmp_wav, out_wav)
            dur_ms = int(round((slc.size / sr_i) * 1000.0))
            write_meta_atomic(
                meta_path,
                {
                    "segment_id": req.segment_id,
                    "cache_hash": req.cache_hash,
                    "sample_rate": sr_i,
                    "raw_duration_ms": dur_ms,
                    "provider": provider.descriptor.name,
                    "model_id": actual_chunk_model,
                    "model_used": actual_chunk_model,
                    "voice_id": voice_id,
                    "chunk_id": chunk.chunk_id,
                    "synthesis_mode": "paragraph_mode",
                },
            )
            _finalize_clip(seg_by_id[req.segment_id], out_wav, meta_path, config)
        save_manifest(manifest, manifest_path)
    return chunk_fallbacks


def _execute_provider(
    provider: TTSProvider,
    pending_requests: list[TTSSegmentRequest],
    manifest: JobManifest,
    seg_by_id: dict[int, Segment],
    *,
    ordered_segment_ids: list[int],
    voice_id: str,
    model_id: str,
    language: str,
    job_dir: Path,
    segs_dir: Path,
    config: AppConfig,
    checkpoint_cb: Callable[[Exception, int | None, str | None], None] | None,
    expected_model: str | None = None,
) -> list[str]:
    """Dispatch pending synthesis in paragraph_mode (when supported) or batch/segment mode."""
    if not pending_requests:
        return []
    if (
        config.tts.synthesis_strategy == "paragraph_mode"
        and hasattr(provider, "synthesize_paragraph")
        and len(pending_requests) >= 2
    ):
        return _synthesize_paragraph_mode(
            provider,
            pending_requests,
            manifest,
            seg_by_id,
            ordered_segment_ids=ordered_segment_ids,
            voice_id=voice_id,
            model_id=model_id,
            language=language,
            job_dir=job_dir,
            segs_dir=segs_dir,
            config=config,
            checkpoint_cb=checkpoint_cb,
            expected_model=expected_model,
        )

    if hasattr(provider, "synthesize_batch") and not (
        config.tts.require_uniform_model and provider.descriptor.is_external
    ):
        batch_fn = provider.synthesize_batch  # type: ignore[attr-defined]
        batch_kwargs = _filter_kwargs(
            batch_fn,
            {
                "voice_id": voice_id,
                "language": language,
                "workspace_dir": job_dir,
                "job_id": manifest.job_id,
                "checkpoint_cb": checkpoint_cb,
            },
        )
        batch_fn(pending_requests, **batch_kwargs)
    else:
        manifest_path = get_manifest_path(job_dir)
        active_expected_model = expected_model
        for req in pending_requests:
            _call_synthesize_segment(
                provider,
                req,
                voice_id,
                language,
                job_dir,
                job_id=manifest.job_id,
                checkpoint_cb=checkpoint_cb,
            )
            wp, mp = _segment_paths(segs_dir, req.segment_id)
            actual_model = str(getattr(provider, "last_model_used", None) or model_id)
            if config.tts.require_uniform_model:
                if active_expected_model is None:
                    active_expected_model = actual_model
                elif actual_model != active_expected_model:
                    _unlink_quietly(wp)
                    _unlink_quietly(mp)
                    next_retry = _lookup_primary_recovery(provider, config, active_expected_model)
                    raise _UniformModelStepdownError(
                        expected_model=active_expected_model,
                        stepped_down_model=actual_model,
                        next_retry_at=next_retry,
                    )
            if wp.is_file() and mp.is_file():
                _ensure_meta_model_used(mp, actual_model)
                _finalize_clip(seg_by_id[req.segment_id], wp, mp, config)
                save_manifest(manifest, manifest_path)
    return []


def _save_paused_state(
    manifest: JobManifest,
    job_dir: Path,
    exc: Exception,
    last_key_id: int | None,
    earliest_iso: str | None,
    *,
    reason_override: str | None = None,
    extra_context: dict[str, object] | None = None,
) -> None:
    completed_ids = [s.id for s in manifest.segments if s.status.tts == "completed"]
    pending_ids = [s.id for s in manifest.segments if s.status.tts != "completed"]
    ctx: dict[str, object] = {
        "completed_segment_ids": completed_ids,
        "pending_segment_ids": pending_ids,
    }
    if extra_context:
        ctx.update(extra_context)
    manifest.stage_status["synthesize"] = "paused_no_keys"
    manifest.pause_state = PauseState(
        paused_stage="synthesize",
        next_retry_at=earliest_iso,
        last_key_id=last_key_id,
        reason=(reason_override or str(exc))[:500],
        context_json=json.dumps(ctx),
    )
    save_manifest(manifest, get_manifest_path(job_dir))


def run_synthesize(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    *,
    registry: ProviderRegistry | None = None,
) -> JobManifest:
    """Synthesize pending segments via guarded TTS provider with pause-or-fallback policy."""
    t0 = time.perf_counter()

    if config.tts.require_consent_flag and not manifest.consent_confirmed:
        raise ConsentRequiredError(
            "Voice synthesis/cloning requires explicit consent. "
            "Re-run with --confirm-consent or set manifest.consent_confirmed=true."
        )

    if not manifest.segments:
        raise DubPipeError("Stage 6 requires translated segments from Stage 5.")

    untranslated = [s.id for s in manifest.segments if s.status.translation != "completed"]
    if untranslated:
        raise DubPipeError(f"Stage 6 requires all segments translated; pending IDs: {untranslated}")

    if manifest.voice_ref is None or not manifest.voice_ref.selected_path:
        raise DubPipeError("Stage 6 requires manifest.voice_ref.selected_path from Stage 4.")

    ref_audio = (job_dir / manifest.voice_ref.selected_path).resolve()
    if not ref_audio.is_file():
        raise DubPipeError(f"Reference voice clip not found: '{ref_audio}'")

    active_registry = registry or create_default_registry(config)
    provider = active_registry.get_tts()
    if manifest.target_lang not in provider.descriptor.supported_langs:
        compatible = [
            d.name for d in active_registry.list_tts() if manifest.target_lang in d.supported_langs
        ]
        raise DubPipeError(
            f"TTS provider '{provider.descriptor.name}' does not support target language "
            f"'{manifest.target_lang}'. Compatible registered providers: "
            f"{compatible or ['none']}."
        )
    if hasattr(provider, "reset_usage_tracking"):
        provider.reset_usage_tracking()  # type: ignore[attr-defined]

    f0_vals = [
        s.prosody.f0_median_hz
        for s in manifest.segments
        if s.prosody is not None and s.prosody.f0_median_hz is not None
    ]
    global_f0_hz = float(np.median(f0_vals)) if f0_vals else None

    segs_dir = job_dir / "work" / "segs"
    segs_dir.mkdir(parents=True, exist_ok=True)
    seg_by_id = {s.id: s for s in manifest.segments}
    ordered_ids = [s.id for s in manifest.segments]

    def _checkpoint_cb(exc: Exception, last_key_id: int | None, earliest_iso: str | None) -> None:
        _save_paused_state(manifest, job_dir, exc, last_key_id, earliest_iso)

    fallback_reasons: list[str] = []
    switched_provider = False
    batch_error: Exception | None = None
    voice_id = ""
    model_id = _active_tts_model_id(config, provider.descriptor.name)
    pending_requests: list[TTSSegmentRequest] = []
    expected_hashes: dict[int, str] = {}
    recovered_count = 0

    try:
        if provider.descriptor.name in ("gemini_tts_api", "speechify_api"):
            cfg_voice = (
                config.tts.gemini_tts_voice
                if provider.descriptor.name == "gemini_tts_api"
                else config.tts.speechify_voice
            )
            eff_voice, cast_reason = resolve_tts_voice(
                provider.descriptor.name, cfg_voice, manifest
            )
            if hasattr(provider, "set_voice_override"):
                provider.set_voice_override(eff_voice)  # type: ignore[attr-defined]
            if cast_reason is not None:
                logger.info(
                    "Stage 6 auto-cast %s voice -> '%s' (%s).",
                    provider.descriptor.name,
                    eff_voice,
                    cast_reason,
                )
        voice_id = provider.prepare_voice(
            ref_audio, manifest.voice_ref.selected_transcript, job_dir
        )
        pending_requests, expected_hashes, recovered_count = _collect_pending_and_recover(
            manifest,
            provider_name=provider.descriptor.name,
            model_id=model_id,
            voice_id=voice_id,
            segs_dir=segs_dir,
            config=config,
            global_f0_hz=global_f0_hz,
        )
        expected_model = (
            _detect_existing_model_used(manifest, segs_dir)
            if config.tts.require_uniform_model
            else None
        )
        try:
            chunk_fb = _execute_provider(
                provider,
                pending_requests,
                manifest,
                seg_by_id,
                ordered_segment_ids=ordered_ids,
                voice_id=voice_id,
                model_id=model_id,
                language=manifest.target_lang,
                job_dir=job_dir,
                segs_dir=segs_dir,
                config=config,
                checkpoint_cb=_checkpoint_cb,
                expected_model=expected_model,
            )
            fallback_reasons.extend(chunk_fb)
        except _UniformModelStepdownError as seam_err:
            if config.tts.uniform_model_policy == "rerender_on_stepdown":
                logger.warning(
                    "Stage 6 uniform_model_policy=rerender_on_stepdown: re-rendering reel "
                    "uniformly on '%s' (was '%s').",
                    seam_err.stepped_down_model,
                    seam_err.expected_model,
                )
                fallback_reasons.append(
                    f"uniform_model_rerender: {seam_err.expected_model} -> "
                    f"{seam_err.stepped_down_model}"
                )
                for seg in manifest.segments:
                    wp, mp = _segment_paths(segs_dir, seg.id)
                    _unlink_quietly(wp)
                    _unlink_quietly(mp)
                    seg.status.tts = "stale"
                    seg.tts_wav = None
                    seg.actual_ms = None
                if hasattr(provider, "set_model_pool"):
                    provider.set_model_pool([seam_err.stepped_down_model])  # type: ignore[attr-defined]
                if hasattr(provider, "reset_usage_tracking"):
                    provider.reset_usage_tracking()  # type: ignore[attr-defined]
                model_id = seam_err.stepped_down_model
                pending_requests, expected_hashes, recovered_count = _collect_pending_and_recover(
                    manifest,
                    provider_name=provider.descriptor.name,
                    model_id=model_id,
                    voice_id=voice_id,
                    segs_dir=segs_dir,
                    config=config,
                    global_f0_hz=global_f0_hz,
                    force_all=True,
                )
                try:
                    chunk_fb = _execute_provider(
                        provider,
                        pending_requests,
                        manifest,
                        seg_by_id,
                        ordered_segment_ids=ordered_ids,
                        voice_id=voice_id,
                        model_id=model_id,
                        language=manifest.target_lang,
                        job_dir=job_dir,
                        segs_dir=segs_dir,
                        config=config,
                        checkpoint_cb=_checkpoint_cb,
                        expected_model=seam_err.stepped_down_model,
                    )
                    fallback_reasons.extend(chunk_fb)
                except _UniformModelStepdownError as second_err:
                    pause_exc = AllKeysExhaustedError(
                        str(second_err),
                        provider=provider.descriptor.name,
                        model_pool=[second_err.expected_model],
                        earliest_recovery=second_err.next_retry_at,
                    )
                    _save_paused_state(
                        manifest,
                        job_dir,
                        pause_exc,
                        None,
                        second_err.next_retry_at,
                        reason_override="uniform_model_stepdown_blocked",
                        extra_context={
                            "expected_model": second_err.expected_model,
                            "stepped_down_model": second_err.stepped_down_model,
                        },
                    )
                    raise pause_exc from None
            else:
                pause_exc = AllKeysExhaustedError(
                    str(seam_err),
                    provider=provider.descriptor.name,
                    model_pool=[seam_err.expected_model],
                    earliest_recovery=seam_err.next_retry_at,
                )
                _save_paused_state(
                    manifest,
                    job_dir,
                    pause_exc,
                    None,
                    seam_err.next_retry_at,
                    reason_override="uniform_model_stepdown_blocked",
                    extra_context={
                        "expected_model": seam_err.expected_model,
                        "stepped_down_model": seam_err.stepped_down_model,
                    },
                )
                raise pause_exc from None
    except (
        ConsentRequiredError,
        ExternalAPIBlockedError,
        NonRetryablePayloadError,
    ):
        raise
    except AllKeysExhaustedError as exc:
        fb_name = (config.tts.fallback_provider or "").strip()
        is_seam_pause = (
            manifest.pause_state is not None
            and manifest.pause_state.paused_stage == "synthesize"
            and manifest.pause_state.reason == "uniform_model_stepdown_blocked"
        )
        if is_seam_pause or not fb_name or fb_name == provider.descriptor.name:
            if manifest.pause_state is None or manifest.pause_state.paused_stage != "synthesize":
                _save_paused_state(manifest, job_dir, exc, exc.last_key_id, exc.earliest_recovery)
            raise
        saved_exc: Exception | None = exc
    except Exception as exc:
        fb_name = (config.tts.fallback_provider or "").strip()
        if fb_name and fb_name != provider.descriptor.name:
            saved_exc = exc
        else:
            batch_error = exc
            saved_exc = None
    else:
        saved_exc = None

    if saved_exc is not None:
        exc = saved_exc
        fb_name = (config.tts.fallback_provider or "").strip()
        primary_name = provider.descriptor.name
        reason = f"Primary TTS '{primary_name}' failed ({exc}); fell back to '{fb_name}'"
        logger.warning("Stage 6: %s", reason)
        fallback_reasons.append(reason)
        switched_provider = True
        try:
            provider = active_registry.get_tts(fb_name)
            model_id = _active_tts_model_id(config, provider.descriptor.name)
            voice_id = provider.prepare_voice(
                ref_audio, manifest.voice_ref.selected_transcript, job_dir
            )
            pending_requests, expected_hashes, recovered_count = _collect_pending_and_recover(
                manifest,
                provider_name=provider.descriptor.name,
                model_id=model_id,
                voice_id=voice_id,
                segs_dir=segs_dir,
                config=config,
                global_f0_hz=global_f0_hz,
            )
            chunk_fb = _execute_provider(
                provider,
                pending_requests,
                manifest,
                seg_by_id,
                ordered_segment_ids=ordered_ids,
                voice_id=voice_id,
                model_id=model_id,
                language=manifest.target_lang,
                job_dir=job_dir,
                segs_dir=segs_dir,
                config=config,
                checkpoint_cb=_checkpoint_cb,
            )
            fallback_reasons.extend(chunk_fb)
        except Exception as fb_exc:
            batch_error = fb_exc

    manifest.voice_ref.provider_voice_id = voice_id or manifest.voice_ref.provider_voice_id

    failed_ids: list[int] = []
    for req in pending_requests:
        seg = seg_by_id[req.segment_id]
        if seg.status.tts == "completed" and seg.tts_wav and seg.actual_ms is not None:
            continue
        wav_path, meta_path = _segment_paths(segs_dir, req.segment_id)
        meta = read_meta(meta_path)
        if (
            wav_path.is_file()
            and wav_path.stat().st_size > 0
            and meta is not None
            and meta.get("cache_hash") == expected_hashes[req.segment_id]
        ):
            try:
                _finalize_clip(seg, wav_path, meta_path, config)
            except Exception as exc:
                logger.error("Stage 6 post-process failed for seg %d: %s", seg.id, exc)
                seg.status.tts = "failed"
                failed_ids.append(seg.id)
        else:
            seg.status.tts = "failed"
            failed_ids.append(seg.id)

    elapsed = round(time.perf_counter() - t0, 2)
    worker_resp = getattr(provider, "last_worker_response", None)
    worker_fb_used = bool(worker_resp.fallback_used) if worker_resp is not None else False
    if worker_resp is not None and worker_resp.fallback_reason:
        fallback_reasons.append(worker_resp.fallback_reason)
    device_used = (
        worker_resp.device_used
        if worker_resp is not None
        else ("cloud" if provider.descriptor.is_external else "cpu")
    )
    provider_models_used: list[str] = list(getattr(provider, "models_used", None) or [])
    provider_model_fbs: list[str] = list(getattr(provider, "model_fallback_reasons", None) or [])
    fallback_reasons.extend(provider_model_fbs)
    resolved_model_id = (
        ",".join(dict.fromkeys(provider_models_used))
        if provider_models_used
        else (getattr(provider, "last_model_used", None) or model_id)
    )
    manifest.telemetry["synthesize"] = StageTelemetry(
        stage="synthesize",
        worker_name="parler_worker" if worker_resp is not None else provider.descriptor.name,
        venv=config.tts.venv if worker_resp is not None else "core",
        provider=provider.descriptor.name,
        model_id=resolved_model_id,
        status="ok" if not failed_ids and batch_error is None else "error",
        device_used=device_used,
        fallback_used=switched_provider or worker_fb_used or bool(fallback_reasons),
        fallback_reason="; ".join(fallback_reasons) if fallback_reasons else None,
        peak_vram_mb=worker_resp.peak_vram_mb if worker_resp is not None else None,
        peak_ram_mb=worker_resp.peak_ram_mb if worker_resp is not None else None,
        elapsed_sec=round(worker_resp.elapsed_sec or elapsed, 2) if worker_resp else elapsed,
        error_message=str(batch_error) if batch_error else None,
    )

    if failed_ids or batch_error is not None:
        manifest.stage_status["synthesize"] = "partial"
        save_manifest(manifest, get_manifest_path(job_dir))
        raise DubPipeError(
            f"Stage 6 partially completed (recovered={recovered_count}, failed_ids={failed_ids}): "
            f"{batch_error or 'clip post-processing error'}"
        )

    if manifest.pause_state is not None and manifest.pause_state.paused_stage == "synthesize":
        manifest.pause_state = None
    return manifest
