"""Subprocess worker JSON IPC models matching AGENTS.md Section 5."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class WorkerRequest(BaseModel):
    job_id: str
    worker_name: str
    workspace_dir: str
    device: Literal["auto", "cuda", "cpu"] = "auto"
    payload: dict[str, Any] = Field(default_factory=dict)


class WorkerResponse(BaseModel):
    status: Literal["ok", "error", "blocked"]
    device_used: Literal["cuda", "cpu", "cloud"] | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None
    peak_vram_mb: float | None = None
    peak_ram_mb: float | None = None
    elapsed_sec: float = 0.0
    artifacts: dict[str, str] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
