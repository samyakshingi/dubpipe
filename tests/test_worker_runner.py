"""Tests for isolated subprocess worker runner using tests/fixtures/mock_worker.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dubpipe.config import load_config
from dubpipe.exceptions import WorkerEnvironmentError, WorkerExecutionError
from dubpipe.pipeline.worker_runner import resolve_worker_python, run_worker
from dubpipe.utils.paths import get_repo_root


def test_worker_runner_roundtrip_ok(tmp_path: Path) -> None:
    cfg = load_config()
    root = get_repo_root()
    resp = run_worker(
        worker_name="tests.fixtures.mock_worker",
        venv_name="unused",
        job_id="job_test",
        workspace_dir=tmp_path,
        config=cfg,
        payload={"mode": "ok", "hello": "world"},
        python_executable=Path(sys.executable),
        repo_root=root,
        pythonpath_extra=[root],
    )
    assert resp.status == "ok"
    assert resp.device_used == "cpu"
    assert resp.fallback_used is True
    assert resp.payload["echo"]["hello"] == "world"
    assert resp.payload["job_id"] == "job_test"
    assert "dummy_wav" in resp.artifacts


def test_worker_runner_missing_venv_raises(tmp_path: Path) -> None:
    with pytest.raises(WorkerEnvironmentError):
        resolve_worker_python("nonexistent_venv_xyz", tmp_path / ".venvs", repo_root=tmp_path)


def test_worker_runner_error_status_raises(tmp_path: Path) -> None:
    cfg = load_config()
    root = get_repo_root()
    with pytest.raises(WorkerExecutionError) as exc_info:
        run_worker(
            worker_name="tests.fixtures.mock_worker",
            venv_name="unused",
            job_id="job_err",
            workspace_dir=tmp_path,
            config=cfg,
            payload={"mode": "error"},
            python_executable=Path(sys.executable),
            repo_root=root,
            pythonpath_extra=[root],
        )
    assert exc_info.value.response is not None
    assert exc_info.value.response.status == "error"


def test_worker_runner_nonzero_exit_raises(tmp_path: Path) -> None:
    cfg = load_config()
    root = get_repo_root()
    with pytest.raises(WorkerExecutionError) as exc_info:
        run_worker(
            worker_name="tests.fixtures.mock_worker",
            venv_name="unused",
            job_id="job_crash",
            workspace_dir=tmp_path,
            config=cfg,
            payload={"mode": "nonzero"},
            python_executable=Path(sys.executable),
            repo_root=root,
            pythonpath_extra=[root],
        )
    assert exc_info.value.returncode == 3
    assert "simulated worker crash" in exc_info.value.stderr_tail
