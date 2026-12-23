"""Domain models and shared types for the multi-provider Cyclic API Key Rotator."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

KeyStatus = Literal["ACTIVE", "INVALID", "BILLING_EXHAUSTED", "DISABLED"]
QuotaStatus = Literal["ACTIVE", "COOLDOWN", "EXHAUSTED"]
ErrorCategory = Literal[
    "RATE_LIMIT_BURST",
    "DAILY_EXHAUSTED",
    "BILLING_EXHAUSTED",
    "AUTH_INVALID",
    "TRANSIENT",
    "NON_RETRYABLE_PAYLOAD",
]


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def format_utc_iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).isoformat(timespec="microseconds")


def parse_utc_iso(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


@dataclass(frozen=True)
class KeySpec:
    """Secret-free key descriptor synced into SQLite via SHA-256 fingerprint."""

    provider: str
    key_alias: str
    key_fingerprint: str
    quota_group: str | None = None


@dataclass(frozen=True)
class KeyLease:
    """Active exclusive lease granted to a worker for one (key_id, model_name)."""

    lease_id: str
    key_id: int
    provider: str
    key_alias: str
    quota_group: str | None
    worker_id: str
    model_name: str
    acquired_at: str
    expires_at: str


@dataclass(frozen=True)
class CallSuccess:
    """Optional wrapper returned by provider callbacks to report usage telemetry."""

    value: Any
    http_status: int | None = 200
    tokens_used: int = 0


class ProviderCallError(Exception):
    """Structured HTTP/network error passed from a provider callback to a classifier."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body_text: str = "",
        is_timeout: bool = False,
        is_network_error: bool = False,
    ) -> None:
        self.status_code = status_code
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body_text = body_text
        self.is_timeout = is_timeout
        self.is_network_error = is_network_error
        super().__init__(message)


@dataclass(frozen=True)
class ClassificationResult:
    """Outcome of classifying a provider error."""

    category: ErrorCategory
    scope: str  # '*' for key-wide or exact model_name
    retry_after_sec: float | None = None
    reset_at_utc: dt.datetime | None = None
    http_status: int | None = None
    error_code: str | None = None
    message: str = ""


@dataclass(frozen=True)
class ExecutionResult:
    """Successful result returned by CyclicKeyRotator.execute."""

    value: Any
    provider: str
    model_name: str
    key_id: int
    key_alias: str
    lease_id: str
    attempts: int
    latency_ms: int
    http_status: int | None = 200
    tokens_used: int = 0
    fallback_model_used: bool = False


@dataclass(frozen=True)
class StatusSnapshot:
    """Secret-free health snapshot used by CLI commands and tests."""

    keys: list[dict[str, Any]] = field(default_factory=list)
    quotas: list[dict[str, Any]] = field(default_factory=list)
    active_leases: list[dict[str, Any]] = field(default_factory=list)
    recent_logs: list[dict[str, Any]] = field(default_factory=list)


CheckpointCallback = Callable[[Exception, int | None, str | None], None]
SecretResolver = Callable[[str], str | None]
