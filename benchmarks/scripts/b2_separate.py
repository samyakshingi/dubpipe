"""b2_separate.py — Separate vocals and BGM/SFX using audio-separator (runs in .venvs/sep)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    MODELS_DIR,
    OUTPUT_DIR,
    TELEMETRY_DIR,
    add_torch_dll_dirs_windows,
    inspect_audio_file,
    is_cuda_oom,
    read_json,
    track_stage,
)

PRIMARY_MODEL = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
FALLBACK_MODEL = "htdemucs.yaml"


def _classify_stems(generated_paths: list[Path]) -> tuple[Path, Path]:
    if len(generated_paths) < 2:
        raise RuntimeError(f"Expected >= 2 stem files from audio-separator, got: {generated_paths}")

    vocals: Path | None = None
    instrumental: Path | None = None
    for p in generated_paths:
        lower = p.name.lower()
        if "(vocals)" in lower or "_vocals" in lower or "vocals." in lower:
            vocals = p
        elif "(instrumental)" in lower or "(no_vocals)" in lower or "other" in lower or "bgm" in lower:
            instrumental = p

    if vocals is None or instrumental is None:
        # Handle Demucs 4-stem output (Vocals + Drums/Bass/Other -> mix non-vocals if needed)
        non_vocals = [p for p in generated_paths if p != vocals]
        if vocals is not None and len(non_vocals) == 1:
            instrumental = non_vocals[0]
        elif vocals is not None and len(non_vocals) > 1:
            return vocals, _mix_non_vocals(non_vocals)
        else:
            raise RuntimeError(f"Could not identify vocals/instrumental stems in: {[p.name for p in generated_paths]}")
    return vocals, instrumental


def _mix_non_vocals(stem_paths: list[Path]) -> Path:
    import numpy as np
    import soundfile as sf

    mixed: np.ndarray | None = None
    sr_ref: int | None = None
    for p in stem_paths:
        data, sr = sf.read(str(p), dtype="float32", always_2d=True)
        if sr_ref is None:
            sr_ref = int(sr)
            mixed = data.copy()
        else:
            if int(sr) != sr_ref:
                raise RuntimeError(f"Stem sample rate mismatch: {p} ({sr} vs {sr_ref})")
            min_len = min(mixed.shape[0], data.shape[0])
            mixed[:min_len] += data[:min_len]
    assert mixed is not None and sr_ref is not None
    peak = float(np.max(np.abs(mixed)))
    if peak > 0.99:
        mixed = mixed * (0.99 / peak)
    out_path = stem_paths[0].parent / "combined_no_vocals.wav"
    sf.write(str(out_path), mixed, sr_ref, subtype="PCM_24")
    return out_path


def _run_separator(model_name: str, input_wav: Path, tmp_dir: Path, use_cpu: bool) -> list[Path]:
    import torch
    from audio_separator.separator import Separator

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    model_cache_dir = MODELS_DIR / "audio_separator"
    model_cache_dir.mkdir(parents=True, exist_ok=True)

    use_autocast = (not use_cpu) and torch.cuda.is_available()
    sep_kwargs: dict[str, object] = {
        "model_file_dir": str(model_cache_dir),
        "output_dir": str(tmp_dir),
        "output_format": "WAV",
        "use_autocast": use_autocast,
        "mdxc_params": {
            "segment_size": 256,
            "override_model_segment_size": False,
            "batch_size": 1,
            "overlap": None,
            "pitch_shift": 0,
        },
        "demucs_params": {
            "segment_size": "Default",
            "shifts": 1,
            "overlap": 0.25,
            "segments_enabled": True,
        },
    }
    separator = Separator(**sep_kwargs)
    separator.load_model(model_filename=model_name)
    out_names = separator.separate(str(input_wav))
    resolved = [Path(name) if Path(name).is_absolute() else tmp_dir / name for name in out_names]
    return [p for p in resolved if p.is_file()]


def _run_single_attempt(args: argparse.Namespace) -> int:
    """Run one isolated separation attempt so CUDA memory/context never leaks across retries."""
    add_torch_dll_dirs_windows()
    source_wav = OUTPUT_DIR / "source_audio.wav"
    vocals_out = OUTPUT_DIR / "vocals_raw.wav"
    bgm_out = OUTPUT_DIR / "bgm_sfx.wav"
    tmp_dir = OUTPUT_DIR / "_sep_tmp"
    attempt_json = Path(args.attempt_json)

    use_cpu = args.device == "cpu"
    with track_stage(
        stage="b2_separate_attempt",
        venv="sep",
        model_id=args.model,
        output_json=attempt_json,
        poll_gpu=not use_cpu,
    ) as tel:
        tel.device_used = "cpu" if use_cpu else "cuda"
        tel.extra["model_used"] = args.model
        generated = _run_separator(args.model, source_wav, tmp_dir, use_cpu=use_cpu)
        vocals_src, bgm_src = _classify_stems(generated)
        shutil.move(str(vocals_src), str(vocals_out))
        shutil.move(str(bgm_src), str(bgm_out))
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tel.output_files = [inspect_audio_file(vocals_out), inspect_audio_file(bgm_out)]
        tel.status = "ok"
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force-cpu", action="store_true")
    parser.add_argument("--model", default=PRIMARY_MODEL)
    parser.add_argument("--single-attempt", action="store_true")
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--attempt-json", default="")
    args = parser.parse_args()

    if args.single_attempt:
        return _run_single_attempt(args)

    add_torch_dll_dirs_windows()
    import torch

    source_wav = OUTPUT_DIR / "source_audio.wav"
    out_json = TELEMETRY_DIR / "b2_separate.json"

    with track_stage(
        stage="b2_separate",
        venv="sep",
        model_id=args.model,
        output_json=out_json,
        poll_gpu=False,
    ) as tel:
        if not source_wav.is_file():
            tel.status = "blocked"
            tel.error_message = f"Missing source audio: {source_wav}"
            return 2

        cuda_available = (not args.force_cpu) and torch.cuda.is_available()
        attempts: list[tuple[str, str]] = []
        if cuda_available:
            attempts.append((args.model, "cuda"))
            if args.model != FALLBACK_MODEL:
                attempts.append((FALLBACK_MODEL, "cuda"))
            attempts.append((FALLBACK_MODEL, "cpu"))
        else:
            attempts.append((args.model if args.force_cpu else FALLBACK_MODEL, "cpu"))

        fallback_reasons: list[str] = []
        attempt_json = OUTPUT_DIR / "_sep_attempt.json"
        succeeded = False
        last_error: str | None = None

        for idx, (model_name, device_label) in enumerate(attempts):
            print(f"[b2_separate] Attempt {idx + 1}/{len(attempts)}: model={model_name}, device={device_label}")
            if attempt_json.exists():
                attempt_json.unlink()

            env = os.environ.copy()
            if device_label == "cpu":
                env["CUDA_VISIBLE_DEVICES"] = ""

            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--single-attempt",
                    "--model",
                    model_name,
                    "--device",
                    device_label,
                    "--attempt-json",
                    str(attempt_json),
                ],
                env=env,
                check=False,
            )

            attempt_data = read_json(attempt_json) if attempt_json.is_file() else {}
            if proc.returncode == 0 and attempt_data.get("status") == "ok":
                tel.model_id = model_name
                tel.device_used = device_label
                tel.peak_vram_mb = attempt_data.get("peak_vram_mb")
                tel.peak_ram_mb = attempt_data.get("peak_ram_mb")
                tel.output_files = attempt_data.get("output_files", [])
                tel.extra.update(attempt_data.get("extra") or {})
                tel.extra["model_used"] = model_name
                tel.extra["attempt_index"] = idx + 1
                if idx > 0 or (not cuda_available and not args.force_cpu):
                    tel.fallback_used = True
                    if not cuda_available and not fallback_reasons:
                        fallback_reasons.append("CUDA unavailable in .venvs/sep")
                    tel.fallback_reason = " | ".join(fallback_reasons)
                succeeded = True
                break

            err_msg = str(attempt_data.get("error_message") or f"exit code {proc.returncode}").splitlines()[0]
            oom_tag = "OOM" if is_cuda_oom(RuntimeError(err_msg)) else "error"
            reason = f"{model_name}@{device_label} failed ({oom_tag}): {err_msg}"
            warnings.warn(reason, RuntimeWarning)
            print(f"[b2_separate] WARNING: {reason}")
            fallback_reasons.append(reason)
            last_error = err_msg

        if attempt_json.exists():
            attempt_json.unlink()

        if not succeeded:
            tel.fallback_used = len(fallback_reasons) > 0
            tel.fallback_reason = " | ".join(fallback_reasons) if fallback_reasons else None
            raise RuntimeError(f"All separation attempts failed. Last error: {last_error}")

        tel.status = "ok"
        print(f"[b2_separate] Done: {tel.model_id} on {tel.device_used} (fallback={tel.fallback_used})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
