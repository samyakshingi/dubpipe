"""Windows-safe isolated subprocess runner for dubpipe_workers.* modules."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from dubpipe.config import AppConfig
from dubpipe.exceptions import WorkerEnvironmentError, WorkerExecutionError
from dubpipe.models.worker_io import WorkerRequest, WorkerResponse
from dubpipe.utils.paths import get_repo_root, resolve_project_path


def resolve_worker_python(
    venv_name: str,
    venvs_dir: Path | str = ".venvs",
    *,
    repo_root: Path | None = None,
) -> Path:
    """Resolve the python executable inside an isolated uv worker venv."""
    base = resolve_project_path(venvs_dir, repo_root=repo_root)
    venv_path = base / venv_name
    exe = venv_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not exe.is_file():
        raise WorkerEnvironmentError(
            f"Worker environment '{venv_name}' python executable not found at '{exe}'."
        )
    return exe


def _prepend_pythonpath(existing: str | None, extra_dir: Path) -> str:
    extra = str(extra_dir)
    if not existing:
        return extra
    parts = existing.split(os.pathsep)
    if extra in parts:
        return existing
    return os.pathsep.join([extra, existing])


def run_worker(
    worker_name: str,
    venv_name: str,
    job_id: str,
    workspace_dir: Path,
    config: AppConfig,
    payload: dict[str, Any] | None = None,
    *,
    device: Literal["auto", "cuda", "cpu"] | None = None,
    timeout_sec: int | None = None,
    python_executable: Path | None = None,
    repo_root: Path | None = None,
    env_extra: dict[str, str] | None = None,
    pythonpath_extra: list[Path] | None = None,
) -> WorkerResponse:
    """Run an isolated subprocess worker using the JSON request/response contract."""
    root = repo_root or get_repo_root()
    py_exe = python_executable or resolve_worker_python(
        venv_name, config.execution.venvs_dir, repo_root=root
    )
    if not py_exe.is_file():
        raise WorkerEnvironmentError(f"Worker python executable not found: '{py_exe}'")

    io_dir = workspace_dir / "worker_io"
    io_dir.mkdir(parents=True, exist_ok=True)
    call_id = uuid.uuid4().hex[:8]
    req_path = io_dir / f"{worker_name}_{call_id}_req.json"
    res_path = io_dir / f"{worker_name}_{call_id}_res.json"

    request = WorkerRequest(
        job_id=job_id,
        worker_name=worker_name,
        workspace_dir=str(workspace_dir.resolve()),
        device=device or config.execution.device,
        payload=payload or {},
    )
    req_path.write_text(request.model_dump_json(indent=2) + "\n", encoding="utf-8")

    env = os.environ.copy()
    pp = _prepend_pythonpath(env.get("PYTHONPATH"), root / "src")
    if pythonpath_extra:
        for extra_p in reversed(pythonpath_extra):
            pp = _prepend_pythonpath(pp, extra_p)
    env["PYTHONPATH"] = pp
    if env_extra:
        env.update(env_extra)

    module_target = worker_name if "." in worker_name else f"dubpipe_workers.{worker_name}"
    cmd = [
        str(py_exe),
        "-m",
        module_target,
        "--request",
        str(req_path),
        "--response",
        str(res_path),
    ]
    effective_timeout = (
        timeout_sec if timeout_sec is not None else config.execution.worker_timeout_sec
    )

    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerExecutionError(
            worker_name=worker_name,
            returncode=None,
            stderr_tail=f"Timed out after {effective_timeout}s",
        ) from exc

    stderr_tail = "\n".join((proc.stderr or "").splitlines()[-20:])
    response: WorkerResponse | None = None
    if res_path.is_file():
        try:
            raw = json.loads(res_path.read_text(encoding="utf-8"))
            response = WorkerResponse.model_validate(raw)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            raise WorkerExecutionError(
                worker_name=worker_name,
                returncode=proc.returncode,
                stderr_tail=f"Invalid response JSON ({exc}). {stderr_tail}",
            ) from exc

    if proc.returncode != 0:
        raise WorkerExecutionError(
            worker_name=worker_name,
            returncode=proc.returncode,
            stderr_tail=stderr_tail
            or (response.error_message if response and response.error_message else ""),
            response=response,
        )

    if response is None:
        raise WorkerExecutionError(
            worker_name=worker_name,
            returncode=proc.returncode,
            stderr_tail=stderr_tail,
            message=f"Worker '{worker_name}' exited 0 without writing response JSON '{res_path}'.",
        )

    if response.status != "ok":
        raise WorkerExecutionError(
            worker_name=worker_name,
            returncode=proc.returncode,
            stderr_tail=response.error_message or stderr_tail,
            response=response,
            message=f"Worker '{worker_name}' returned status='{response.status}'",
        )

    return response
