"""b7b_tts_chatterbox_vc_tuned.py — Tuned Path B2 (ChatterboxVC) with clean ref + headroom limiting."""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    clear_cuda_cache,
    concat_wavs_with_silence,
    inspect_audio_file,
    is_cuda_oom,
    reset_cuda_peak_stats,
    track_stage,
)

MODEL_ID = "chatterbox-tts/ChatterboxVC"
OUT_DIR_V2 = OUTPUT_DIR / "ab_audio_v2"


def _limit_peak(wav_np, target_peak_dbfs: float = -1.5):
    import numpy as np

    arr = np.asarray(wav_np, dtype=np.float32).squeeze()
    arr = arr - float(np.mean(arr))
    peak = float(np.max(np.abs(arr)))
    if peak > 1e-6:
        arr = arr * ((10.0 ** (target_peak_dbfs / 20.0)) / peak)
    return arr.astype(np.float32)


def _convert_batch(source_clips: list[Path], target_voice: Path, device: str) -> tuple[list[Path], int]:
    import soundfile as sf
    import torch
    from chatterbox.vc import ChatterboxVC

    vc = ChatterboxVC.from_pretrained(device)
    sr = int(vc.sr)
    out_paths: list[Path] = []
    for idx, src_wav in enumerate(source_clips, start=1):
        print(f"[b7b_vc_v2] Converting clip {idx} on {device}: {src_wav.name}")
        wav = vc.generate(audio=str(src_wav), target_voice_path=str(target_voice))
        wav_clean = _limit_peak(wav.detach().cpu().numpy(), target_peak_dbfs=-1.5)
        out_path = OUT_DIR_V2 / f"path_b_parler_vc_v2_{idx:02d}.wav"
        sf.write(str(out_path), wav_clean, sr)
        out_paths.append(out_path)
    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths, sr


def main() -> int:
    ref_wav = OUTPUT_DIR / "voice_ref_en_v2.wav"
    source_clips = sorted(OUT_DIR_V2.glob("path_b1_parler_v2_0*.wav"))
    combined_path = OUT_DIR_V2 / "path_b_parler_vc_v2_combined.wav"
    out_json = TELEMETRY_DIR / "b7b_chatterbox_vc_v2.json"

    with track_stage(
        stage="b7b_tts_chatterbox_vc_tuned",
        venv="chatterbox",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not ref_wav.is_file() or not source_clips:
            tel.status = "blocked"
            tel.error_message = "Missing voice_ref_en_v2.wav or path_b1_parler_v2_0*.wav"
            return 2

        import torch

        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths, sr = _convert_batch(source_clips, ref_wav, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    warnings.warn(str(exc), RuntimeWarning)
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = str(exc)
                    clip_paths, sr = _convert_batch(source_clips, ref_wav, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            clip_paths, sr = _convert_batch(source_clips, ref_wav, "cpu")
            tel.device_used = "cpu"

        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=260)
        tel.extra.update({"sample_rate": sr, "target_peak_dbfs": -1.5, "watermark_note": "Resemble AI PerTh active"})
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.status = "ok"
        print(f"[b7b_vc_v2] Done on {tel.device_used}: {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
