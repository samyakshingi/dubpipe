"""Air-gapped offline TranslatorProvider wrapping dubpipe_workers.nllb_worker."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from dubpipe.config import AppConfig
from dubpipe.exceptions import DubPipeError
from dubpipe.models.manifest import ActingDirection, Segment
from dubpipe.models.worker_io import WorkerResponse
from dubpipe.pipeline.worker_runner import run_worker
from dubpipe.providers.base import ProviderDescriptor, TranslationResult
from dubpipe.providers.translators.glossary import (
    apply_source_normalizations,
    load_glossary,
    sanitize_target_tts_text,
    validate_target_script,
)
from dubpipe.utils.paths import get_repo_root, resolve_project_path

NLLB_DESCRIPTOR = ProviderDescriptor(
    name="nllb_local",
    kind="translator",
    is_external=False,
    supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or", "ur"),
    license_note="CC BY-NC 4.0 (non-commercial research weights)",
)

FLORES_CODES: dict[str, str] = {
    "en": "eng_Latn",
    "hi": "hin_Deva",
    "mr": "mar_Deva",
    "ta": "tam_Taml",
    "te": "tel_Telu",
    "bn": "ben_Beng",
    "gu": "guj_Gujr",
    "kn": "kan_Knda",
    "ml": "mal_Mlym",
    "pa": "pan_Guru",
    "or": "ory_Orya",
    "ur": "urd_Arab",
}


def derive_offline_acting_direction(
    seg: Segment,
    median_rms_dbfs: float | None,
    median_sps: float | None,
) -> ActingDirection:
    """Derive expressive baseline ActingDirection heuristics from measured acoustic prosody."""
    rms = seg.prosody.rms_dbfs if seg.prosody else None
    sps = seg.prosody.syllables_per_sec if seg.prosody else None

    if rms is not None and median_rms_dbfs is not None:
        delta_db = rms - median_rms_dbfs
    else:
        delta_db = 0.0

    if sps is not None and median_sps is not None and median_sps > 0:
        pace_ratio = sps / median_sps
    else:
        pace_ratio = 1.0

    speaking_pace = "fast" if pace_ratio >= 1.18 else ("slow" if pace_ratio <= 0.84 else "normal")

    if delta_db >= 2.5:
        emotion = "intense_emphasis"
        exaggeration = 0.82
        caption = (
            "Aman speaking with urgent, emphatic energy and rising vocal intensity in a very "
            "clear, close-sounding studio recording with no background noise."
        )
    elif delta_db <= -2.5:
        emotion = "hushed_tension"
        exaggeration = 0.58
        caption = (
            "Aman speaking in a softer, hushed, suspenseful storytelling voice with measured "
            "pacing in a very clear, close-sounding studio recording with no background noise."
        )
    else:
        emotion = "engaged_narration"
        exaggeration = 0.70
        caption = (
            "Aman speaking with expressive, engaging storytelling warmth and natural pitch "
            "inflection in a very clear, close-sounding studio recording with no background noise."
        )

    return ActingDirection(
        emotion=emotion,
        delivery_notes=f"Prosody-derived offline cue (rms delta={delta_db:+.1f} dB)",
        parler_caption=caption,
        exaggeration=exaggeration,
        cfg_weight=0.0,
        speaking_pace=speaking_pace,  # type: ignore[arg-type]
    )


class NLLBLocalTranslator:
    """Local CTranslate2 NLLB-200 translator executed inside .venvs/asr_nllb."""

    descriptor: ProviderDescriptor = NLLB_DESCRIPTOR

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.last_worker_response: WorkerResponse | None = None

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
    ) -> list[TranslationResult]:
        del style
        if not segments:
            return []

        src_flores = FLORES_CODES.get(source_lang)
        tgt_flores = FLORES_CODES.get(target_lang)
        if not src_flores or not tgt_flores:
            raise DubPipeError(
                f"Unsupported NLLB language pair: '{source_lang}' -> '{target_lang}'."
            )

        glossary_dir = resolve_project_path(self.config.translation.glossary_dir)
        rules = load_glossary(glossary_dir, target_lang)

        normalized_inputs = [apply_source_normalizations(s.source_text, rules) for s in segments]
        ct2_dir = resolve_project_path(self.config.translation.ct2_model_dir)
        fallback_ct2_dir = get_repo_root() / "benchmarks" / "models" / "nllb-200-distilled-600M-ct2"

        payload = {
            "texts": normalized_inputs,
            "src_lang": src_flores,
            "tgt_lang": tgt_flores,
            "nllb_model": self.config.translation.nllb_model,
            "ct2_model_dir": str(ct2_dir),
            "benchmark_ct2_dir": str(fallback_ct2_dir),
            "beam_size": self.config.translation.beam_size,
            "batch_size": 8,
        }

        response = run_worker(
            worker_name="nllb_worker",
            venv_name=self.config.translation.venv,
            job_id=workspace_dir.name or "nllb_job",
            workspace_dir=workspace_dir,
            config=self.config,
            payload=payload,
        )
        self.last_worker_response = response

        raw_outputs = response.payload.get("translations") or []
        if len(raw_outputs) != len(segments):
            raise DubPipeError(
                f"NLLB worker returned {len(raw_outputs)} translations "
                f"for {len(segments)} segments."
            )

        rms_vals = [
            s.prosody.rms_dbfs for s in segments if s.prosody and s.prosody.rms_dbfs is not None
        ]
        sps_vals = [
            s.prosody.syllables_per_sec
            for s in segments
            if s.prosody and s.prosody.syllables_per_sec is not None
        ]
        median_rms = float(np.median(rms_vals)) if rms_vals else None
        median_sps = float(np.median(sps_vals)) if sps_vals else None

        results: list[TranslationResult] = []
        for seg, raw_text in zip(segments, raw_outputs, strict=True):
            cleaned = sanitize_target_tts_text(str(raw_text), rules, target_lang)
            is_valid, ratio = validate_target_script(cleaned, target_lang)
            if not is_valid:
                raise DubPipeError(
                    f"NLLB output for segment {seg.id} failed script check "
                    f"(lang={target_lang}, ratio={ratio:.2f}): {cleaned!r}"
                )
            results.append(
                TranslationResult(
                    segment_id=seg.id,
                    target_text=cleaned,
                    acting=derive_offline_acting_direction(seg, median_rms, median_sps),
                )
            )
        return results
