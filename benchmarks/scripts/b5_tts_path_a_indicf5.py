"""b5_tts_path_a_indicf5.py — Path A direct cross-lingual TTS via ai4bharat/IndicF5 (.venvs/indicf5)."""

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
    concat_wavs_with_silence,
    has_hf_token,
    inspect_audio_file,
    is_cuda_oom,
    read_json,
    reset_cuda_peak_stats,
    track_stage,
)

MODEL_ID = "ai4bharat/IndicF5"


def _synthesize_batch(
    ab_items: list[dict[str, Any]],
    ref_wav: Path,
    ref_text: str,
    device: str,
) -> list[Path]:
    import numpy as np
    import soundfile as sf
    import torch
    from transformers import AutoModel

    model = AutoModel.from_pretrained(MODEL_ID, trust_remote_code=True)
    if device == "cuda":
        model = model.to("cuda")
    else:
        model = model.to("cpu")

    out_paths: list[Path] = []
    for item in ab_items:
        idx = int(item["id"])
        hindi_text = item["text_hi"]
        print(f"[b5_indicf5] Synthesizing sentence {idx} on {device}: {hindi_text}")
        audio = model(
            hindi_text,
            ref_audio_path=str(ref_wav),
            ref_text=ref_text,
        )
        if hasattr(audio, "detach"):
            audio = audio.detach().cpu().numpy()
        audio_arr = np.asarray(audio)
        if audio_arr.dtype == np.int16:
            audio_arr = audio_arr.astype(np.float32) / 32768.0
        elif audio_arr.dtype != np.float32:
            audio_arr = audio_arr.astype(np.float32)
        out_path = AB_AUDIO_DIR / f"path_a_indicf5_{idx:02d}.wav"
        sf.write(str(out_path), audio_arr.squeeze(), samplerate=24000)
        out_paths.append(out_path)
    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi.json"
    ref_wav = OUTPUT_DIR / "voice_ref_en.wav"
    ref_txt = OUTPUT_DIR / "voice_ref_en.txt"
    combined_path = AB_AUDIO_DIR / "path_a_indicf5_combined.wav"
    out_json = TELEMETRY_DIR / "b5_path_a_indicf5.json"

    with track_stage(
        stage="b5_tts_path_a_indicf5",
        venv="indicf5",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not has_hf_token():
            tel.status = "blocked"
            tel.error_message = (
                "blocked_missing_hf_token: Accept terms at https://huggingface.co/ai4bharat/IndicF5 "
                "and set HF_TOKEN or run `huggingface-cli login`."
            )
            print(f"[b5_indicf5] BLOCKED: {tel.error_message}")
            return 0

        if not ab_hi_path.is_file() or not ref_wav.is_file() or not ref_txt.is_file():
            tel.status = "blocked"
            tel.error_message = "Missing ab_test_sentences_hi.json, voice_ref_en.wav, or voice_ref_en.txt"
            return 2

        import torch

        ab_items: list[dict[str, Any]] = read_json(ab_hi_path)
        english_ref_text = ref_txt.read_text(encoding="utf-8").strip()

        device = "cuda" if torch.cuda.is_available() else "cpu"
        clip_paths: list[Path]
        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths = _synthesize_batch(ab_items, ref_wav, english_ref_text, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    reason = f"IndicF5 CUDA failed ({'OOM' if is_cuda_oom(exc) else type(exc).__name__}): {exc}"
                    warnings.warn(reason, RuntimeWarning)
                    print(f"[b5_indicf5] WARNING: {reason}; falling back to CPU")
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths = _synthesize_batch(ab_items, ref_wav, english_ref_text, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            tel.fallback_used = True
            tel.fallback_reason = "CUDA unavailable in .venvs/indicf5"
            clip_paths = _synthesize_batch(ab_items, ref_wav, english_ref_text, "cpu")
            tel.device_used = "cpu"

        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=350)
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.status = "ok"
        print(f"[b5_indicf5] Done on {tel.device_used} (fallback={tel.fallback_used}): {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
