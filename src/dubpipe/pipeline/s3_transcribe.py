"""Stage 3 handler: run isolated ASR worker, group utterances, profile prosody."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import soundfile as sf

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import JobManifest, StageTelemetry
from dubpipe.pipeline.utterance_grouper import group_words_into_utterances
from dubpipe.pipeline.worker_runner import run_worker
from dubpipe.utils.paths import resolve_project_path
from dubpipe.utils.prosody import compute_segment_prosody

logger = logging.getLogger(__name__)


def run_transcribe(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest:
    """Transcribe vocals_raw.wav via .venvs/asr_nllb, group utterances, and profile prosody."""
    t0 = time.perf_counter()
    if not manifest.artifacts.vocals_raw_wav:
        raise DubPipeError("Stage 3 requires manifest.artifacts.vocals_raw_wav from Stage 2.")

    vocals_wav = (job_dir / manifest.artifacts.vocals_raw_wav).resolve()
    if not vocals_wav.is_file():
        raise DubPipeError(f"Vocals WAV not found: '{vocals_wav}'")

    work_dir = job_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_asr_raw = (work_dir / "asr_raw.json").resolve()
    models_dir = resolve_project_path(Path(config.execution.models_dir) / "faster_whisper")
    models_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "vocals_raw_wav": str(vocals_wav),
        "out_asr_raw_json": str(out_asr_raw),
        "model": config.transcription.model,
        "compute_type": config.transcription.compute_type,
        "vad_filter": config.transcription.vad_filter,
        "source_lang": manifest.source_lang,
        "models_dir": str(models_dir),
    }

    response = run_worker(
        worker_name="asr_worker",
        venv_name=config.transcription.venv,
        job_id=manifest.job_id,
        workspace_dir=job_dir,
        config=config,
        payload=payload,
    )

    if not out_asr_raw.is_file():
        raise DubPipeError(f"ASR worker did not produce '{out_asr_raw}'")

    raw_data = json.loads(out_asr_raw.read_text(encoding="utf-8"))
    raw_segments = raw_data.get("raw_segments") or []

    segments = group_words_into_utterances(
        raw_segments,
        min_silence_ms=config.transcription.min_silence_ms,
        min_segment_sec=config.transcription.min_segment_sec,
        max_segment_sec=config.transcription.max_segment_sec,
    )
    if not segments:
        raise DubPipeError("ASR produced zero usable speech segments.")

    voc_data, sr = sf.read(str(vocals_wav), dtype="float32", always_2d=True)
    vocals_mono = voc_data.mean(axis=1)
    compute_segment_prosody(vocals_mono, int(sr), segments)

    low_conf = [
        seg.id
        for seg in segments
        if (seg.asr_confidence is not None and seg.asr_confidence < -0.7)
        or (seg.no_speech_prob is not None and seg.no_speech_prob > 0.5)
    ]
    if low_conf:
        logger.warning(
            "Stage 3 low-confidence ASR segments for job '%s': %s",
            manifest.job_id,
            low_conf,
        )

    manifest.segments = segments
    manifest.telemetry["transcribe"] = StageTelemetry(
        stage="transcribe",
        worker_name="asr_worker",
        venv=config.transcription.venv,
        model_id=str(response.payload.get("model_used") or config.transcription.model),
        status=response.status,
        device_used=response.device_used,
        fallback_used=response.fallback_used,
        fallback_reason=response.fallback_reason,
        peak_vram_mb=response.peak_vram_mb,
        peak_ram_mb=response.peak_ram_mb,
        elapsed_sec=round(response.elapsed_sec or (time.perf_counter() - t0), 2),
        error_message=response.error_message,
    )
    return manifest
