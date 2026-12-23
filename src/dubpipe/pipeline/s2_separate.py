"""Stage 2 handler: invoke isolated separate_worker and audit vocal bleed."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest, StageTelemetry
from dubpipe.pipeline.worker_runner import run_worker
from dubpipe.utils.audio import compute_separation_metrics
from dubpipe.utils.paths import resolve_project_path

logger = logging.getLogger(__name__)


def run_separate(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest:
    """Run neural vocal/BGM separation in .venvs/sep and compute pure-DSP bleed metrics."""
    t0 = time.perf_counter()
    if not manifest.artifacts.source_audio_wav:
        raise DubPipeError("Stage 2 requires manifest.artifacts.source_audio_wav from Stage 1.")

    source_wav = (job_dir / manifest.artifacts.source_audio_wav).resolve()
    if not source_wav.is_file():
        raise DubPipeError(f"Source audio WAV not found: '{source_wav}'")

    work_dir = job_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_vocals = (work_dir / "vocals_raw.wav").resolve()
    out_bgm = (work_dir / "bgm_sfx.wav").resolve()
    temp_dir = (work_dir / "sep_tmp").resolve()
    models_dir = resolve_project_path(Path(config.execution.models_dir) / "audio_separator")
    models_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "source_audio_wav": str(source_wav),
        "out_vocals_wav": str(out_vocals),
        "out_bgm_wav": str(out_bgm),
        "temp_dir": str(temp_dir),
        "model": config.separation.model,
        "fallback_model": config.separation.fallback_model,
        "models_dir": str(models_dir),
        "fp16": config.separation.fp16,
    }

    response = run_worker(
        worker_name="separate_worker",
        venv_name=config.separation.venv,
        job_id=manifest.job_id,
        workspace_dir=job_dir,
        config=config,
        payload=payload,
    )

    if not out_vocals.is_file() or out_vocals.stat().st_size == 0:
        raise DubPipeError(f"Separation worker did not produce vocals WAV: '{out_vocals}'")
    if not out_bgm.is_file() or out_bgm.stat().st_size == 0:
        raise DubPipeError(f"Separation worker did not produce BGM WAV: '{out_bgm}'")

    model_used = str(response.payload.get("model_used") or config.separation.model)
    metrics = compute_separation_metrics(
        source_wav=source_wav,
        vocals_wav=out_vocals,
        bgm_wav=out_bgm,
        model_used=model_used,
        max_bleed_ratio_warn=config.separation.max_bleed_ratio_warn,
    )

    manifest.artifacts.vocals_raw_wav = "work/vocals_raw.wav"
    manifest.artifacts.bgm_sfx_wav = "work/bgm_sfx.wav"
    manifest.separation_metrics = metrics
    manifest.telemetry["separate"] = StageTelemetry(
        stage="separate",
        worker_name="separate_worker",
        venv=config.separation.venv,
        model_id=model_used,
        status=response.status,
        device_used=response.device_used,
        fallback_used=response.fallback_used,
        fallback_reason=response.fallback_reason,
        peak_vram_mb=response.peak_vram_mb,
        peak_ram_mb=response.peak_ram_mb,
        elapsed_sec=round(response.elapsed_sec or (time.perf_counter() - t0), 2),
        error_message=response.error_message,
    )

    if metrics.bleed_warning:
        logger.warning(
            "Stage 2 bleed warning for job '%s': %s", manifest.job_id, metrics.warning_message
        )

    return manifest
