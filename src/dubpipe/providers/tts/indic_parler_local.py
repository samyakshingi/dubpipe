"""Winning PRD-00 local TTS provider: ai4bharat/indic-parler-tts (bfloat16, no VC)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection
from dubpipe.models.worker_io import WorkerResponse
from dubpipe.pipeline.worker_runner import run_worker
from dubpipe.providers.base import ProviderDescriptor, TTSSegmentRequest, TTSSegmentResult
from dubpipe.providers.tts.clip_utils import compute_tts_cache_hash

INDIC_PARLER_DESCRIPTOR = ProviderDescriptor(
    name="indic_parler_local",
    kind="tts",
    is_external=False,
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
        "as",
        "en",
    ),
    license_note="Apache-2.0 (ai4bharat/indic-parler-tts; non-gated local weights)",
)


class IndicParlerLocalTTS:
    """Local expressive Indic Parler-TTS executed inside .venvs/parler (no ChatterboxVC)."""

    descriptor: ProviderDescriptor = INDIC_PARLER_DESCRIPTOR

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.last_worker_response: WorkerResponse | None = None

    def prepare_voice(
        self,
        ref_audio: Path,
        ref_text: str | None,
        workspace_dir: Path,
    ) -> str:
        """Return deterministic local narrator voice ID derived from reference clip."""
        del ref_text, workspace_dir
        if not ref_audio.is_file():
            raise DubPipeError(f"Reference audio clip not found: '{ref_audio}'")
        digest = hashlib.sha256(ref_audio.read_bytes()).hexdigest()[:12]
        return f"parler_local_{digest}"

    def synthesize_batch(
        self,
        requests: list[TTSSegmentRequest],
        voice_id: str,
        language: str,
        workspace_dir: Path,
    ) -> list[TTSSegmentResult]:
        """Synthesize a batch of segments in one single model load inside .venvs/parler."""
        del voice_id, language
        if not requests:
            return []

        global_f0_hz = next(
            (req.global_f0_hz for req in requests if req.global_f0_hz is not None),
            None,
        )
        worker_segments = [
            {
                "segment_id": req.segment_id,
                "text": req.text,
                "out_wav": req.out_wav,
                "cache_hash": req.cache_hash,
                "emotion": req.acting.emotion,
                "parler_caption": req.acting.parler_caption,
                "speaking_pace": req.acting.speaking_pace,
            }
            for req in requests
        ]

        response = run_worker(
            worker_name="parler_worker",
            venv_name=self.config.tts.parler_venv,
            job_id=workspace_dir.name or "parler_job",
            workspace_dir=workspace_dir,
            config=self.config,
            payload={
                "model_id": self.config.tts.parler_model,
                "segments": worker_segments,
                "target_peak_dbfs": self.config.tts.target_peak_dbfs,
                "global_f0_hz": global_f0_hz,
                "seed": 42,
                "temperature": 0.85,
            },
        )
        self.last_worker_response = response
        raw_results = response.payload.get("results") or []
        return [TTSSegmentResult.model_validate(item) for item in raw_results]

    def synthesize_segment(
        self,
        text: str,
        voice_id: str,
        language: str,
        out_wav: Path,
        workspace_dir: Path,
        acting: ActingDirection | None = None,
    ) -> int:
        """Synthesize a single segment via the batch worker."""
        eff_acting = acting or ActingDirection()
        cache_hash = compute_tts_cache_hash(
            provider_name=self.descriptor.name,
            model_id=self.config.tts.parler_model,
            voice_id=voice_id,
            language=language,
            target_text=text,
            acting=eff_acting,
        )
        results = self.synthesize_batch(
            [
                TTSSegmentRequest(
                    segment_id=1,
                    text=text,
                    out_wav=str(out_wav),
                    cache_hash=cache_hash,
                    acting=eff_acting,
                )
            ],
            voice_id=voice_id,
            language=language,
            workspace_dir=workspace_dir,
        )
        if not results:
            raise DubPipeError("parler_worker returned no synthesis result.")
        return results[0].raw_duration_ms
