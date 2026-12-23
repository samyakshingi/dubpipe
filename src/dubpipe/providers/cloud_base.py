"""Shared secret-safe HTTP client infrastructure for opt-in cloud providers."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from dubpipe.exceptions import DubPipeError, MissingAPIKeyError

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_DEFAULT_BACKOFF_SEC = (2.0, 5.0, 12.0)
_SENSITIVE_HEADERS = {"x-goog-api-key", "authorization", "api-key", "xi-api-key"}


def require_env_key(env_var_name: str, provider_name: str) -> str:
    """Return non-empty env secret or raise MissingAPIKeyError without echoing values."""
    value = os.environ.get(env_var_name, "").strip()
    if not value:
        raise MissingAPIKeyError(
            f"Set {env_var_name} in .env or environment to use '{provider_name}' "
            "(or pass --offline to use nllb_local)."
        )
    return value


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return a copy of headers with credential values masked."""
    return {k: ("<REDACTED>" if k.lower() in _SENSITIVE_HEADERS else v) for k, v in headers.items()}


def _scrub_secrets(text: str, headers: dict[str, str]) -> str:
    scrubbed = text
    for k, v in headers.items():
        if k.lower() in _SENSITIVE_HEADERS and v:
            scrubbed = scrubbed.replace(v, "<REDACTED>")
    return re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "<REDACTED>", scrubbed)


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict[str, Any] | None
    raw_bytes: bytes
    headers: dict[str, str]


class HttpTransport(Protocol):
    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> HttpResponse: ...

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        data: dict[str, Any],
        files: dict[str, Any],
        timeout: float,
    ) -> HttpResponse: ...


def _parse_retry_after(headers: dict[str, str], default_delay: float) -> float:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                parsed = float(v.strip())
                return max(0.0, min(60.0, parsed))
            except ValueError:
                return default_delay
    return default_delay


class HttpxTransport:
    """HTTP transport backed by httpx with bounded retry/backoff on 429 and 5xx."""

    def __init__(
        self,
        *,
        max_retries: int = 3,
        backoff_schedule: tuple[float, ...] = _DEFAULT_BACKOFF_SEC,
        sleep_fn: Callable[[float], None] = time.sleep,
        raise_on_network_error: bool = False,
    ) -> None:
        self.max_retries = max_retries
        self.backoff_schedule = backoff_schedule
        self.sleep_fn = sleep_fn
        self.raise_on_network_error = raise_on_network_error

    def _send_with_retry(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        request_kwargs: dict[str, Any],
    ) -> HttpResponse:
        last_error: str = "no attempts executed"
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(timeout=timeout) as client:
                    resp = client.request(method, url, headers=headers, **request_kwargs)
            except httpx.HTTPError as exc:
                last_error = _scrub_secrets(f"{type(exc).__name__}: {exc}", headers)
                if attempt < self.max_retries:
                    delay = self.backoff_schedule[min(attempt, len(self.backoff_schedule) - 1)]
                    self.sleep_fn(delay)
                    continue
                if self.raise_on_network_error:
                    from dubpipe.api_key_rotator.models import ProviderCallError

                    raise ProviderCallError(
                        f"HTTP request to {url} failed: {last_error}",
                        is_timeout=isinstance(exc, httpx.TimeoutException),
                        is_network_error=True,
                    ) from None
                raise DubPipeError(f"HTTP request to {url} failed: {last_error}") from None

            resp_headers = {k: v for k, v in resp.headers.items()}
            json_body: dict[str, Any] | None = None
            content_type = resp.headers.get("content-type", "")
            if "json" in content_type.lower():
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        json_body = parsed
                except ValueError:
                    json_body = None

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                default_delay = self.backoff_schedule[min(attempt, len(self.backoff_schedule) - 1)]
                self.sleep_fn(_parse_retry_after(resp_headers, default_delay))
                continue

            return HttpResponse(
                status_code=resp.status_code,
                json_body=json_body,
                raw_bytes=resp.content,
                headers=resp_headers,
            )

        raise DubPipeError(f"HTTP request failed after retries: {last_error}")

    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        return self._send_with_retry("POST", url, headers, timeout, {"json": payload})

    def post_multipart(
        self,
        url: str,
        headers: dict[str, str],
        data: dict[str, Any],
        files: dict[str, Any],
        timeout: float,
    ) -> HttpResponse:
        return self._send_with_retry("POST", url, headers, timeout, {"data": data, "files": files})
