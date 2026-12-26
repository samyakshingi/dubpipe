"""Strict read-only SQLite URI reader for DubPipe's `state/api_key_rotator.db`."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowrelay.workers.dubpipe_client import redact_secrets


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _remaining_sec(raw_ts: str | None, now: datetime) -> int:
    dt = _parse_utc(raw_ts)
    if dt is None:
        return 0
    return max(0, int(round((dt - now).total_seconds())))


def _mask_fingerprint(fp: str | None) -> str:
    val = (fp or "").strip()
    if len(val) <= 10:
        return val
    return f"{val[:10]}..."


def read_rotator_snapshot(
    db_path: Path,
    *,
    log_limit: int = 20,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read key health, model cooldowns, leases, and usage logs strictly with `?mode=ro`."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        return {
            "available": False,
            "keys": [],
            "cooldowns": [],
            "active_leases": [],
            "recent_logs": [],
            "note": "Rotator DB not created yet",
        }

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    uri = f"file:{resolved.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return {
            "available": False,
            "keys": [],
            "cooldowns": [],
            "active_leases": [],
            "recent_logs": [],
            "note": f"Could not open rotator DB read-only: {redact_secrets(str(exc))}",
        }

    try:
        key_rows = conn.execute(
            """
            SELECT id, provider, key_alias, key_fingerprint, quota_group,
                   status, last_error_code, last_error_msg, updated_at
            FROM api_keys
            ORDER BY provider ASC, id ASC
            """
        ).fetchall()

        keys: list[dict[str, Any]] = []
        alias_by_id: dict[int, str] = {}
        provider_by_id: dict[int, str] = {}
        for r in key_rows:
            kid = int(r["id"])
            alias_by_id[kid] = str(r["key_alias"])
            provider_by_id[kid] = str(r["provider"])
            err_msg = r["last_error_msg"]
            keys.append(
                {
                    "id": kid,
                    "provider": str(r["provider"]),
                    "key_alias": str(r["key_alias"]),
                    "fingerprint_masked": _mask_fingerprint(r["key_fingerprint"]),
                    "quota_group": r["quota_group"],
                    "status": str(r["status"]),
                    "last_error_code": r["last_error_code"],
                    "last_error_msg": redact_secrets(str(err_msg))[:240] if err_msg else None,
                    "updated_at": r["updated_at"],
                }
            )

        quota_rows = conn.execute(
            """
            SELECT id, key_id, model_name, status, requests_today, tokens_today,
                   consecutive_errors, last_used_at, cooldown_until, daily_reset_at, updated_at
            FROM api_key_quotas
            ORDER BY key_id ASC, model_name ASC
            """
        ).fetchall()

        cooldowns: list[dict[str, Any]] = []
        for r in quota_rows:
            kid = int(r["key_id"])
            st = str(r["status"])
            cd_until = r["cooldown_until"]
            reset_at = r["daily_reset_at"]
            target_ts = cd_until if st == "COOLDOWN" else (reset_at if st == "EXHAUSTED" else None)
            rem_sec = _remaining_sec(target_ts, now)
            errs = int(r["consecutive_errors"] or 0)
            cooldowns.append(
                {
                    "id": int(r["id"]),
                    "key_id": kid,
                    "key_alias": alias_by_id.get(kid, f"key_{kid}"),
                    "provider": provider_by_id.get(kid, "unknown"),
                    "model_name": str(r["model_name"]),
                    "status": st,
                    "requests_today": int(r["requests_today"] or 0),
                    "tokens_today": int(r["tokens_today"] or 0),
                    "consecutive_errors": errs,
                    "circuit_breaker_open": st == "COOLDOWN" and errs >= 3 and rem_sec > 0,
                    "last_used_at": r["last_used_at"],
                    "cooldown_until": cd_until,
                    "daily_reset_at": reset_at,
                    "remaining_sec": rem_sec,
                    "updated_at": r["updated_at"],
                }
            )

        lease_rows = conn.execute(
            """
            SELECT lease_id, key_id, worker_id, model_name, acquired_at, expires_at
            FROM api_key_leases
            ORDER BY acquired_at DESC
            """
        ).fetchall()
        active_leases: list[dict[str, Any]] = []
        for r in lease_rows:
            rem = _remaining_sec(r["expires_at"], now)
            if rem <= 0:
                continue
            kid = int(r["key_id"])
            active_leases.append(
                {
                    "lease_id": str(r["lease_id"]),
                    "key_id": kid,
                    "key_alias": alias_by_id.get(kid, f"key_{kid}"),
                    "worker_id": str(r["worker_id"]),
                    "model_name": str(r["model_name"]),
                    "acquired_at": r["acquired_at"],
                    "expires_at": r["expires_at"],
                    "remaining_sec": rem,
                }
            )

        log_rows = conn.execute(
            """
            SELECT id, key_id, job_id, provider, model_name, outcome,
                   http_status, latency_ms, tokens_used, error_detail, created_at
            FROM key_usage_logs
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(100, int(log_limit))),),
        ).fetchall()
        recent_logs: list[dict[str, Any]] = []
        for r in log_rows:
            kid = int(r["key_id"]) if r["key_id"] is not None else None
            err_d = r["error_detail"]
            recent_logs.append(
                {
                    "id": int(r["id"]),
                    "key_alias": alias_by_id.get(kid) if kid is not None else None,
                    "job_id": r["job_id"],
                    "provider": str(r["provider"]),
                    "model_name": str(r["model_name"]),
                    "outcome": str(r["outcome"]),
                    "http_status": r["http_status"],
                    "latency_ms": r["latency_ms"],
                    "tokens_used": int(r["tokens_used"] or 0),
                    "error_detail": redact_secrets(str(err_d))[:240] if err_d else None,
                    "created_at": r["created_at"],
                }
            )

        return {
            "available": True,
            "keys": keys,
            "cooldowns": cooldowns,
            "active_leases": active_leases,
            "recent_logs": recent_logs,
        }
    except sqlite3.Error as exc:
        return {
            "available": False,
            "keys": [],
            "cooldowns": [],
            "active_leases": [],
            "recent_logs": [],
            "note": f"Rotator DB query failed: {redact_secrets(str(exc))}",
        }
    finally:
        conn.close()
