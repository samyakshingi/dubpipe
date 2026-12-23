"""b5b_tts_indicf5_tuned.py — Tuned Path A (IndicF5) using clean full-sentence ref + Hinglish dubbing."""

from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    AB_AUDIO_DIR,
    OUTPUT_DIR,
    PROJECT_ROOT,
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
OUT_DIR_V2 = OUTPUT_DIR / "ab_audio_v2"


def _tighten_silence_and_normalize(audio: Any, sr: int = 24000, target_peak_dbfs: float = -1.5) -> Any:
    """Trim dead internal pauses > 350 ms down to 200 ms, remove DC offset, normalize peak."""
    import numpy as np

    wav = np.asarray(audio, dtype=np.float32).squeeze()
    wav = wav - float(np.mean(wav))

    # Frame-level RMS energy gating (20 ms windows, 10 ms hop)
    win = max(1, int(sr * 0.02))
    thresh = 0.006  # ~ -44 dBFS
    is_loud = np.abs(wav) > thresh
    # Smooth mask so consonant tails are preserved
    pad = int(sr * 0.09)
    kernel = np.ones(pad * 2 + 1, dtype=np.float32)
    active = np.convolve(is_loud.astype(np.float32), kernel, mode="same") > 0

    # Trim leading/trailing silence with 60 ms cushion
    idx = np.where(active)[0]
    if idx.size == 0:
        return wav
    lead = max(0, int(idx[0]) - int(sr * 0.06))
    trail = min(wav.size, int(idx[-1]) + int(sr * 0.08))
    wav = wav[lead:trail]
    active = active[lead:trail]

    # Compress internal silence runs longer than 350 ms down to 200 ms
    max_sil = int(sr * 0.35)
    keep_sil = int(sr * 0.20)
    out_chunks: list[np.ndarray] = []
    i = 0
    n = wav.size
    while i < n:
        if active[i]:
            j = i
            while j < n and active[j]:
                j += 1
            out_chunks.append(wav[i:j])
            i = j
        else:
            j = i
            while j < n and not active[j]:
                j += 1
            sil_len = j - i
            if sil_len > max_sil:
                half = keep_sil // 2
                out_chunks.append(wav[i : i + half])
                out_chunks.append(wav[j - (keep_sil - half) : j])
            else:
                out_chunks.append(wav[i:j])
            i = j

    tight = np.concatenate(out_chunks, axis=0)
    peak = float(np.max(np.abs(tight)))
    if peak > 1e-6:
        target_lin = 10.0 ** (target_peak_dbfs / 20.0)
        tight = tight * (target_lin / peak)
    return tight.astype(np.float32)


def _synthesize_batch(
    ab_items: list[dict[str, Any]],
    ref_wav: Path,
    ref_text: str,
    device: str,
) -> list[Path]:
    import soundfile as sf
    import torch
    from f5_tts.infer.utils_infer import infer_process, preprocess_ref_audio_text
    from transformers import AutoModel

    OUT_DIR_V2.mkdir(parents=True, exist_ok=True)
    model = AutoModel.from_pretrained(MODEL_ID, trust_remote_code=True)
    model = model.to(device)
    # Disable the model's overly loose default silence trimmer; we do tighter trimming below
    model.config.remove_sil = False

    ref_audio_proc, ref_text_proc = preprocess_ref_audio_text(str(ref_wav), ref_text)

    out_paths: list[Path] = []
    for item in ab_items:
        idx = int(item["id"])
        hindi_text = item["text_hi"]
        print(f"[b5b_indicf5_v2] Synthesizing {idx} on {device} (nfe=64, speed=1.08): {hindi_text}")
        audio, final_sr, _ = infer_process(
            ref_audio_proc,
            ref_text_proc,
            hindi_text,
            model.ema_model,
            model.vocoder,
            mel_spec_type="vocos",
            nfe_step=64,
            cfg_strength=2.2,
            speed=1.08,
            device=device,
        )
        audio_clean = _tighten_silence_and_normalize(audio, sr=int(final_sr), target_peak_dbfs=-1.5)
        out_path = OUT_DIR_V2 / f"path_a_indicf5_v2_{idx:02d}.wav"
        sf.write(str(out_path), audio_clean, samplerate=int(final_sr))
        out_paths.append(out_path)

    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi_gemini.json"
    ref_wav = OUTPUT_DIR / "voice_ref_en_v2.wav"
    ref_txt = OUTPUT_DIR / "voice_ref_en_v2.txt"
    combined_path = OUT_DIR_V2 / "path_a_indicf5_v2_combined.wav"
    out_json = TELEMETRY_DIR / "b5b_indicf5_v2.json"

    with track_stage(
        stage="b5b_tts_indicf5_tuned",
        venv="indicf5",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not has_hf_token():
            tel.status = "blocked"
            tel.error_message = "blocked_missing_hf_token"
            return 0
        if not ab_hi_path.is_file() or not ref_wav.is_file() or not ref_txt.is_file():
            tel.status = "blocked"
            tel.error_message = "Missing Gemini-adapted script or voice_ref_en_v2"
            return 2

        import torch

        ab_items: list[dict[str, Any]] = read_json(ab_hi_path)
        ref_text = ref_txt.read_text(encoding="utf-8").strip()

        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths = _synthesize_batch(ab_items, ref_wav, ref_text, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    reason = f"IndicF5 v2 CUDA failed: {exc}"
                    warnings.warn(reason, RuntimeWarning)
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths = _synthesize_batch(ab_items, ref_wav, ref_text, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            clip_paths = _synthesize_batch(ab_items, ref_wav, ref_text, "cpu")
            tel.device_used = "cpu"

        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=260)
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.extra.update({"nfe_step": 64, "cfg_strength": 2.2, "speed": 1.08, "silence_tighten": True})
        tel.status = "ok"
        print(f"[b5b_indicf5_v2] Done on {tel.device_used}: {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
