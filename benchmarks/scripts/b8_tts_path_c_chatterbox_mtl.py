"""b8_tts_path_c_chatterbox_mtl.py — Path C: Direct Hindi cloning via ChatterboxMultilingualTTS (.venvs/chatterbox)."""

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

MODEL_ID = "chatterbox-tts/ChatterboxMultilingualTTS"
OUT_DIR_V2 = OUTPUT_DIR / "ab_audio_v2"


def _limit_peak(wav_np, sr: int, target_peak_dbfs: float = -1.5):
    import numpy as np

    arr = np.asarray(wav_np, dtype=np.float32).squeeze()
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


def _synthesize_presets(ab_items: list[dict[str, Any]], ref_wav: Path, device: str) -> tuple[list[Path], int]:
    import soundfile as sf
    import torch
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS

    OUT_DIR_V2.mkdir(parents=True, exist_ok=True)
    mtl = ChatterboxMultilingualTTS.from_pretrained(device)
    sr = int(mtl.sr)

    all_paths: list[Path] = []
    # Two presets: clean Hindi accent (cfg=0.0) vs stronger voice adherence (cfg=0.35)
    presets = [
        ("path_c1_mtl_clean_hi", 0.0, 0.72),
        ("path_c2_mtl_morevoice", 0.35, 0.65),
    ]
    for prefix, cfg_weight, default_exag in presets:
        clip_paths: list[Path] = []
        for item in ab_items:
            idx = int(item["id"])
            hindi_text = item["text_hi"]
            exag = max(0.55, min(0.78, float(item.get("exaggeration", default_exag))))
            print(f"[b8_mtl] {prefix} #{idx} (cfg={cfg_weight}, exag={exag:.2f}): {hindi_text}")
            wav = mtl.generate(
                text=hindi_text,
                language_id="hi",
                audio_prompt_path=str(ref_wav),
                exaggeration=exag,
                cfg_weight=cfg_weight,
                temperature=0.72,
                repetition_penalty=2.0,
            )
            wav_clean = _limit_peak(wav.detach().cpu().numpy(), sr, target_peak_dbfs=-1.5)
            out_path = OUT_DIR_V2 / f"{prefix}_{idx:02d}.wav"
            sf.write(str(out_path), wav_clean, sr)
            clip_paths.append(out_path)
            all_paths.append(out_path)

        combined_path = OUT_DIR_V2 / f"{prefix}_combined.wav"
        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=260)
        all_paths.append(combined_path)

    if device == "cuda":
        torch.cuda.synchronize()
    return all_paths, sr


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi_gemini.json"
    ref_wav = OUTPUT_DIR / "voice_ref_en_v2.wav"
    out_json = TELEMETRY_DIR / "b8_path_c_chatterbox_mtl.json"

    with track_stage(
        stage="b8_tts_path_c_chatterbox_mtl",
        venv="chatterbox",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not ab_hi_path.is_file() or not ref_wav.is_file():
            tel.status = "blocked"
            tel.error_message = "Missing ab_test_sentences_hi_gemini.json or voice_ref_en_v2.wav"
            return 2

        import torch

        ab_items: list[dict[str, Any]] = read_json(ab_hi_path)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                out_paths, sr = _synthesize_presets(ab_items, ref_wav, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    warnings.warn(str(exc), RuntimeWarning)
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = str(exc)
                    out_paths, sr = _synthesize_presets(ab_items, ref_wav, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            out_paths, sr = _synthesize_presets(ab_items, ref_wav, "cpu")
            tel.device_used = "cpu"

        tel.extra.update(
            {
                "sample_rate": sr,
                "presets": ["c1: cfg=0.0 clean Hindi", "c2: cfg=0.35 stronger voice"],
                "watermark_note": "Resemble AI PerTh active",
            }
        )
        tel.output_files = [inspect_audio_file(p) for p in out_paths]
        tel.status = "ok"
        print(f"[b8_mtl] Done on {tel.device_used}: {len(out_paths)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
