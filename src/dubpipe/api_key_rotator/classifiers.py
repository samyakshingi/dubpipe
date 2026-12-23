"""Pluggable provider error classifiers (BaseErrorClassifier + GeminiErrorClassifier)."""

from __future__ import annotations

import datetime as dt
import json
import random
import re
from abc import ABC, abstractmethod
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dubpipe.api_key_rotator.models import ClassificationResult, ProviderCallError, utc_now


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + (n - 1) * 7)


def _us_pacific_offset_hours(utc_dt: dt.datetime) -> int:
    """Compute US Pacific UTC offset (-7 PDT or -8 PST) without requiring tzdata on Windows."""
    naive_utc = utc_dt.astimezone(dt.UTC).replace(tzinfo=None)
    # DST starts 2nd Sunday in March at 02:00 PST (10:00 UTC)
    dst_start_utc = dt.datetime.combine(
        _nth_weekday_of_month(naive_utc.year, 3, 6, 2), dt.time(10, 0)
    )
    # DST ends 1st Sunday in November at 02:00 PDT (09:00 UTC)
    dst_end_utc = dt.datetime.combine(
        _nth_weekday_of_month(naive_utc.year, 11, 6, 1), dt.time(9, 0)
    )
    return -7 if dst_start_utc <= naive_utc < dst_end_utc else -8


def next_pacific_midnight_utc(now: dt.datetime | None = None) -> dt.datetime:
    """Return the next 00:00 America/Los_Angeles expressed in UTC."""
    cur_utc = (now or utc_now()).astimezone(dt.UTC)
    try:
        tz = ZoneInfo("America/Los_Angeles")
        local_now = cur_utc.astimezone(tz)
        next_day = local_now.date() + dt.timedelta(days=1)
        return dt.datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz).astimezone(
            dt.UTC
        )
    except ZoneInfoNotFoundError:
        offset_h = _us_pacific_offset_hours(cur_utc)
        pst_tz = dt.timezone(dt.timedelta(hours=offset_h))
        local_now = cur_utc.astimezone(pst_tz)
        next_day = local_now.date() + dt.timedelta(days=1)
        approx_utc = dt.datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=pst_tz)
        # Re-evaluate offset right at target midnight in case DST transitions overnight
        final_offset_h = _us_pacific_offset_hours(approx_utc.astimezone(dt.UTC))
        final_tz = dt.timezone(dt.timedelta(hours=final_offset_h))
        return dt.datetime(
            next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=final_tz
        ).astimezone(dt.UTC)


def next_utc_midnight(now: dt.datetime | None = None) -> dt.datetime:
    cur_utc = (now or utc_now()).astimezone(dt.UTC)
    next_day = cur_utc.date() + dt.timedelta(days=1)
    return dt.datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=dt.UTC)


def parse_retry_after_header(headers: dict[str, str]) -> float | None:
    for key in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        raw = headers.get(key)
        if not raw:
            continue
        cleaned = raw.strip().lower()
        try:
            val = float(cleaned)
            if val >= 0:
                return val
        except ValueError:
            pass
        match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", cleaned)
        if match and any(match.groups()):
            hrs = int(match.group(1) or 0)
            mins = int(match.group(2) or 0)
            secs = float(match.group(3) or 0.0)
            return hrs * 3600.0 + mins * 60.0 + secs
    return None


def compute_cooldown_backoff(
    consecutive_errors: int,
    *,
    retry_after_sec: float | None = None,
    base_sec: float = 65.0,
    max_sec: float = 600.0,
    jitter_fn: callable | None = None,
) -> float:
    """Return burst cooldown duration (Retry-After or 65s exponential backoff with jitter)."""
    if retry_after_sec is not None and retry_after_sec > 0:
        jitter = (jitter_fn or (lambda: random.uniform(0.0, 2.0)))()
        return min(max_sec, retry_after_sec + jitter)
    exp = max(0, min(3, consecutive_errors))
    jitter = (jitter_fn or (lambda: random.uniform(0.0, 5.0)))()
    return min(max_sec, base_sec * (2**exp) + jitter)


class BaseErrorClassifier(ABC):
    """Abstract base classifier turning HTTP/network failures into rotation actions."""

    def __init__(self, provider: str) -> None:
        self.provider = provider

    @abstractmethod
    def daily_reset_time(self, now: dt.datetime | None = None) -> dt.datetime: ...

    def classify(
        self,
        error: ProviderCallError,
        *,
        model_name: str,
        consecutive_errors: int = 0,
        now: dt.datetime | None = None,
    ) -> ClassificationResult:
        cur_now = now or utc_now()
        status = error.status_code
        body_lower = error.body_text.lower()
        msg_lower = str(error).lower()
        combined = f"{body_lower} {msg_lower}"

        if error.is_timeout or error.is_network_error or status in (500, 502, 503, 504):
            return ClassificationResult(
                category="TRANSIENT",
                scope=model_name,
                retry_after_sec=1.0,
                http_status=status,
                error_code=str(status) if status else "NETWORK_ERROR",
                message=str(error)[:400],
            )

        if status == 402:
            return ClassificationResult(
                category="BILLING_EXHAUSTED",
                scope="*",
                http_status=402,
                error_code="402",
                message=str(error)[:400],
            )

        if status in (401, 403):
            return ClassificationResult(
                category="AUTH_INVALID",
                scope="*",
                http_status=status,
                error_code=str(status),
                message=str(error)[:400],
            )

        if status == 429:
            retry_after = parse_retry_after_header(error.headers)
            if any(
                tok in combined for tok in ("per day", "perday", "rpd", "daily", "requests_per_day")
            ):
                return ClassificationResult(
                    category="DAILY_EXHAUSTED",
                    scope="*" if self._is_global_quota_msg(combined) else model_name,
                    reset_at_utc=self.daily_reset_time(cur_now),
                    http_status=429,
                    error_code="429_DAILY",
                    message=str(error)[:400],
                )
            cooldown = compute_cooldown_backoff(consecutive_errors, retry_after_sec=retry_after)
            return ClassificationResult(
                category="RATE_LIMIT_BURST",
                scope="*" if self._is_global_quota_msg(combined) else model_name,
                retry_after_sec=cooldown,
                reset_at_utc=cur_now + dt.timedelta(seconds=cooldown),
                http_status=429,
                error_code="429_RPM",
                message=str(error)[:400],
            )

        if status == 400:
            return ClassificationResult(
                category="NON_RETRYABLE_PAYLOAD",
                scope=model_name,
                http_status=400,
                error_code="400",
                message=str(error)[:400],
            )

        if status == 404:
            # Key does not have access to this specific model (e.g., AQ.* keys on gemini-2.5-flash).
            # Rotate off immediately for this model only; keep key ACTIVE for other models.
            return ClassificationResult(
                category="DAILY_EXHAUSTED",
                scope=model_name,
                reset_at_utc=cur_now + dt.timedelta(hours=6),
                http_status=404,
                error_code="404_MODEL_UNAVAILABLE",
                message=str(error)[:400],
            )

        return ClassificationResult(
            category="TRANSIENT",
            scope=model_name,
            http_status=status,
            error_code=str(status) if status else "UNKNOWN",
            message=str(error)[:400],
        )

    def _is_global_quota_msg(self, combined_lower: str) -> bool:
        return any(
            tok in combined_lower
            for tok in ("account-wide", "global limit", "organization quota", "key-wide")
        )


class DefaultErrorClassifier(BaseErrorClassifier):
    """Generic HTTP classifier resetting daily quotas at next UTC midnight."""

    def daily_reset_time(self, now: dt.datetime | None = None) -> dt.datetime:
        return next_utc_midnight(now)


def _parse_gemini_error_body(body_text: str) -> tuple[str, str, float | None, str]:
    """Extract (status, message, retry_delay_sec, quota_metric_blob) from Gemini JSON error."""
    if not body_text.strip():
        return "", "", None, ""
    try:
        parsed = json.loads(body_text)
    except ValueError:
        return "", body_text, None, ""
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(err, dict):
        return "", body_text, None, ""

    err_status = str(err.get("status") or "")
    err_msg = str(err.get("message") or "")
    retry_sec: float | None = None
    quota_tokens: list[str] = []

    details = err.get("details")
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            if "retryDelay" in detail:
                delay_raw = str(detail["retryDelay"]).strip().lower().rstrip("s")
                try:
                    retry_sec = float(delay_raw)
                except ValueError:
                    pass
            violations = detail.get("violations")
            if isinstance(violations, list):
                for viol in violations:
                    if isinstance(viol, dict):
                        quota_tokens.append(str(viol.get("quotaMetric") or ""))
                        quota_tokens.append(str(viol.get("quotaId") or ""))
            if detail.get("reason"):
                quota_tokens.append(str(detail["reason"]))

    if retry_sec is None:
        m = re.search(
            r"retry in (?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s",
            err_msg,
            flags=re.IGNORECASE,
        )
        if m:
            hrs = int(m.group(1) or 0)
            mins = int(m.group(2) or 0)
            secs = float(m.group(3) or 0.0)
            retry_sec = hrs * 3600.0 + mins * 60.0 + secs

    return err_status, err_msg, retry_sec, " ".join(quota_tokens)


class GeminiErrorClassifier(BaseErrorClassifier):
    """Gemini REST classifier with Pacific-midnight RPD reset and Gemini quirk handling."""

    def __init__(self) -> None:
        super().__init__("gemini")

    def daily_reset_time(self, now: dt.datetime | None = None) -> dt.datetime:
        return next_pacific_midnight_utc(now)

    def classify(
        self,
        error: ProviderCallError,
        *,
        model_name: str,
        consecutive_errors: int = 0,
        now: dt.datetime | None = None,
    ) -> ClassificationResult:
        cur_now = now or utc_now()
        err_status, err_msg, retry_delay_sec, quota_blob = _parse_gemini_error_body(error.body_text)
        combined = f"{err_status} {err_msg} {quota_blob} {error}".lower()
        status = error.status_code

        # Gemini quirk: bad/revoked API key sometimes returns HTTP 400 INVALID_ARGUMENT
        if status in (401, 403) or any(
            tok in combined
            for tok in (
                "api_key_invalid",
                "api key not valid",
                "api key expired",
                "permission_denied",
                "invalid api key",
            )
        ):
            return ClassificationResult(
                category="AUTH_INVALID",
                scope="*",
                http_status=status,
                error_code=err_status or str(status or "AUTH"),
                message=(err_msg or str(error))[:400],
            )

        # Explicit 402 or non-429 billing exhaustion (ignore generic 429 "check billing" text!)
        if status == 402 or (
            status != 429
            and any(
                tok in combined
                for tok in ("credits depleted", "billing account is closed", "payment required")
            )
        ):
            return ClassificationResult(
                category="BILLING_EXHAUSTED",
                scope="*",
                http_status=status,
                error_code=err_status or "BILLING",
                message=(err_msg or str(error))[:400],
            )

        if status == 429 or err_status.upper() == "RESOURCE_EXHAUSTED":
            header_retry = parse_retry_after_header(error.headers)
            effective_retry = header_retry if header_retry is not None else retry_delay_sec
            is_daily = any(
                tok in combined
                for tok in (
                    "per day",
                    "perday",
                    "requests_per_day",
                    "rpd",
                    "free_tier_requests",
                    "daily",
                )
            )
            if is_daily:
                reset_at = self.daily_reset_time(cur_now)
                if effective_retry is not None and effective_retry > 300:
                    # Prefer explicit server wait if shorter/consistent within 48h
                    server_reset = cur_now + dt.timedelta(seconds=min(48 * 3600, effective_retry))
                    if server_reset < reset_at:
                        reset_at = server_reset
                return ClassificationResult(
                    category="DAILY_EXHAUSTED",
                    scope=model_name,
                    retry_after_sec=effective_retry,
                    reset_at_utc=reset_at,
                    http_status=status or 429,
                    error_code=err_status or "RESOURCE_EXHAUSTED_DAILY",
                    message=(err_msg or str(error))[:400],
                )

            cooldown = compute_cooldown_backoff(consecutive_errors, retry_after_sec=effective_retry)
            return ClassificationResult(
                category="RATE_LIMIT_BURST",
                scope="*" if self._is_global_quota_msg(combined) else model_name,
                retry_after_sec=cooldown,
                reset_at_utc=cur_now + dt.timedelta(seconds=cooldown),
                http_status=status or 429,
                error_code=err_status or "RESOURCE_EXHAUSTED_RPM",
                message=(err_msg or str(error))[:400],
            )

        if status == 400 or (
            status != 503
            and any(
                tok in combined
                for tok in ("safety", "context length", "prompt was blocked", "invalid_argument")
            )
        ):
            return ClassificationResult(
                category="NON_RETRYABLE_PAYLOAD",
                scope=model_name,
                http_status=status or 400,
                error_code=err_status or "400",
                message=(err_msg or str(error))[:400],
            )

        return super().classify(
            error,
            model_name=model_name,
            consecutive_errors=consecutive_errors,
            now=cur_now,
        )


class SpeechifyErrorClassifier(BaseErrorClassifier):
    """Speechify API error classifier (UTC midnight reset, Retry-After/ratelimit headers)."""

    def __init__(self) -> None:
        super().__init__("speechify")

    def daily_reset_time(self, now: dt.datetime | None = None) -> dt.datetime:
        return next_utc_midnight(now)

    def classify(
        self,
        error: ProviderCallError,
        *,
        model_name: str,
        consecutive_errors: int = 0,
        now: dt.datetime | None = None,
    ) -> ClassificationResult:
        combined = f"{error.body_text} {error}".lower()
        if error.status_code == 402 or (
            error.status_code == 429
            and any(
                tok in combined
                for tok in ("character limit", "credits exhausted", "monthly quota", "plan limit")
            )
        ):
            return ClassificationResult(
                category="BILLING_EXHAUSTED",
                scope="*",
                http_status=error.status_code,
                error_code="SPEECHIFY_QUOTA",
                message=str(error)[:400],
            )
        return super().classify(
            error,
            model_name=model_name,
            consecutive_errors=consecutive_errors,
            now=now,
        )


def build_default_classifiers() -> dict[str, BaseErrorClassifier]:
    return {
        "gemini": GeminiErrorClassifier(),
        "speechify": SpeechifyErrorClassifier(),
    }
