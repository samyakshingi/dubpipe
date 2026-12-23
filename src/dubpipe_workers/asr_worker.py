"""Isolated .venvs/asr_nllb worker running faster-whisper with CUDA-to-CPU fallback."""

from __future__ import annotations

import os
import sys
import time
import traceback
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


def _transcribe_once(
    *,
    vocals_wav: Path,
    model_name: str,
    device: str,
    compute_type: str,
    vad_filter: bool,
    source_lang: str,
    models_dir: Path,
) -> dict[str, Any]:
    from faster_whisper import WhisperModel

    models_dir.mkdir(parents=True, exist_ok=True)
    if device == "cuda":
        reset_cuda_peak()

    model = WhisperModel(
        model_name,
        device=device,
        compute_type=compute_type,
        download_root=str(models_dir),
    )
    try:
        segments_iter, info = model.transcribe(
            str(vocals_wav),
            language=source_lang,
            vad_filter=vad_filter,
            word_timestamps=True,
            beam_size=5,
            condition_on_previous_text=True,
        )
        raw_segments: list[dict[str, Any]] = []
        for idx, seg in enumerate(segments_iter, start=1):
            text = (seg.text or "").strip()
            s_ms = max(0, int(round(float(seg.start) * 1000)))
            e_ms = max(s_ms + 20, int(round(float(seg.end) * 1000)))
            words: list[dict[str, Any]] = []
            for w in seg.words or []:
                ws = max(0, int(round(float(w.start) * 1000)))
                we = max(ws + 20, int(round(float(w.end) * 1000)))
                words.append(
                    {
                        "word": (w.word or "").strip(),
                        "start_ms": ws,
                        "end_ms": we,
                        "probability": round(float(w.probability), 4),
                    }
                )
            if not text and not words:
                continue
            raw_segments.append(
                {
                    "id": idx,
                    "start_ms": s_ms,
                    "end_ms": e_ms,
                    "text": text,
                    "avg_logprob": round(float(seg.avg_logprob), 4),
                    "no_speech_prob": round(float(seg.no_speech_prob), 4),
                    "words": words,
                }
            )
        result = {
            "language": info.language,
            "language_probability": round(float(info.language_probability), 4),
            "duration_sec": round(float(info.duration), 3),
            "raw_segments": raw_segments,
        }
    finally:
        del model
        clear_cuda_memory()

    return result


def main() -> int:
    req_path, res_path = parse_worker_args()
    t0 = time.perf_counter()
    req = read_request(req_path)
    payload = req.get("payload") or {}
    device_pref = str(req.get("device", "auto"))

    vocals_wav = Path(payload["vocals_raw_wav"])
    out_asr_raw_json = Path(payload["out_asr_raw_json"])
    model_name = str(payload.get("model", "large-v3-turbo"))
    compute_type = str(payload.get("compute_type", "int8"))
    vad_filter = bool(payload.get("vad_filter", True))
    source_lang = str(payload.get("source_lang", "en"))
    models_dir = Path(payload["models_dir"])

    _add_windows_dll_dirs()
    fallback_used = False
    fallback_reason: str | None = None
    device_used = "cpu"
    asr_data: dict[str, Any] | None = None

    try:
        import ctranslate2

        cuda_count = ctranslate2.get_cuda_device_count()
        try_cuda = device_pref != "cpu" and cuda_count > 0

        if try_cuda:
            try:
                asr_data = _transcribe_once(
                    vocals_wav=vocals_wav,
                    model_name=model_name,
                    device="cuda",
                    compute_type=compute_type,
                    vad_filter=vad_filter,
                    source_lang=source_lang,
                    models_dir=models_dir,
                )
                device_used = "cuda"
            except Exception as exc:
                err_low = str(exc).lower()
                if is_oom_error(exc) or any(k in err_low for k in ("cudnn", "cublas", "cuda")):
                    fallback_used = True
                    fallback_reason = f"CUDA ASR failed ({type(exc).__name__}): {exc}"
                    sys.stderr.write(
                        f"[asr_worker] WARNING: {fallback_reason}; falling back to CPU\n"
                    )
                    clear_cuda_memory()
                else:
                    raise

        if asr_data is None:
            if device_pref != "cpu" and not try_cuda and not fallback_reason:
                fallback_used = True
                fallback_reason = "CUDA unavailable for ctranslate2 in .venvs/asr_nllb"
            asr_data = _transcribe_once(
                vocals_wav=vocals_wav,
                model_name=model_name,
                device="cpu",
                compute_type="int8",
                vad_filter=vad_filter,
                source_lang=source_lang,
                models_dir=models_dir,
            )
            device_used = "cpu"

        out_asr_raw_json.parent.mkdir(parents=True, exist_ok=True)
        write_response(out_asr_raw_json, asr_data)

        write_response(
            res_path,
            {
                "status": "ok",
                "device_used": device_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "peak_vram_mb": get_peak_vram_mb() if device_used == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {"asr_raw_json": str(out_asr_raw_json)},
                "payload": {
                    "model_used": model_name,
                    "raw_segment_count": len(asr_data["raw_segments"]),
                    "language": asr_data["language"],
                },
                "error_message": None,
            },
        )
        return 0
    except Exception as exc:
        write_response(
            res_path,
            {
                "status": "error",
                "device_used": device_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "peak_vram_mb": get_peak_vram_mb() if device_used == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {},
                "payload": {"model_used": model_name},
                "error_message": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
