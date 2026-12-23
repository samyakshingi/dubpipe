"""Stage 5 handler: resumable dubbing translation & acting direction."""

from __future__ import annotations

import inspect
import json
import logging
import math
import time
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.exceptions import AllKeysExhaustedError, DubPipeError
from dubpipe.models.manifest import JobManifest, PauseState, StageTelemetry, save_manifest
from dubpipe.providers.registry import ProviderRegistry, create_default_registry
from dubpipe.quality.syllable_estimator import estimate_aksharas, estimate_duration_and_risk
from dubpipe.utils.paths import get_manifest_path

logger = logging.getLogger(__name__)


def run_translate(
    manifest: JobManifest,
    job_dir: Path,
    config: AppConfig,
    *,
    registry: ProviderRegistry | None = None,
) -> JobManifest:
    """Translate pending segments via guarded ProviderRegistry and compute akshara risk."""
    t0 = time.perf_counter()
    if not manifest.segments:
        raise DubPipeError("Stage 5 requires transcribed segments from Stage 3.")

    active_registry = registry or create_default_registry(config)
    provider = active_registry.get_translator()
    if hasattr(provider, "reset_usage_tracking"):
        provider.reset_usage_tracking()  # type: ignore[attr-defined]

    # Preserve completed segments (especially manual_override=True) on resume
    pending_segs = [s for s in manifest.segments if s.status.translation != "completed"]
    if not pending_segs:
        logger.info("Stage 5: No pending segments for job '%s'; skipping.", manifest.job_id)
        return manifest

    vocals_path: Path | None = None
    if manifest.artifacts.vocals_raw_wav:
        candidate = (job_dir / manifest.artifacts.vocals_raw_wav).resolve()
        if candidate.is_file():
            vocals_path = candidate

    def _checkpoint_pause(
        exc: Exception, last_key_id: int | None, earliest_iso: str | None
    ) -> None:
        manifest.stage_status["translate"] = "paused_no_keys"
        manifest.pause_state = PauseState(
            paused_stage="translate",
            next_retry_at=earliest_iso,
            last_key_id=last_key_id,
            reason=str(exc)[:500],
            context_json=json.dumps({"pending_segment_ids": [s.id for s in pending_segs]}),
        )
        save_manifest(manifest, get_manifest_path(job_dir))

    candidate_kwargs: dict[str, object] = {"style": manifest.dubbing_style}
    if len(pending_segs) < len(manifest.segments):
        candidate_kwargs["context_segments"] = manifest.segments
    if vocals_path is not None and provider.descriptor.name == "gemini_api":
        candidate_kwargs["audio_path"] = vocals_path
    if provider.descriptor.name == "gemini_api":
        candidate_kwargs["job_id"] = manifest.job_id
        candidate_kwargs["checkpoint_cb"] = _checkpoint_pause

    sig = inspect.signature(provider.translate_segments)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    filtered_kwargs = (
        candidate_kwargs
        if has_var_kw
        else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
    )

    try:
        results = provider.translate_segments(
            pending_segs,
            manifest.source_lang,
            manifest.target_lang,
            job_dir,
            **filtered_kwargs,
        )
    except AllKeysExhaustedError as exc:
        if manifest.pause_state is None or manifest.pause_state.paused_stage != "translate":
            _checkpoint_pause(exc, exc.last_key_id, exc.earliest_recovery)
        raise

    result_map = {r.segment_id: r for r in results}
    for seg in pending_segs:
        if seg.id not in result_map:
            raise DubPipeError(f"Translator '{provider.descriptor.name}' omitted segment {seg.id}.")
        res = result_map[seg.id]
        seg.target_text = res.target_text
        seg.acting = res.acting
        seg.estimated_aksharas = estimate_aksharas(res.target_text, manifest.target_lang)
        seg.status.translation = "completed"
        if seg.status.tts == "completed":
            seg.status.tts = "stale"
        if seg.status.alignment == "completed":
            seg.status.alignment = "stale"
        if seg.status.quality == "completed":
            seg.status.quality = "stale"

    # Pre-TTS quantitative sync-tightening (up to 2 rounds): trim over-budget lines BEFORE
    # calling TTS so expressive TTS hits visual cuts near 1.00x instead of drifting +2-3s late.
    rewrite_fn = getattr(provider, "rewrite_segments_shorter", None)
    if rewrite_fn is not None and provider.descriptor.name == "gemini_api":
        rw_candidates: dict[str, object] = {
            "style": manifest.dubbing_style,
            "context_segments": manifest.segments,
            "audio_path": vocals_path,
            "job_id": manifest.job_id,
            "checkpoint_cb": _checkpoint_pause,
        }
        rw_sig = inspect.signature(rewrite_fn)
        rw_has_var = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in rw_sig.parameters.values()
        )
        rw_kwargs = (
            rw_candidates
            if rw_has_var
            else {k: v for k, v in rw_candidates.items() if k in rw_sig.parameters}
        )
        from dubpipe.providers.translators.gemini_api import estimate_reel_target_rate

        base_rate = estimate_reel_target_rate(manifest.segments)
        tighten_schedule = (
            (round(base_rate + 0.8, 2), round(base_rate - 0.1, 2)),
            (round(base_rate + 1.1, 2), round(base_rate - 0.4, 2)),
        )
        seg_by_id = {s.id: s for s in pending_segs}
        for round_idx, (cap_rate, tgt_rate) in enumerate(tighten_schedule, start=1):
            over_budget: list[tuple[object, int]] = []
            for seg in pending_segs:
                if seg.manual_override or seg.estimated_aksharas is None:
                    continue
                slot_sec = max(0.3, (seg.end_ms - seg.start_ms) / 1000.0)
                hard_cap = max(4, int(math.ceil(slot_sec * cap_rate)))
                target_ak = max(3, int(round(slot_sec * tgt_rate)))
                if seg.estimated_aksharas > hard_cap:
                    over_budget.append((seg, target_ak))
            if not over_budget:
                break
            logger.info(
                "Stage 5: Pre-TTS sync-tightening round %d on %d over-budget segments: %s",
                round_idx,
                len(over_budget),
                [s.id for s, _ in over_budget],  # type: ignore[attr-defined]
            )
            try:
                tightened = rewrite_fn(
                    over_budget,
                    manifest.source_lang,
                    manifest.target_lang,
                    **rw_kwargs,
                )
            except AllKeysExhaustedError as exc:
                if manifest.pause_state is None or manifest.pause_state.paused_stage != "translate":
                    _checkpoint_pause(exc, exc.last_key_id, exc.earliest_recovery)
                raise
            accepted = 0
            for res in tightened:
                seg = seg_by_id.get(res.segment_id)
                if seg is None or not res.target_text.strip():
                    continue
                new_ak = estimate_aksharas(res.target_text, manifest.target_lang)
                old_ak = seg.estimated_aksharas or 9999
                if 0 < new_ak < old_ak:
                    seg.target_text = res.target_text
                    seg.acting = res.acting
                    seg.estimated_aksharas = new_ak
                    accepted += 1
            logger.info(
                "Stage 5: Round %d accepted %d/%d tighter lines.",
                round_idx,
                accepted,
                len(over_budget),
            )
            if accepted == 0:
                break

    from dubpipe.providers.translators.gemini_api import estimate_reel_target_rate as _est_rate

    reel_rate = _est_rate(manifest.segments)
    for seg in pending_segs:
        slot_ms = seg.end_ms - seg.start_ms
        slot_sec = max(0.3, slot_ms / 1000.0)
        seg_ak = seg.estimated_aksharas or 0
        risk = estimate_duration_and_risk(
            seg_ak,
            slot_ms,
            aksharas_per_sec=reel_rate,
            max_stretch=config.alignment.max_stretch,
        )
        if risk["overflow_risk"]:
            logger.warning(
                "Stage 5 overflow risk on segment %d: %d aksharas (~%d ms vs %d ms slot, %.2fx)",
                seg.id,
                seg_ak,
                risk["estimated_duration_ms"],
                risk["slot_ms"],
                risk["required_stretch"],
            )
        elif slot_sec >= 2.2 and seg_ak / slot_sec < reel_rate * 0.72:
            logger.warning(
                "Stage 5 under-fill risk on segment %d: %.2f ak/s vs target %.1f ak/s "
                "(may create roomy pause / dead air)",
                seg.id,
                seg_ak / slot_sec,
                reel_rate,
            )

    elapsed = round(time.perf_counter() - t0, 2)
    worker_resp = getattr(provider, "last_worker_response", None)
    if worker_resp is not None:
        manifest.telemetry["translate"] = StageTelemetry(
            stage="translate",
            worker_name="nllb_worker",
            venv=config.translation.venv,
            provider=provider.descriptor.name,
            model_id=str(worker_resp.payload.get("model_used") or config.translation.nllb_model),
            status=worker_resp.status,
            device_used=worker_resp.device_used,
            fallback_used=worker_resp.fallback_used,
            fallback_reason=worker_resp.fallback_reason,
            peak_vram_mb=worker_resp.peak_vram_mb,
            peak_ram_mb=worker_resp.peak_ram_mb,
            elapsed_sec=round(worker_resp.elapsed_sec or elapsed, 2),
            error_message=worker_resp.error_message,
        )
    else:
        tr_models_used: list[str] = list(getattr(provider, "models_used", None) or [])
        tr_model_fbs: list[str] = list(getattr(provider, "model_fallback_reasons", None) or [])
        model_id = (
            ",".join(dict.fromkeys(tr_models_used))
            if tr_models_used
            else (
                getattr(provider, "last_model_used", None) or config.translation.gemini_model
                if provider.descriptor.name == "gemini_api"
                else provider.descriptor.name
            )
        )
        manifest.telemetry["translate"] = StageTelemetry(
            stage="translate",
            worker_name=provider.descriptor.name,
            venv="core",
            provider=provider.descriptor.name,
            model_id=model_id,
            status="ok",
            device_used="cloud" if provider.descriptor.is_external else "cpu",
            fallback_used=bool(tr_model_fbs),
            fallback_reason="; ".join(tr_model_fbs) if tr_model_fbs else None,
            elapsed_sec=elapsed,
        )
    if manifest.pause_state is not None and manifest.pause_state.paused_stage == "translate":
        manifest.pause_state = None
    voice_casting = getattr(provider, "last_voice_casting", None)
    if voice_casting is not None:
        if manifest.voice_casting is not None and manifest.voice_casting.manual_voice_override:
            if not manifest.voice_casting.genre_tone and voice_casting.genre_tone:
                manifest.voice_casting.genre_tone = voice_casting.genre_tone
            if not manifest.voice_casting.gemini_voice and voice_casting.gemini_voice:
                manifest.voice_casting.gemini_voice = voice_casting.gemini_voice
            if not manifest.voice_casting.speechify_voice and voice_casting.speechify_voice:
                manifest.voice_casting.speechify_voice = voice_casting.speechify_voice
        else:
            manifest.voice_casting = voice_casting

    return manifest
