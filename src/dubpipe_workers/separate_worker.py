"""Isolated .venvs/sep worker running audio-separator with OOM/CPU fallback.

Pure helper functions (build_attempt_plan, classify_stems, normalize_model_filename)
avoid importing heavy ML libraries so unit tests can import them inside core .venv.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from math import gcd
from pathlib import Path
from typing import Any

from dubpipe_workers.telemetry_helper import (
    clear_cuda_memory,
    get_peak_ram_mb,
    get_peak_vram_mb,
    is_oom_error,
    parse_worker_args,
    read_request,
    reset_cuda_peak,
    write_response,
)

TARGET_SAMPLE_RATE = 48000


def normalize_model_filename(model_name: str) -> str:
    """Normalize shorthand Demucs model names to audio-separator filenames."""
    if model_name == "htdemucs":
        return "htdemucs.yaml"
    return model_name


def build_attempt_plan(
    model: str,
    fallback_model: str,
    device_preference: str,
    cuda_available: bool,
) -> list[tuple[str, str]]:
    """Build ordered (model_filename, device) fallback chain."""
    primary = normalize_model_filename(model)
    fallback = normalize_model_filename(fallback_model)

    plan: list[tuple[str, str]] = []
    if device_preference != "cpu" and cuda_available:
        plan.append((primary, "cuda"))
        if fallback != primary:
            plan.append((fallback, "cuda"))
        plan.append((fallback, "cpu"))
    else:
        plan.append((primary, "cpu"))
        if fallback != primary:
            plan.append((fallback, "cpu"))
    return plan


def classify_stems(stem_paths: list[Path]) -> tuple[Path, list[Path]]:
    """Identify vocal stem and background stem(s) from audio-separator outputs."""
    if len(stem_paths) < 2:
        raise RuntimeError(f"Expected >= 2 stem files from audio-separator, got: {stem_paths}")

    vocals: Path | None = None
    explicit_bgm: list[Path] = []
    other_non_vocals: list[Path] = []

    for path in stem_paths:
        lower = path.name.lower()
        is_no_vocals = "no_vocals" in lower or "no vocals" in lower or "instrumental" in lower
        if ("(vocals)" in lower or "vocals" in lower) and not is_no_vocals:
            vocals = path
        elif is_no_vocals or "(other)" in lower or "_other" in lower or "other." in lower:
            explicit_bgm.append(path)
        else:
            other_non_vocals.append(path)

    if vocals is None:
        names = [p.name for p in stem_paths]
        raise RuntimeError(f"Could not identify vocal stem in audio-separator outputs: {names}")

    # For Demucs 4-stem (vocals, drums, bass, other), mix all non-vocal stems together
    if other_non_vocals:
        bgm_stems = [p for p in stem_paths if p != vocals]
    elif explicit_bgm:
        bgm_stems = explicit_bgm
    else:
        bgm_stems = [p for p in stem_paths if p != vocals]

    if not bgm_stems:
        raise RuntimeError(
            f"Could not identify background stem(s) in: {[p.name for p in stem_paths]}"
        )
    return vocals, bgm_stems


def _to_stereo_float64(data: Any) -> Any:
    import numpy as np

    arr = np.asarray(data, dtype=np.float64)
    if arr.ndim == 1:
        return np.stack([arr, arr], axis=1)
    if arr.shape[1] == 1:
        return np.repeat(arr, 2, axis=1)
    if arr.shape[1] > 2:
        return arr[:, :2]
    return arr


def _resample_audio(data: Any, src_sr: int, dst_sr: int) -> Any:
    if src_sr == dst_sr:
        return data
    from scipy.signal import resample_poly

    factor = gcd(src_sr, dst_sr)
    up = dst_sr // factor
    down = src_sr // factor
    return resample_poly(data, up, down, axis=0)


def mix_and_resample_to_48k_pcm24(
    stem_paths: list[Path],
    out_path: Path,
    target_sr: int = TARGET_SAMPLE_RATE,
) -> None:
    """Mix one or more stems in float64, resample to 48 kHz stereo, write PCM_24 WAV."""
    import numpy as np
    import soundfile as sf

    mixed: np.ndarray | None = None
    src_sr_ref: int | None = None

    for path in stem_paths:
        raw, sr = sf.read(str(path), dtype="float64", always_2d=True)
        stereo = _to_stereo_float64(raw)
        if src_sr_ref is None:
            src_sr_ref = int(sr)
            mixed = stereo.copy()
        else:
            if int(sr) != src_sr_ref:
                stereo = _resample_audio(stereo, int(sr), src_sr_ref)
            min_len = min(mixed.shape[0], stereo.shape[0])
            mixed[:min_len] += stereo[:min_len]

    assert mixed is not None and src_sr_ref is not None
    resampled = _resample_audio(mixed, src_sr_ref, target_sr)
    peak = float(np.max(np.abs(resampled))) if resampled.size else 0.0
    if peak > 0.999:
        resampled = resampled * (0.999 / peak)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_path), resampled, target_sr, subtype="PCM_24")


def _add_windows_dll_dirs() -> None:
    if os.name != "nt":
        return
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    for candidate in [site_packages / "torch" / "lib", *site_packages.glob("nvidia/*/bin")]:
        if candidate.is_dir():
            try:
                os.add_dll_directory(str(candidate))
            except OSError:
                pass


def _run_separator_attempt(
    *,
    source_wav: Path,
    out_vocals: Path,
    out_bgm: Path,
    temp_dir: Path,
    models_dir: Path,
    model_filename: str,
    device: str,
    fp16: bool,
) -> dict[str, Any]:
    """Execute one isolated separation attempt inside this process."""
    t0 = time.perf_counter()
    _add_windows_dll_dirs()
    import torch
    from audio_separator.separator import Separator

    if temp_dir.exists():
        shutil.rmtree(temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    if device == "cuda":
        reset_cuda_peak()

    use_autocast = (device == "cuda") and fp16 and torch.cuda.is_available()
    sig_params = inspect.signature(Separator.__init__).parameters
    candidate_kwargs: dict[str, Any] = {
        "model_file_dir": str(models_dir),
        "output_dir": str(temp_dir),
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
    sep_kwargs = {k: v for k, v in candidate_kwargs.items() if k in sig_params}

    separator = Separator(**sep_kwargs)
    try:
        separator.load_model(model_filename=model_filename)
        out_names = separator.separate(str(source_wav))
        resolved = [Path(n) if Path(n).is_absolute() else temp_dir / n for n in out_names]
        generated = [p for p in resolved if p.is_file() and p.stat().st_size > 0]
        vocals_src, bgm_srcs = classify_stems(generated)
        mix_and_resample_to_48k_pcm24([vocals_src], out_vocals, TARGET_SAMPLE_RATE)
        mix_and_resample_to_48k_pcm24(bgm_srcs, out_bgm, TARGET_SAMPLE_RATE)
    finally:
        del separator
        clear_cuda_memory()

    if out_vocals.is_file() and out_bgm.is_file() and temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)

    return {
        "status": "ok",
        "device_used": device,
        "peak_vram_mb": get_peak_vram_mb() if device == "cuda" else None,
        "peak_ram_mb": get_peak_ram_mb(),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "artifacts": {
            "vocals_raw_wav": str(out_vocals),
            "bgm_sfx_wav": str(out_bgm),
        },
        "payload": {"model_used": model_filename},
        "error_message": None,
    }


def _run_internal_attempt_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--internal-attempt", action="store_true")
    parser.add_argument("--attempt-req", required=True)
    parser.add_argument("--attempt-res", required=True)
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    req = json.loads(Path(args.attempt_req).read_text(encoding="utf-8"))
    res_path = Path(args.attempt_res)
    try:
        result = _run_separator_attempt(
            source_wav=Path(req["source_audio_wav"]),
            out_vocals=Path(req["out_vocals_wav"]),
            out_bgm=Path(req["out_bgm_wav"]),
            temp_dir=Path(req["temp_dir"]),
            models_dir=Path(req["models_dir"]),
            model_filename=req["model_filename"],
            device=req["device"],
            fp16=bool(req.get("fp16", True)),
        )
        write_response(res_path, result)
        return 0
    except Exception as exc:
        write_response(
            res_path,
            {
                "status": "error",
                "device_used": req["device"],
                "peak_vram_mb": get_peak_vram_mb() if req["device"] == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {},
                "payload": {"model_used": req["model_filename"], "is_oom": is_oom_error(exc)},
                "error_message": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            },
        )
        return 1


def main() -> int:
    if "--internal-attempt" in sys.argv:
        return _run_internal_attempt_cli(sys.argv[1:])

    req_path, res_path = parse_worker_args()
    t0 = time.perf_counter()
    req = read_request(req_path)
    payload = req.get("payload") or {}
    device_pref = str(req.get("device", "auto"))

    source_wav = Path(payload["source_audio_wav"])
    out_vocals = Path(payload["out_vocals_wav"])
    out_bgm = Path(payload["out_bgm_wav"])
    temp_dir = Path(payload["temp_dir"])
    models_dir = Path(payload["models_dir"])
    model = str(payload["model"])
    fallback_model = str(payload["fallback_model"])
    fp16 = bool(payload.get("fp16", True))

    _add_windows_dll_dirs()
    try:
        import torch

        cuda_available = torch.cuda.is_available()
    except Exception:
        cuda_available = False

    plan = build_attempt_plan(model, fallback_model, device_pref, cuda_available)
    fallback_reasons: list[str] = []
    if device_pref != "cpu" and not cuda_available:
        fallback_reasons.append("CUDA unavailable in .venvs/sep; running on CPU")

    attempt_req_path = temp_dir.parent / "_sep_attempt_req.json"
    attempt_res_path = temp_dir.parent / "_sep_attempt_res.json"
    last_error = "No separation attempts executed"

    for idx, (model_filename, device_label) in enumerate(plan):
        attempt_req_path.parent.mkdir(parents=True, exist_ok=True)
        if attempt_res_path.exists():
            attempt_res_path.unlink()

        attempt_req_path.write_text(
            json.dumps(
                {
                    "source_audio_wav": str(source_wav),
                    "out_vocals_wav": str(out_vocals),
                    "out_bgm_wav": str(out_bgm),
                    "temp_dir": str(temp_dir),
                    "models_dir": str(models_dir),
                    "model_filename": model_filename,
                    "device": device_label,
                    "fp16": fp16,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        # Isolate each attempt in a child process so CUDA/ORT state never leaks to CPU fallback
        env = os.environ.copy()
        if device_label == "cpu":
            env["CUDA_VISIBLE_DEVICES"] = ""

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "dubpipe_workers.separate_worker",
                "--internal-attempt",
                "--attempt-req",
                str(attempt_req_path),
                "--attempt-res",
                str(attempt_res_path),
            ],
            env=env,
            check=False,
        )

        attempt_res: dict[str, Any] = {}
        if attempt_res_path.is_file():
            try:
                attempt_res = json.loads(attempt_res_path.read_text(encoding="utf-8"))
            except Exception:
                attempt_res = {}

        if proc.returncode == 0 and attempt_res.get("status") == "ok":
            if attempt_req_path.exists():
                attempt_req_path.unlink()
            if attempt_res_path.exists():
                attempt_res_path.unlink()

            fallback_used = idx > 0 or bool(fallback_reasons)
            write_response(
                res_path,
                {
                    "status": "ok",
                    "device_used": attempt_res.get("device_used", device_label),
                    "fallback_used": fallback_used,
                    "fallback_reason": " | ".join(fallback_reasons) if fallback_reasons else None,
                    "peak_vram_mb": attempt_res.get("peak_vram_mb"),
                    "peak_ram_mb": max(
                        float(attempt_res.get("peak_ram_mb") or 0.0), get_peak_ram_mb()
                    ),
                    "elapsed_sec": round(time.perf_counter() - t0, 2),
                    "artifacts": attempt_res.get("artifacts") or {},
                    "payload": attempt_res.get("payload") or {"model_used": model_filename},
                    "error_message": None,
                },
            )
            return 0

        err_text = str(attempt_res.get("error_message") or f"exit code {proc.returncode}")
        first_line = err_text.splitlines()[0][:300]
        is_oom = bool((attempt_res.get("payload") or {}).get("is_oom")) or is_oom_error(
            RuntimeError(first_line)
        )
        tag = "OOM" if is_oom else "error"
        reason = f"{model_filename}@{device_label} failed ({tag}): {first_line}"
        sys.stderr.write(f"[separate_worker] WARNING: {reason}\n")
        fallback_reasons.append(reason)
        last_error = err_text

    if attempt_req_path.exists():
        attempt_req_path.unlink()
    if attempt_res_path.exists():
        attempt_res_path.unlink()

    write_response(
        res_path,
        {
            "status": "error",
            "device_used": None,
            "fallback_used": len(fallback_reasons) > 0,
            "fallback_reason": " | ".join(fallback_reasons) if fallback_reasons else None,
            "peak_vram_mb": None,
            "peak_ram_mb": get_peak_ram_mb(),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "artifacts": {},
            "payload": {},
            "error_message": last_error,
        },
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
