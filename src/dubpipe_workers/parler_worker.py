"""Isolated .venvs/parler batch worker for ai4bharat/indic-parler-tts (PRD-00 local winner).

Runs in bfloat16 on CUDA (~2.19 GB VRAM on RTX 3050 4 GB) with automatic CPU fallback on OOM.
Writes each seg_XXX_raw.wav and seg_XXX_raw.meta.json atomically right after synthesis so
mid-run crashes resume cleanly without losing completed segments.
"""

from __future__ import annotations

import math
import os
import re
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

_CLAUSE_SPLIT_RE = re.compile(r"(?<=[।?!,])\s+")


def split_long_text(text: str, max_chars: int = 220) -> list[str]:
    """Split overly long Hindi/Indic lines at sentence or clause boundaries."""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return [cleaned] if cleaned else []

    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(cleaned) if p.strip()]
    chunks: list[str] = []
    cur = ""
    for part in parts:
        candidate = f"{cur} {part}".strip() if cur else part
        if len(candidate) <= max_chars:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            if len(part) <= max_chars:
                cur = part
            else:
                # Hard word-wrap fallback for unpunctuated long strings
                words = part.split()
                sub = ""
                for w in words:
                    cand_w = f"{sub} {w}".strip() if sub else w
                    if len(cand_w) <= max_chars:
                        sub = cand_w
                    else:
                        if sub:
                            chunks.append(sub)
                        sub = w
                cur = sub
    if cur:
        chunks.append(cur)
    return chunks


def resolve_parler_caption(item: dict[str, Any], global_f0_hz: float | None) -> str:
    """Resolve consistent-narrator expressive caption for indic-parler-tts."""
    narrator = "Divya" if (global_f0_hz is not None and global_f0_hz >= 165.0) else "Aman"
    raw_caption = str(item.get("parler_caption") or "").strip()
    if raw_caption:
        if narrator == "Divya" and raw_caption.startswith("Aman "):
            return "Divya " + raw_caption[5:]
        return raw_caption

    emotion = str(item.get("emotion") or "engaging storytelling").replace("_", " ")
    pace = str(item.get("speaking_pace") or "normal")
    pace_phrase = {
        "slow": "measured, unhurried pace",
        "fast": "brisk, energetic pace",
    }.get(pace, "natural storytelling pace")
    return (
        f"{narrator} narrating in a very clear, close-sounding studio recording with no "
        f"background noise, delivering an expressive {emotion} tone at a {pace_phrase}."
    )


def _peak_limit_array(audio: Any, target_peak_dbfs: float = -2.0) -> Any:
    import numpy as np

    arr = np.asarray(audio, dtype=np.float64).squeeze()
    if arr.size == 0:
        return arr
    arr = arr - float(np.mean(arr))
    ceiling = 10.0 ** (target_peak_dbfs / 20.0)
    knee = min(ceiling * 0.92, 10.0 ** (-3.5 / 20.0))
    headroom = max(1e-9, ceiling - knee)
    mag = np.abs(arr)
    above = mag > knee
    if np.any(above):
        arr[above] = np.sign(arr[above]) * (
            knee + headroom * np.tanh((mag[above] - knee) / headroom)
        )
    peak = float(np.max(np.abs(arr)))
    if peak > ceiling and peak > 0.0:
        arr *= ceiling / peak
    return np.clip(arr, -1.0, 1.0).astype(np.float32)


def _write_wav_atomic(path: Path, audio_f32: Any, sr: int) -> None:
    import soundfile as sf

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    sf.write(str(tmp_path), audio_f32, sr, subtype="PCM_24", format="WAV")
    os.replace(tmp_path, path)


def _synthesize_segments_on_device(
    *,
    model_id: str,
    pending_items: list[dict[str, Any]],
    device: str,
    use_bf16: bool,
    target_peak_dbfs: float,
    global_f0_hz: float | None,
    seed: int,
    temperature: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    import numpy as np
    import torch
    from parler_tts import ParlerTTSForConditionalGeneration
    from transformers import AutoTokenizer

    dtype = (
        torch.bfloat16
        if (use_bf16 and device == "cuda" and torch.cuda.is_bf16_supported())
        else torch.float32
    )
    dtype_name = "bfloat16" if dtype == torch.bfloat16 else "float32"

    if device == "cuda":
        reset_cuda_peak()

    model = ParlerTTSForConditionalGeneration.from_pretrained(model_id, torch_dtype=dtype).to(
        device
    )
    model.eval()
    tokenizer = AutoTokenizer.from_pretrained(model_id)
    desc_tokenizer = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)
    sr = int(model.config.sampling_rate)

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    try:
        for item in pending_items:
            seg_id = int(item["segment_id"])
            text = str(item["text"]).strip()
            out_wav = Path(item["out_wav"])
            meta_path = out_wav.with_suffix(".meta.json")
            cache_hash = str(item["cache_hash"])
            description = resolve_parler_caption(item, global_f0_hz)
            chunks = split_long_text(text, max_chars=220)

            try:
                if not chunks:
                    raise ValueError(f"Empty text for segment {seg_id}")
                desc_inputs = desc_tokenizer(description, return_tensors="pt").to(device)
                wave_parts: list[np.ndarray] = []
                gap_samples = int(round(sr * 0.18))

                for c_idx, chunk_text in enumerate(chunks):
                    torch.manual_seed(seed)
                    if device == "cuda":
                        torch.cuda.manual_seed_all(seed)
                    prompt_inputs = tokenizer(chunk_text, return_tensors="pt").to(device)
                    with torch.no_grad():
                        gen = model.generate(
                            input_ids=desc_inputs.input_ids,
                            attention_mask=desc_inputs.attention_mask,
                            prompt_input_ids=prompt_inputs.input_ids,
                            prompt_attention_mask=prompt_inputs.attention_mask,
                            do_sample=True,
                            temperature=temperature,
                        )
                    part = gen.float().cpu().numpy().squeeze()
                    if part.ndim == 0 or part.size == 0:
                        raise RuntimeError(f"Parler generated empty audio for segment {seg_id}")
                    wave_parts.append(part)
                    if c_idx < len(chunks) - 1:
                        wave_parts.append(np.zeros(gap_samples, dtype=np.float32))

                combined = np.concatenate(wave_parts, axis=0)
                limited = _peak_limit_array(combined, target_peak_dbfs=target_peak_dbfs)
                _write_wav_atomic(out_wav, limited, sr)
                raw_duration_ms = int(math.ceil((limited.size / sr) * 1000.0))

                write_response(
                    meta_path,
                    {
                        "segment_id": seg_id,
                        "cache_hash": cache_hash,
                        "sample_rate": sr,
                        "raw_duration_ms": raw_duration_ms,
                    },
                )
                results.append(
                    {
                        "segment_id": seg_id,
                        "wav_path": str(out_wav),
                        "cache_hash": cache_hash,
                        "sample_rate": sr,
                        "raw_duration_ms": raw_duration_ms,
                    }
                )
            except Exception as exc:
                if is_oom_error(exc):
                    raise
                errors.append(
                    {
                        "segment_id": seg_id,
                        "error_message": f"{type(exc).__name__}: {exc}",
                    }
                )
        if device == "cuda":
            torch.cuda.synchronize()
    finally:
        del model
        clear_cuda_memory()

    return results, errors, dtype_name


def main() -> int:
    req_path, res_path = parse_worker_args()
    t0 = time.perf_counter()
    req = read_request(req_path)
    payload = req.get("payload") or {}
    device_pref = str(req.get("device", "auto"))

    model_id = str(payload.get("model_id", "ai4bharat/indic-parler-tts"))
    segments: list[dict[str, Any]] = list(payload.get("segments") or [])
    target_peak_dbfs = float(payload.get("target_peak_dbfs", -2.0))
    global_f0_hz = payload.get("global_f0_hz")
    seed = int(payload.get("seed", 42))
    temperature = float(payload.get("temperature", 0.85))

    fallback_used = False
    fallback_reason: str | None = None
    device_used = "cpu"
    dtype_used = "float32"
    all_results: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []

    try:
        import torch

        try_cuda = device_pref != "cpu" and torch.cuda.is_available()
        completed_ids: set[int] = set()

        if try_cuda:
            try:
                res, errs, dtype_used = _synthesize_segments_on_device(
                    model_id=model_id,
                    pending_items=segments,
                    device="cuda",
                    use_bf16=True,
                    target_peak_dbfs=target_peak_dbfs,
                    global_f0_hz=global_f0_hz,
                    seed=seed,
                    temperature=temperature,
                )
                all_results.extend(res)
                all_errors.extend(errs)
                device_used = "cuda"
                completed_ids = {int(r["segment_id"]) for r in all_results}
            except Exception as exc:
                if is_oom_error(exc) or "cuda" in str(exc).lower():
                    fallback_used = True
                    fallback_reason = f"CUDA Parler failed ({type(exc).__name__}): {exc}"
                    sys_msg = f"[parler_worker] WARNING: {fallback_reason}; falling back to CPU\n"
                    os.write(2, sys_msg.encode("utf-8", errors="ignore"))
                    clear_cuda_memory()
                else:
                    raise

        remaining = [s for s in segments if int(s["segment_id"]) not in completed_ids]
        if remaining and (not try_cuda or fallback_used):
            if device_pref != "cpu" and not try_cuda and not fallback_reason:
                fallback_used = True
                fallback_reason = "CUDA unavailable in .venvs/parler"
            res, errs, dtype_used = _synthesize_segments_on_device(
                model_id=model_id,
                pending_items=remaining,
                device="cpu",
                use_bf16=False,
                target_peak_dbfs=target_peak_dbfs,
                global_f0_hz=global_f0_hz,
                seed=seed,
                temperature=temperature,
            )
            all_results.extend(res)
            all_errors.extend(errs)
            device_used = "cpu"

        status = "ok" if not all_errors else "error"
        err_msg = (
            None
            if not all_errors
            else "; ".join(f"seg {e['segment_id']}: {e['error_message']}" for e in all_errors)
        )
        write_response(
            res_path,
            {
                "status": status,
                "device_used": device_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "peak_vram_mb": get_peak_vram_mb() if device_used == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {},
                "payload": {
                    "model_used": model_id,
                    "dtype": dtype_used,
                    "results": all_results,
                    "errors": all_errors,
                },
                "error_message": err_msg,
            },
        )
        return 0 if not all_errors else 1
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
                "payload": {"model_used": model_id, "results": all_results},
                "error_message": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
