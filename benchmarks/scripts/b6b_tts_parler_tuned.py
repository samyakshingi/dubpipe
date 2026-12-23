"""b6b_tts_parler_tuned.py — Tuned Path B1 (Indic Parler-TTS) with Gemini per-line acting prompts."""

from __future__ import annotations

import sys
import warnings
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    clear_cuda_cache,
    concat_wavs_with_silence,
    inspect_audio_file,
    is_cuda_oom,
    read_json,
    reset_cuda_peak_stats,
    track_stage,
)

MODEL_ID = "ai4bharat/indic-parler-tts"
OUT_DIR_V2 = OUTPUT_DIR / "ab_audio_v2"


def _clean_normalize(wav: Any, sr: int, target_peak_dbfs: float = -2.0) -> Any:
    import numpy as np

    arr = np.asarray(wav, dtype=np.float32).squeeze()
    arr = arr - float(np.mean(arr))
    idx = np.where(np.abs(arr) > 0.005)[0]
    if idx.size > 0:
        lead = max(0, int(idx[0]) - int(sr * 0.05))
        trail = min(arr.size, int(idx[-1]) + int(sr * 0.08))
        arr = arr[lead:trail]
    peak = float(np.max(np.abs(arr)))
    if peak > 1e-6:
        arr = arr * ((10.0 ** (target_peak_dbfs / 20.0)) / peak)
    return arr.astype(np.float32)


def _synthesize_batch(ab_items: list[dict[str, Any]], device: str, use_bf16: bool) -> tuple[list[Path], int, str]:
    import soundfile as sf
    import torch
    from parler_tts import ParlerTTSForConditionalGeneration
    from transformers import AutoTokenizer

    OUT_DIR_V2.mkdir(parents=True, exist_ok=True)
    dtype = torch.bfloat16 if (use_bf16 and device == "cuda" and torch.cuda.is_bf16_supported()) else torch.float32
    dtype_name = "bfloat16" if dtype == torch.bfloat16 else "float32"
    print(f"[b6b_parler_v2] Loading {MODEL_ID} on {device} ({dtype_name})...")

    model = ParlerTTSForConditionalGeneration.from_pretrained(MODEL_ID, torch_dtype=dtype).to(device)
    tokenizer = AutoTokenizer.from_pretrained(MODEL_ID)
    desc_tokenizer = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)
    sr = int(model.config.sampling_rate)

    out_paths: list[Path] = []
    for item in ab_items:
        idx = int(item["id"])
        hindi_text = item["text_hi"]
        description = item["parler_description"]
        print(f"[b6b_parler_v2] Synthesizing {idx} ({item.get('emotion_tag', '')}): {hindi_text}")
        print(f"    desc: {description}")
        desc_inputs = desc_tokenizer(description, return_tensors="pt").to(device)
        prompt_inputs = tokenizer(hindi_text, return_tensors="pt").to(device)
        with torch.no_grad():
            generation = model.generate(
                input_ids=desc_inputs.input_ids,
                attention_mask=desc_inputs.attention_mask,
                prompt_input_ids=prompt_inputs.input_ids,
                prompt_attention_mask=prompt_inputs.attention_mask,
                do_sample=True,
                temperature=0.85,
            )
        audio_arr = generation.float().cpu().numpy().squeeze()
        audio_clean = _clean_normalize(audio_arr, sr, target_peak_dbfs=-2.0)
        out_path = OUT_DIR_V2 / f"path_b1_parler_v2_{idx:02d}.wav"
        sf.write(str(out_path), audio_clean, sr)
        out_paths.append(out_path)
    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths, sr, dtype_name


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi_gemini.json"
    combined_path = OUT_DIR_V2 / "path_b1_parler_v2_combined.wav"
    out_json = TELEMETRY_DIR / "b6b_parler_v2.json"

    with track_stage(
        stage="b6b_tts_parler_tuned",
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
        dtype_name: str

        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths, sr, dtype_name = _synthesize_batch(ab_items, "cuda", use_bf16=True)
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc):
                    reason = f"Parler v2 bf16 CUDA OOM: {exc}"
                    warnings.warn(reason, RuntimeWarning)
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths, sr, dtype_name = _synthesize_batch(ab_items, "cpu", use_bf16=False)
                    tel.device_used = "cpu"
                else:
                    reason = f"Parler v2 bf16 failed ({type(exc).__name__}): {exc}; retrying float32 CUDA"
                    warnings.warn(reason, RuntimeWarning)
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths, sr, dtype_name = _synthesize_batch(ab_items, "cuda", use_bf16=False)
                    tel.device_used = "cuda"
        else:
            clip_paths, sr, dtype_name = _synthesize_batch(ab_items, "cpu", use_bf16=False)
            tel.device_used = "cpu"

        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=260)
        tel.extra.update({"sample_rate": sr, "dtype": dtype_name, "temperature": 0.85})
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.status = "ok"
        print(f"[b6b_parler_v2] Done on {tel.device_used} ({dtype_name}): {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
