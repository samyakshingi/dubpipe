"""Quality report models for Stage 8 validation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class QualityCheckItem(BaseModel):
    name: str
    severity: Literal["error", "warning"] = "error"
    passed: bool = True
    status: Literal["pass", "warn", "fail"]
    measured: Any = None
    threshold: str | None = None
    message: str = ""


class QualityReport(BaseModel):
    job_id: str
    overall_passed: bool
    checks: list[QualityCheckItem] = Field(default_factory=list)
    summary: str = ""
