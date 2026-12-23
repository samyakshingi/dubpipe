"""Domain exceptions for DubPipe."""

from __future__ import annotations

from typing import Any


class DubPipeError(Exception):
    """Base exception for all DubPipe errors."""


class ExternalAPIBlockedError(DubPipeError):
    """Raised when an external API provider is requested while guarded off."""


class MissingAPIKeyError(DubPipeError):
    """Raised when an enabled external provider lacks its required API key."""


class NonRetryablePayloadError(DubPipeError):
    """Raised for 400/safety/validation errors that must not penalize or rotate keys."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class AllKeysExhaustedError(DubPipeError):
    """Raised when no eligible API key remains across the provider's model pool."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model_pool: list[str] | None = None,
        earliest_recovery: str | None = None,
        last_key_id: int | None = None,
    ) -> None:
        self.provider = provider
        self.model_pool = list(model_pool or [])
        self.earliest_recovery = earliest_recovery
        self.last_key_id = last_key_id
        super().__init__(message)


class ConsentRequiredError(DubPipeError):
    """Raised when synthesis/cloning is attempted without explicit consent."""


class MissingBinaryError(DubPipeError):
    """Raised when a required system binary (e.g. ffmpeg, ffprobe, rubberband) is missing."""


class WorkerEnvironmentError(DubPipeError):
    """Raised when an isolated worker virtual environment is missing or invalid."""


class WorkerExecutionError(DubPipeError):
    """Raised when an isolated subprocess worker fails or returns an error response."""

    def __init__(
        self,
        worker_name: str,
        returncode: int | None,
        stderr_tail: str = "",
        response: Any | None = None,
        message: str | None = None,
    ) -> None:
        self.worker_name = worker_name
        self.returncode = returncode
        self.stderr_tail = stderr_tail
        self.response = response
        detail = message or f"Worker '{worker_name}' failed (exit={returncode})"
        if stderr_tail:
            detail = f"{detail}: {stderr_tail.strip()}"
        super().__init__(detail)


class ManifestError(DubPipeError):
    """Raised when a job manifest cannot be read, validated, or updated."""


class TimelineOverflowError(DubPipeError):
    """Raised when the global LP timeline solver cannot fit dubbed segments inside video bounds."""

    def __init__(
        self,
        message: str,
        *,
        overflow_segment_ids: list[int] | None = None,
        excess_ms: int = 0,
        excess_by_segment: dict[int, int] | None = None,
    ) -> None:
        self.overflow_segment_ids = list(overflow_segment_ids or [])
        self.excess_ms = excess_ms
        self.excess_by_segment = dict(excess_by_segment or {})
        super().__init__(message)
