"""Shared telemetry, path, and audio inspection helpers for PRD-00 benchmarks."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS_DIR = PROJECT_ROOT / "benchmarks"
INPUT_DIR = BENCHMARKS_DIR / "input"
OUTPUT_DIR = BENCHMARKS_DIR / "output"
TELEMETRY_DIR = OUTPUT_DIR / "telemetry"
AB_AUDIO_DIR = OUTPUT_DIR / "ab_audio"
MODELS_DIR = BENCHMARKS_DIR / "models"
VENVS_DIR = PROJECT_ROOT / ".venvs"
TEST_REEL_PATH = INPUT_DIR / "test_reel.mp4"


def ensure_output_dirs() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
    AB_AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def has_hf_token() -> bool:
    """Return True if a Hugging Face token exists locally without ever exposing its value."""
    for env_name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HF_TOKEN_PATH"):
        if env_name == "HF_TOKEN_PATH":
            token_path_str = os.environ.get(env_name, "").strip()
            if token_path_str and Path(token_path_str).is_file():
                return True
        elif os.environ.get(env_name, "").strip():
            return True
    default_token_path = Path.home() / ".cache" / "huggingface" / "token"
    if default_token_path.is_file():
        try:
            return len(default_token_path.read_text(encoding="utf-8").strip()) > 0
        except OSError:
            return False
    return False


def get_worker_python(venv_name: str) -> Path:
    venv_dir = VENVS_DIR / venv_name
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def query_nvidia_smi_used_mb() -> float | None:
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        first_line = proc.stdout.strip().splitlines()[0].strip()
        return round(float(first_line), 1)
    except Exception:
        return None


def _get_process_ram_mb() -> float | None:
    try:
        import psutil  # type: ignore[import-not-found]

        mem = psutil.Process().memory_info()
        # peak_wset exists on Windows and captures OS-reported peak working set
        rss_bytes = getattr(mem, "peak_wset", mem.rss)
        return round(rss_bytes / (1024 * 1024), 1)
    except Exception:
        return None


def _get_current_rss_mb() -> float | None:
    try:
        import psutil  # type: ignore[import-not-found]

        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def inspect_audio_file(path: Path) -> dict[str, Any]:
    """Inspect duration, sample rate, and peak dBFS of an audio file."""
    info: dict[str, Any] = {
        "path": str(path.relative_to(PROJECT_ROOT)) if path.is_relative_to(PROJECT_ROOT) else str(path),
        "duration_sec": None,
        "sample_rate": None,
        "peak_dbfs": None,
    }
    if not path.is_file():
        return info

    try:
        import numpy as np  # type: ignore[import-not-found]
        import soundfile as sf  # type: ignore[import-not-found]

        meta = sf.info(str(path))
        info["duration_sec"] = round(float(meta.duration), 3)
        info["sample_rate"] = int(meta.samplerate)
        peak = 0.0
        with sf.SoundFile(str(path)) as f:
            while True:
                block = f.read(65536, dtype="float32", always_2d=True)
                if block.size == 0:
                    break
                block_peak = float(np.max(np.abs(block)))
                if block_peak > peak:
                    peak = block_peak
        if peak > 0.0:
            info["peak_dbfs"] = round(20.0 * math.log10(peak), 2)
        else:
            info["peak_dbfs"] = -120.0
        return info
    except Exception:
        pass

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=sample_rate,duration:format=duration",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            stream = (parsed.get("streams") or [{}])[0]
            fmt = parsed.get("format") or {}
            sr = stream.get("sample_rate")
            dur = stream.get("duration") or fmt.get("duration")
            if sr is not None:
                info["sample_rate"] = int(sr)
            if dur is not None:
                info["duration_sec"] = round(float(dur), 3)
        except Exception:
            pass
    return info


def is_cuda_oom(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    if "out of memory" in msg or "outofmemory" in msg:
        return True
    if "cuda error" in msg and ("memory" in msg or "alloc" in msg):
        return True
    if "cublas_status_alloc_failed" in msg or "cudnn_status_alloc_failed" in msg:
        return True
    if "bfc_arena" in msg or "failed to allocate memory" in msg:
        return True
    try:
        import torch  # type: ignore[import-not-found]

        if isinstance(exc, torch.cuda.OutOfMemoryError):
            return True
    except Exception:
        pass
    return False


def clear_cuda_cache() -> None:
    import gc

    gc.collect()
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except Exception:
        pass


def reset_cuda_peak_stats() -> None:
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass


def get_cuda_peak_allocated_mb() -> float | None:
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            return round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)
    except Exception:
        pass
    return None


@dataclass
class StageTelemetry:
    stage: str
    venv: str
    model_id: str
    status: str = "error"
    device_used: str = "cpu"
    fallback_used: bool = False
    fallback_reason: str | None = None
    peak_vram_mb: float | None = None
    peak_ram_mb: float | None = None
    elapsed_sec: float = 0.0
    output_files: list[dict[str, Any]] = field(default_factory=list)
    error_message: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _PeakMonitor:
    """Background thread polling process RSS and nvidia-smi GPU memory."""

    def __init__(self, interval_sec: float = 0.2, poll_gpu: bool = True) -> None:
        self.interval_sec = interval_sec
        self.poll_gpu = poll_gpu
        self.stop_event = threading.Event()
        self.peak_rss_mb: float = 0.0
        self.peak_gpu_used_mb: float = 0.0
        self.thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self.stop_event.is_set():
            rss = _get_current_rss_mb()
            if rss is not None and rss > self.peak_rss_mb:
                self.peak_rss_mb = rss
            if self.poll_gpu:
                gpu = query_nvidia_smi_used_mb()
                if gpu is not None and gpu > self.peak_gpu_used_mb:
                    self.peak_gpu_used_mb = gpu
            self.stop_event.wait(self.interval_sec)

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)


@contextmanager
def track_stage(
    *,
    stage: str,
    venv: str,
    model_id: str,
    output_json: Path,
    poll_gpu: bool = True,
) -> Iterator[StageTelemetry]:
    ensure_output_dirs()
    record = StageTelemetry(stage=stage, venv=venv, model_id=model_id)
    reset_cuda_peak_stats()
    monitor = _PeakMonitor(interval_sec=0.2, poll_gpu=poll_gpu)
    monitor.start()
    t0 = time.perf_counter()
    try:
        yield record
        if record.status not in ("ok", "blocked", "error"):
            record.status = "ok"
    except Exception as exc:
        record.status = "error"
        record.error_message = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        raise
    finally:
        record.elapsed_sec = round(time.perf_counter() - t0, 2)
        monitor.stop()
        os_peak_ram = _get_process_ram_mb()
        measured_ram = None
        if os_peak_ram is not None:
            measured_ram = round(max(os_peak_ram, monitor.peak_rss_mb), 1)
        elif monitor.peak_rss_mb > 0:
            measured_ram = round(monitor.peak_rss_mb, 1)
        if measured_ram is not None:
            if record.peak_ram_mb is None:
                record.peak_ram_mb = measured_ram
            else:
                record.peak_ram_mb = round(max(record.peak_ram_mb, measured_ram), 1)

        if record.device_used == "cuda":
            if record.peak_vram_mb is None:
                torch_peak = get_cuda_peak_allocated_mb()
                if torch_peak is not None:
                    record.peak_vram_mb = torch_peak
        else:
            record.peak_vram_mb = None

        if monitor.peak_gpu_used_mb > 0:
            record.extra.setdefault("peak_gpu_used_nvidia_smi_mb", round(monitor.peak_gpu_used_mb, 1))

        write_json(output_json, record.to_dict())


def concat_wavs_with_silence(
    wav_paths: list[Path],
    output_path: Path,
    silence_ms: int = 350,
) -> Path:
    """Concatenate WAV clips with silence gaps using numpy + soundfile."""
    import numpy as np  # type: ignore[import-not-found]
    import soundfile as sf  # type: ignore[import-not-found]

    if not wav_paths:
        raise ValueError("No WAV files provided to concatenate.")

    segments: list[np.ndarray] = []
    target_sr: int | None = None
    for idx, wav_path in enumerate(wav_paths):
        data, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
        if target_sr is None:
            target_sr = int(sr)
        elif int(sr) != target_sr:
            raise ValueError(f"Sample rate mismatch: {wav_path} has {sr} Hz, expected {target_sr} Hz")
        # Convert to mono if needed so combined clip is consistent
        if data.shape[1] > 1:
            mono = data.mean(axis=1, keepdims=False)
        else:
            mono = data[:, 0]
        segments.append(mono)
        if idx < len(wav_paths) - 1 and silence_ms > 0:
            gap_samples = int(round(target_sr * (silence_ms / 1000.0)))
            segments.append(np.zeros(gap_samples, dtype=np.float32))

    combined = np.concatenate(segments, axis=0)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(output_path), combined, samplerate=target_sr)
    return output_path


def add_torch_dll_dirs_windows() -> None:
    """Expose torch/nvidia pip wheel DLL directories on Windows for CTranslate2/ORT."""
    if os.name != "nt":
        return
    import sys

    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    candidates = [site_packages / "torch" / "lib"]
    nvidia_dir = site_packages / "nvidia"
    if nvidia_dir.is_dir():
        candidates.extend(nvidia_dir.glob("*/bin"))
    for candidate in candidates:
        if candidate.is_dir():
            try:
                os.add_dll_directory(str(candidate))
            except OSError:
                pass
