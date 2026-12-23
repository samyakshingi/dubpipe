"""b0_preflight_audit.py — Audit OS, GPU, CUDA, system binaries, test reel, and HF_TOKEN."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    PROJECT_ROOT,
    TELEMETRY_DIR,
    TEST_REEL_PATH,
    ensure_output_dirs,
    has_hf_token,
    write_json,
)


def _get_windows_ram_gb() -> tuple[float | None, float | None]:
    if os.name != "nt":
        return None, None

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        total_gb = round(status.ullTotalPhys / (1024**3), 2)
        avail_gb = round(status.ullAvailPhys / (1024**3), 2)
        return total_gb, avail_gb
    return None, None


def _run_first_line(cmd: list[str]) -> str | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        output = (proc.stdout or proc.stderr or "").strip()
        return output.splitlines()[0].strip() if output else None
    except Exception:
        return None


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str == "0/0":
        return None
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            den = float(den_s)
            return round(float(num_s) / den, 3) if den else None
        except ValueError:
            return None
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return None


def _probe_binary(name: str, version_args: list[str]) -> dict[str, object]:
    exe = shutil.which(name)
    return {
        "found": exe is not None,
        "path": exe,
        "version": _run_first_line([exe, *version_args]) if exe else None,
    }


def _probe_gpu() -> dict[str, object]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"nvidia_smi_found": False, "gpus": [], "cuda_umd_version": None}

    query_line = _run_first_line(
        [smi, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"]
    )
    gpus = []
    if query_line:
        proc = subprocess.run(
            [smi, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        for raw_line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in raw_line.split(",")]
            if len(parts) >= 3:
                gpus.append({"name": parts[0], "memory_total": parts[1], "driver_version": parts[2]})

    cuda_ver = None
    smi_full = subprocess.run([smi], capture_output=True, text=True, timeout=10, check=False)
    import re

    m = re.search(r"CUDA(?: UMD)? Version:\s*([0-9.]+)", smi_full.stdout or "")
    if m:
        cuda_ver = m.group(1)

    return {"nvidia_smi_found": True, "gpus": gpus, "cuda_version_reported": cuda_ver}


def _probe_ffmpeg_rubberband_filter() -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    proc = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10, check=False)
    return "rubberband" in (proc.stdout or "")


def _probe_input_reel(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"exists": False, "path": str(path)}

    result: dict[str, object] = {
        "exists": True,
        "path": str(path.relative_to(PROJECT_ROOT)) if path.is_relative_to(PROJECT_ROOT) else str(path),
        "size_bytes": path.stat().st_size,
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        result["ffprobe_error"] = "ffprobe not found on PATH"
        return result

    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        result["ffprobe_error"] = (proc.stderr or "ffprobe failed").strip()
        return result

    data = json.loads(proc.stdout)
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    result["duration_sec"] = round(float(fmt["duration"]), 3) if fmt.get("duration") else None
    result["format_name"] = fmt.get("format_name")
    result["video"] = (
        {
            "codec_name": video_stream.get("codec_name"),
            "width": video_stream.get("width"),
            "height": video_stream.get("height"),
            "fps": _parse_fps(video_stream.get("r_frame_rate") or video_stream.get("avg_frame_rate")),
        }
        if video_stream
        else None
    )
    result["audio"] = (
        {
            "codec_name": audio_stream.get("codec_name"),
            "sample_rate": int(audio_stream["sample_rate"]) if audio_stream.get("sample_rate") else None,
            "channels": audio_stream.get("channels"),
        }
        if audio_stream
        else None
    )
    return result


def main() -> int:
    ensure_output_dirs()
    total_ram_gb, avail_ram_gb = _get_windows_ram_gb()
    disk = shutil.disk_usage(str(PROJECT_ROOT))
    binaries = {
        "uv": _probe_binary("uv", ["--version"]),
        "ffmpeg": _probe_binary("ffmpeg", ["-version"]),
        "ffprobe": _probe_binary("ffprobe", ["-version"]),
        "rubberband": _probe_binary("rubberband", ["--version"]),
        "rubberband-r3": _probe_binary("rubberband-r3", ["--version"]),
    }
    hf_present = has_hf_token()
    reel_info = _probe_input_reel(TEST_REEL_PATH)
    gpu_info = _probe_gpu()

    payload = {
        "stage": "b0_preflight_audit",
        "venv": "system",
        "model_id": "preflight",
        "status": "ok" if reel_info.get("exists") else "blocked",
        "os": {
            "platform": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "python": sys.version,
        },
        "hardware": {
            "ram_total_gb": total_ram_gb,
            "ram_available_gb": avail_ram_gb,
            "disk_free_gb": round(disk.free / (1024**3), 2),
            "gpu": gpu_info,
        },
        "binaries": binaries,
        "ffmpeg_has_librubberband_filter": _probe_ffmpeg_rubberband_filter(),
        "hf_token_present": hf_present,
        "test_reel": reel_info,
        "error_message": None if reel_info.get("exists") else f"Missing prerequisite: {TEST_REEL_PATH}",
    }

    out_path = TELEMETRY_DIR / "b0_preflight.json"
    write_json(out_path, payload)
    print(f"Wrote {out_path}")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
