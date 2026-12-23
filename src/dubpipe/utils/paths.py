"""Cross-platform path helpers for DubPipe (strictly pathlib.Path)."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def get_repo_root() -> Path:
    """Resolve the repository root from src/dubpipe/utils/paths.py."""
    return Path(__file__).resolve().parents[3]


def resolve_project_path(raw_path: str | Path, repo_root: Path | None = None) -> Path:
    """Resolve relative paths against repo root while leaving absolute paths intact."""
    path = Path(raw_path)
    if path.is_absolute():
        return path
    root = repo_root or get_repo_root()
    return (root / path).resolve()


def make_job_id(input_video: Path) -> str:
    """Create a filesystem-safe unique job identifier."""
    stem = _SLUG_RE.sub("_", input_video.stem).strip("_")[:32] or "job"
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{stem}"


def get_workspace_dir(workspaces_dir: Path, job_id: str) -> Path:
    return workspaces_dir / job_id


def get_manifest_path(workspace_dir: Path) -> Path:
    return workspace_dir / "manifest.json"
