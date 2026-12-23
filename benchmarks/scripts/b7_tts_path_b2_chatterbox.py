"""b7_tts_path_b2_chatterbox.py — Path B2 timbre transfer via ChatterboxVC (.venvs/chatterbox)."""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    AB_AUDIO_DIR,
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


def _convert_batch(source_clips: list[Path], target_voice: Path, device: str) -> tuple[list[Path], int]:
    import soundfile as sf
    import torch
    import torchaudio as ta
    from chatterbox.vc import ChatterboxVC

    vc = ChatterboxVC.from_pretrained(device)
    sr = int(vc.sr)
    out_paths: list[Path] = []
    for idx, src_wav in enumerate(source_clips, start=1):
        print(f"[b7_chatterbox] Converting clip {idx} on {device}: {src_wav.name}")
        wav = vc.generate(audio=str(src_wav), target_voice_path=str(target_voice))
        wav_cpu = wav.detach().cpu()
        if wav_cpu.ndim == 1:
            wav_cpu = wav_cpu.unsqueeze(0)
        out_path = AB_AUDIO_DIR / f"path_b_parler_vc_{idx:02d}.wav"
        try:
            ta.save(str(out_path), wav_cpu, sr)
        except Exception:
            # Fallback to soundfile if torchaudio backend lacks writer (e.g. torchcodec)
            sf.write(str(out_path), wav_cpu.numpy().T, sr)
        out_paths.append(out_path)
    if device == "cuda":
        torch.cuda.synchronize()
    return out_paths, sr


def main() -> int:
    ref_wav = OUTPUT_DIR / "voice_ref_en.wav"
    source_clips = sorted(AB_AUDIO_DIR.glob("path_b1_parler_*.wav"))
    combined_path = AB_AUDIO_DIR / "path_b_parler_vc_combined.wav"
    out_json = TELEMETRY_DIR / "b7_path_b2_chatterbox.json"

    with track_stage(
        stage="b7_tts_path_b2_chatterbox",
        venv="chatterbox",
        model_id=MODEL_ID,
        output_json=out_json,
    ) as tel:
        if not ref_wav.is_file() or not source_clips:
            tel.status = "blocked"
            tel.error_message = "Missing voice_ref_en.wav or path_b1_parler_*.wav clips"
            return 2

        import torch

        device = "cuda" if torch.cuda.is_available() else "cpu"
        clip_paths: list[Path]
        sr: int

        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                clip_paths, sr = _convert_batch(source_clips, ref_wav, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                if is_cuda_oom(exc) or "cuda" in str(exc).lower():
                    reason = f"ChatterboxVC CUDA failed ({'OOM' if is_cuda_oom(exc) else type(exc).__name__}): {exc}"
                    warnings.warn(reason, RuntimeWarning)
                    print(f"[b7_chatterbox] WARNING: {reason}; falling back to CPU")
                    clear_cuda_cache()
                    tel.fallback_used = True
                    tel.fallback_reason = reason
                    clip_paths, sr = _convert_batch(source_clips, ref_wav, "cpu")
                    tel.device_used = "cpu"
                else:
                    raise
        else:
            tel.fallback_used = True
            tel.fallback_reason = "CUDA unavailable in .venvs/chatterbox"
            clip_paths, sr = _convert_batch(source_clips, ref_wav, "cpu")
            tel.device_used = "cpu"

        concat_wavs_with_silence(clip_paths, combined_path, silence_ms=350)
        tel.extra["sample_rate"] = sr
        tel.extra["watermark_note"] = "Embeds Resemble AI PerTh audio watermark"
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.status = "ok"
        print(f"[b7_chatterbox] Done on {tel.device_used} (fallback={tel.fallback_used}): {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
