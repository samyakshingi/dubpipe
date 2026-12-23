"""Safe list-args wrappers around ffmpeg and ffprobe (never shell=True)."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dubpipe.exceptions import MissingBinaryError


def check_binary(name: str) -> Path:
    """Return the resolved executable path or raise MissingBinaryError."""
    resolved = shutil.which(name)
    if resolved is None:
        raise MissingBinaryError(f"Required binary not found on PATH: '{name}'")
    return Path(resolved)


def get_binary_version(name: str) -> str | None:
    """Return the first line of version output for a binary, or None if missing."""
    resolved = shutil.which(name)
    if resolved is None:
        return None
    flag = "-version" if Path(resolved).stem.lower() in ("ffmpeg", "ffprobe") else "--version"
    try:
        proc = subprocess.run(
            [resolved, flag],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0].strip() if out else None
    except OSError:
        return None


def run_ffmpeg(
    args: Sequence[str | Path],
    *,
    binary: str = "ffmpeg",
    overwrite: bool = True,
    timeout_sec: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke ffmpeg safely with list arguments (never shell strings)."""
    exe = check_binary(binary)
    cmd = [str(exe)]
    if overwrite:
        cmd.append("-y")
    cmd.extend(str(a) for a in args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=True,
    )


def run_ffprobe_json(
    media_path: Path,
    *,
    binary: str = "ffprobe",
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Probe media streams and container format as JSON."""
    exe = check_binary(binary)
    cmd = [
        str(exe),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=True,
    )
    return json.loads(proc.stdout)
