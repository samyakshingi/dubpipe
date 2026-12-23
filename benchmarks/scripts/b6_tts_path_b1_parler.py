"""b6_tts_path_b1_parler.py — Path B1 native Hindi synthesis via ai4bharat/indic-parler-tts (.venvs/parler)."""

from __future__ import annotations

import sys
import warnings
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    AB_AUDIO_DIR,
    OUTPUT_DIR,
    TELEMETRY_DIR,
    clear_cuda_cache,
    inspect_audio_file,
    is_cuda_oom,
    read_json,
    reset_cuda_peak_stats,
    track_stage,
)

MODEL_ID = "ai4bharat/indic-parler-tts"
VOICE_DESCRIPTION = (
    "Rohit speaks at a moderate, natural pace in a clear, close-sounding studio recording "
    "with no background noise and balanced pitch."
)


def _synthesize_batch(ab_items: list[dict[str, Any]], device: str) -> tuple[list[Path], int]:
    import soundfile as sf
    import torch
    from parler_tts import ParlerTTSForConditionalGeneration
    from transformers import AutoTokenizer

    model = ParlerTTSForConditionalGeneration.from_pretrained(MODEL_ID).to(device)
    tokenizer = AutoTokenizer.from_pretrained(MODEL_ID)
    desc_tokenizer = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)
    desc_inputs = desc_tokenizer(VOICE_DESCRIPTION, return_tensors="pt").to(device)
    sr = int(model.config.sampling_rate)

    out_paths: list[Path] = []
    for item in ab_items:
        idx = int(item["id"])
        hindi_text = item["text_hi"]
        print(f"[b6_parler] Synthesizing sentence {idx} on {device}: {hindi_text}")
        prompt_inputs = tokenizer(hindi_text, return_tensors="pt").to(device)
        with torch.no_grad():
            generation = model.generate(
                input_ids=desc_inputs.input_ids,
                attention_mask=desc_inputs.attention_mask,
                prompt_input_ids=prompt_inputs.input_ids,
                prompt_attention_mask=prompt_inputs.attention_mask,
            )
        audio_arr = generation.cpu().numpy().squeeze()
        out_path = AB_AUDIO_DIR / f"path_b1_parler_{idx:02d}.wav"
        sf.write(str(out_path), audio_arr, sr)
        out_paths.append(out_path)
    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths, sr


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi.json"
    out_json = TELEMETRY_DIR / "b6_path_b1_parler.json"

    with track_stage(
        stage="b6_tts_path_b1_parler",
        venv="parler",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not ab_hi_path.is_file():
            tel.status = "blocked"
            tel.error_message = f"Missing {ab_hi_path}"
            return 2

        import torch

        ab_items: list[dict[str, Any]] = read_json(ab_hi_path)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        clip_paths: list[Path]
        sr: int

        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths, sr = _synthesize_batch(ab_items, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    reason = f"Indic Parler-TTS CUDA failed ({'OOM' if is_cuda_oom(exc) else type(exc).__name__}): {exc}"
                    warnings.warn(reason, RuntimeWarning)
                    print(f"[b6_parler] WARNING: {reason}; falling back to CPU")
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths, sr = _synthesize_batch(ab_items, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            tel.fallback_used = True
            tel.fallback_reason = "CUDA unavailable in .venvs/parler"
            clip_paths, sr = _synthesize_batch(ab_items, "cpu")
            tel.device_used = "cpu"

        tel.extra["sample_rate"] = sr
        tel.extra["voice_description"] = VOICE_DESCRIPTION
        tel.output_files = [inspect_audio_file(p) for p in clip_paths]
        tel.status = "ok"
        print(f"[b6_parler] Done on {tel.device_used} (fallback={tel.fallback_used}): {len(clip_paths)} clips")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
