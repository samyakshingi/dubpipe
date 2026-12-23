"""Multi-worker Cyclic API Key Rotator with atomic leasing, retries, and pause checkpoints."""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from dubpipe.api_key_rotator.classifiers import (
    BaseErrorClassifier,
    DefaultErrorClassifier,
    build_default_classifiers,
)
from dubpipe.api_key_rotator.db import RotatorDB
from dubpipe.api_key_rotator.env_sync import discover_provider_keys, resolve_secret_from_env
from dubpipe.api_key_rotator.models import (
    CallSuccess,
    CheckpointCallback,
    ExecutionResult,
    KeyLease,
    ProviderCallError,
    SecretResolver,
    parse_utc_iso,
    utc_now,
)
from dubpipe.exceptions import (
    AllKeysExhaustedError,
    MissingAPIKeyError,
    NonRetryablePayloadError,
)
from dubpipe.utils.paths import resolve_project_path

logger = logging.getLogger(__name__)


def _default_worker_id() -> str:
    return f"pid{os.getpid()}_tid{threading.get_ident()}"


class CyclicKeyRotator:
    """Thread- and process-safe cyclic key rotator backed by SQLite WAL."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_inline_wait_seconds: int = 90,
        key_lease_ttl_seconds: int = 180,
        classifiers: Mapping[str, BaseErrorClassifier] | None = None,
        secret_resolver: SecretResolver | None = None,
        clock: Callable[[], dt.datetime] = utc_now,
        sleep_fn: Callable[[float], None] = time.sleep,
        transient_max_attempts: int = 2,
        primary_transient_max_attempts: int | None = None,
    ) -> None:
        self.db = RotatorDB(db_path)
        self.max_inline_wait_seconds = max(0, int(max_inline_wait_seconds))
        self.key_lease_ttl_seconds = max(5, int(key_lease_ttl_seconds))
        self._classifiers: dict[str, BaseErrorClassifier] = {
            **build_default_classifiers(),
            **({k.lower(): v for k, v in classifiers.items()} if classifiers else {}),
        }
        self._secret_resolver: SecretResolver = secret_resolver or resolve_secret_from_env
        self._clock = clock
        self._sleep_fn = sleep_fn
        self.transient_max_attempts = max(1, int(transient_max_attempts))
        self.primary_transient_max_attempts = max(
            self.transient_max_attempts,
            int(primary_transient_max_attempts)
            if primary_transient_max_attempts is not None
            else self.transient_max_attempts,
        )

    @classmethod
    def from_config(
        cls, config: Any, *, sync_providers: tuple[str, ...] = ("gemini",)
    ) -> CyclicKeyRotator:
        """Construct a rotator from `AppConfig` and idempotently sync env keys."""
        db_path = resolve_project_path(config.rotator.db_path)
        rotator = cls(
            db_path=db_path,
            max_inline_wait_seconds=config.rotator.max_inline_wait_seconds,
            key_lease_ttl_seconds=config.rotator.key_lease_ttl_seconds,
            primary_transient_max_attempts=2,
        )
        for provider in sync_providers:
            specs = discover_provider_keys(provider, quota_groups=config.rotator.quota_groups)
            if specs:
                rotator.db.sync_keys(specs, now=rotator._clock())
        return rotator

    def get_classifier(self, provider: str) -> BaseErrorClassifier:
        key = provider.strip().lower()
        if key in self._classifiers:
            return self._classifiers[key]
        return DefaultErrorClassifier(key)

    def sync_provider_keys(
        self,
        provider: str,
        *,
        env: Mapping[str, str] | None = None,
        quota_groups: Mapping[str, str] | None = None,
    ) -> int:
        specs = discover_provider_keys(provider, env=env, quota_groups=quota_groups)
        return self.db.sync_keys(specs, now=self._clock())

    def try_acquire_lease(
        self,
        provider: str,
        model_name: str,
        *,
        worker_id: str | None = None,
        exclude_key_ids: set[int] | None = None,
    ) -> KeyLease | None:
        return self.db.acquire_lease(
            provider=provider.strip().lower(),
            model_name=model_name,
            worker_id=worker_id or _default_worker_id(),
            ttl_seconds=self.key_lease_ttl_seconds,
            exclude_key_ids=exclude_key_ids,
            now=self._clock(),
        )

    def release_lease(self, lease_id: str) -> None:
        self.db.release_lease(lease_id)

    def _scrub_secret(self, text: str, secret: str) -> str:
        return text.replace(secret, "<REDACTED>") if secret else text

    def execute(
        self,
        *,
        provider: str,
        model_pool: list[str],
        job_id: str | None,
        fn: Callable[[str, str, KeyLease], Any],
        worker_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> ExecutionResult:
        """Execute `fn(api_key, model_name, lease)` with atomic rotation, retry, and pause."""
        norm_provider = provider.strip().lower()
        models = [m.strip() for m in model_pool if m and m.strip()]
        if not models:
            raise NonRetryablePayloadError(f"Empty model_pool supplied for '{norm_provider}'.")

        if self.db.count_keys(norm_provider) == 0:
            raise MissingAPIKeyError(
                f"No API keys configured for provider '{norm_provider}'. "
                "Set GEMINI_API_KEY (or GEMINI_API_KEY_1, GEMINI_API_KEY_2, ...) in .env."
            )

        classifier = self.get_classifier(norm_provider)
        eff_worker_id = worker_id or _default_worker_id()
        last_key_id: int | None = None
        last_error_msg: str = ""
        inline_wait_done = False

        while True:
            for model_idx, model_name in enumerate(models):
                attempted_keys: set[int] = set()
                model_transient_fails = 0
                has_fallback_model = model_idx + 1 < len(models)
                while True:
                    if has_fallback_model and model_transient_fails >= 3:
                        logger.warning(
                            "Model '%s' hit %d transient errors; stepping down immediately.",
                            model_name,
                            model_transient_fails,
                        )
                        break
                    lease = self.try_acquire_lease(
                        norm_provider,
                        model_name,
                        worker_id=eff_worker_id,
                        exclude_key_ids=attempted_keys,
                    )
                    if lease is None:
                        break

                    attempted_keys.add(lease.key_id)
                    last_key_id = lease.key_id
                    secret = self._secret_resolver(lease.key_alias)
                    if not secret:
                        try:
                            self.db.record_key_global_status(
                                lease=lease,
                                new_status="DISABLED",
                                outcome="MISSING_ENV_SECRET",
                                job_id=job_id,
                                http_status=None,
                                error_code="MISSING_ENV",
                                error_detail=f"Env secret for alias '{lease.key_alias}' missing",
                                latency_ms=0,
                                now=self._clock(),
                            )
                        finally:
                            self.release_lease(lease.lease_id)
                        continue

                    max_attempts = (
                        self.primary_transient_max_attempts
                        if model_idx == 0
                        else self.transient_max_attempts
                    )
                    try:
                        for attempt in range(1, max_attempts + 1):
                            t0 = time.perf_counter()
                            try:
                                raw_out = fn(secret, model_name, lease)
                                latency_ms = int(round((time.perf_counter() - t0) * 1000.0))
                                if isinstance(raw_out, CallSuccess):
                                    value = raw_out.value
                                    http_status = raw_out.http_status
                                    tokens_used = raw_out.tokens_used
                                else:
                                    value = raw_out
                                    http_status = 200
                                    tokens_used = 0
                                self.db.record_success(
                                    lease=lease,
                                    job_id=job_id,
                                    http_status=http_status,
                                    latency_ms=latency_ms,
                                    tokens_used=tokens_used,
                                    now=self._clock(),
                                )
                                return ExecutionResult(
                                    value=value,
                                    provider=norm_provider,
                                    model_name=model_name,
                                    key_id=lease.key_id,
                                    key_alias=lease.key_alias,
                                    lease_id=lease.lease_id,
                                    attempts=attempt,
                                    latency_ms=latency_ms,
                                    http_status=http_status,
                                    tokens_used=tokens_used,
                                    fallback_model_used=model_idx > 0,
                                )
                            except ProviderCallError as exc:
                                latency_ms = int(round((time.perf_counter() - t0) * 1000.0))
                                scrubbed_msg = self._scrub_secret(str(exc), secret)
                                scrubbed_body = self._scrub_secret(exc.body_text, secret)
                                safe_exc = ProviderCallError(
                                    scrubbed_msg,
                                    status_code=exc.status_code,
                                    headers=exc.headers,
                                    body_text=scrubbed_body,
                                    is_timeout=exc.is_timeout,
                                    is_network_error=exc.is_network_error,
                                )
                                consec = self.db.get_consecutive_errors(lease.key_id, model_name)
                                cls_res = classifier.classify(
                                    safe_exc,
                                    model_name=model_name,
                                    consecutive_errors=consec,
                                    now=self._clock(),
                                )
                                last_error_msg = cls_res.message or scrubbed_msg

                                if cls_res.category == "NON_RETRYABLE_PAYLOAD":
                                    self.db.record_log_only(
                                        lease=lease,
                                        outcome="PAYLOAD_ERROR",
                                        job_id=job_id,
                                        http_status=cls_res.http_status,
                                        latency_ms=latency_ms,
                                        error_detail=last_error_msg,
                                        now=self._clock(),
                                    )
                                    raise NonRetryablePayloadError(
                                        last_error_msg,
                                        status_code=cls_res.http_status,
                                    ) from None

                                if cls_res.category == "AUTH_INVALID":
                                    logger.warning(
                                        "Key '%s' marked INVALID (%s); rotating.",
                                        lease.key_alias,
                                        cls_res.error_code,
                                    )
                                    self.db.record_key_global_status(
                                        lease=lease,
                                        new_status="INVALID",
                                        outcome="AUTH_INVALID",
                                        job_id=job_id,
                                        http_status=cls_res.http_status,
                                        error_code=cls_res.error_code,
                                        error_detail=last_error_msg,
                                        latency_ms=latency_ms,
                                        now=self._clock(),
                                    )
                                    break

                                if cls_res.category == "BILLING_EXHAUSTED":
                                    logger.warning(
                                        "Key '%s' marked BILLING_EXHAUSTED; rotating.",
                                        lease.key_alias,
                                    )
                                    self.db.record_key_global_status(
                                        lease=lease,
                                        new_status="BILLING_EXHAUSTED",
                                        outcome="BILLING_EXHAUSTED",
                                        job_id=job_id,
                                        http_status=cls_res.http_status,
                                        error_code=cls_res.error_code,
                                        error_detail=last_error_msg,
                                        latency_ms=latency_ms,
                                        now=self._clock(),
                                    )
                                    break

                                if cls_res.category == "DAILY_EXHAUSTED":
                                    reset_at = cls_res.reset_at_utc or classifier.daily_reset_time(
                                        self._clock()
                                    )
                                    logger.warning(
                                        "Key '%s' EXHAUSTED on '%s' until %s; rotating.",
                                        lease.key_alias,
                                        cls_res.scope,
                                        reset_at.isoformat(),
                                    )
                                    self.db.record_quota_block(
                                        lease=lease,
                                        scope=cls_res.scope,
                                        new_status="EXHAUSTED",
                                        outcome="DAILY_EXHAUSTED",
                                        job_id=job_id,
                                        http_status=cls_res.http_status,
                                        error_code=cls_res.error_code,
                                        error_detail=last_error_msg,
                                        latency_ms=latency_ms,
                                        daily_reset_at=reset_at,
                                        now=self._clock(),
                                    )
                                    break

                                if cls_res.category == "RATE_LIMIT_BURST":
                                    cd_until = cls_res.reset_at_utc or (
                                        self._clock()
                                        + dt.timedelta(seconds=cls_res.retry_after_sec or 65.0)
                                    )
                                    logger.warning(
                                        "Key '%s' COOLDOWN on '%s' until %s; rotating.",
                                        lease.key_alias,
                                        cls_res.scope,
                                        cd_until.isoformat(),
                                    )
                                    self.db.record_quota_block(
                                        lease=lease,
                                        scope=cls_res.scope,
                                        new_status="COOLDOWN",
                                        outcome="RATE_LIMIT_BURST",
                                        job_id=job_id,
                                        http_status=cls_res.http_status,
                                        error_code=cls_res.error_code,
                                        error_detail=last_error_msg,
                                        latency_ms=latency_ms,
                                        cooldown_until=cd_until,
                                        now=self._clock(),
                                    )
                                    break

                                # TRANSIENT: bounded jittered retry on same key, then rotate
                                model_transient_fails += 1
                                self.db.record_log_only(
                                    lease=lease,
                                    outcome="TRANSIENT_ERROR",
                                    job_id=job_id,
                                    http_status=cls_res.http_status,
                                    latency_ms=latency_ms,
                                    error_detail=last_error_msg,
                                    now=self._clock(),
                                )
                                if attempt < max_attempts and not (
                                    has_fallback_model and model_transient_fails >= 3
                                ):
                                    base_wait = max(1.0, cls_res.retry_after_sec or 1.0)
                                    backoff = base_wait * (1.2 if model_idx == 0 else 1.0)
                                    backoff += random.uniform(0.1, 0.45)
                                    self._sleep_fn(backoff)
                                    continue
                                logger.warning(
                                    "Key '%s' failed transiently %d times on '%s'; rotating.",
                                    lease.key_alias,
                                    attempt,
                                    model_name,
                                )
                                break
                    finally:
                        self.release_lease(lease.lease_id)

            # No eligible key remained across any model in model_pool
            now = self._clock()
            earliest_iso = self.db.get_earliest_recovery(norm_provider, models, now=now)
            earliest_dt = parse_utc_iso(earliest_iso)
            wait_sec = (earliest_dt - now).total_seconds() if earliest_dt is not None else None

            if (
                not inline_wait_done
                and wait_sec is not None
                and wait_sec <= float(self.max_inline_wait_seconds)
            ):
                inline_wait_done = True
                sleep_for = max(0.0, wait_sec) + random.uniform(0.05, 0.5)
                logger.info(
                    "All '%s' keys temporarily cooling down; waiting %.2fs inline.",
                    norm_provider,
                    sleep_for,
                )
                self._sleep_fn(sleep_for)
                continue

            msg = (
                f"All keys exhausted for provider '{norm_provider}' across models {models}. "
                f"earliest_recovery={earliest_iso or 'none'}. Last error: {last_error_msg}"
            )
            exhausted_err = AllKeysExhaustedError(
                msg,
                provider=norm_provider,
                model_pool=models,
                earliest_recovery=earliest_iso,
                last_key_id=last_key_id,
            )
            if checkpoint_cb is not None:
                checkpoint_cb(exhausted_err, last_key_id, earliest_iso)
            raise exhausted_err
