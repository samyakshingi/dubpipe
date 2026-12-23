"""Standalone worker telemetry & JSON IPC helper (stdlib + psutil + lazy torch only)."""

from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
from typing import Any

import psutil


def parse_worker_args() -> tuple[Path, Path]:
    """Parse --request and --response JSON paths for any dubpipe_workers module."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True, help="Path to WorkerRequest JSON file")
    parser.add_argument("--response", required=True, help="Path to WorkerResponse JSON file")
    args = parser.parse_args()
    return Path(args.request), Path(args.response)


def read_request(req_path: Path) -> dict[str, Any]:
    return json.loads(req_path.read_text(encoding="utf-8"))


def write_response(res_path: Path, payload: dict[str, Any]) -> None:
    """Write WorkerResponse JSON atomically via temp file + os.replace."""
    res_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = res_path.with_suffix(res_path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, res_path)


def get_peak_ram_mb() -> float:
    """Return peak process RAM in MB (peak_wset on Windows when available)."""
    mem = psutil.Process().memory_info()
    peak_bytes = getattr(mem, "peak_wset", mem.rss)
    return round(peak_bytes / (1024 * 1024), 1)


def reset_cuda_peak() -> None:
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass


def get_peak_vram_mb() -> float | None:
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            return round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)
    except Exception:
        pass
    return None


def clear_cuda_memory() -> None:
    gc.collect()
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except Exception:
        pass


def is_oom_error(exc: BaseException) -> bool:
    """Detect PyTorch CUDA OOM, CUDA allocation failures, and ONNX BFCArena OOM."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    markers = (
        "out of memory",
        "outofmemory",
        "cuda error",
        "cublas_status_alloc_failed",
        "cudnn_status_alloc_failed",
        "bfcarena",
        "bfc_arena",
        "failed to allocate memory",
    )
    if any(marker in msg for marker in markers):
        return True
    try:
        import torch  # type: ignore[import-not-found]

        if isinstance(exc, torch.cuda.OutOfMemoryError):
            return True
    except Exception:
        pass
    return False
