"""SQLite WAL state store with mandatory BEGIN IMMEDIATE atomic transactions."""

from __future__ import annotations

import datetime as dt
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from dubpipe.api_key_rotator.models import (
    KeyLease,
    KeySpec,
    StatusSnapshot,
    format_utc_iso,
    utc_now,
)

_SCHEMA_SQL_V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    key_alias TEXT NOT NULL UNIQUE,
    key_fingerprint TEXT NOT NULL UNIQUE,
    quota_group TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK(status IN ('ACTIVE', 'INVALID', 'BILLING_EXHAUSTED', 'DISABLED')),
    last_error_code TEXT,
    last_error_msg TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_key_quotas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK(status IN ('ACTIVE', 'COOLDOWN', 'EXHAUSTED')),
    requests_today INTEGER NOT NULL DEFAULT 0,
    tokens_today INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    cooldown_until TEXT,
    daily_reset_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(key_id, model_name)
);

CREATE TABLE IF NOT EXISTS api_key_leases (
    lease_id TEXT PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS key_usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id INTEGER REFERENCES api_keys(id) ON DELETE SET NULL,
    job_id TEXT,
    worker_id TEXT,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    outcome TEXT NOT NULL,
    http_status INTEGER,
    latency_ms INTEGER,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    error_detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_keys_provider_status
    ON api_keys(provider, status);
CREATE INDEX IF NOT EXISTS idx_keys_quota_group
    ON api_keys(provider, quota_group);
CREATE INDEX IF NOT EXISTS idx_quotas_key_model
    ON api_key_quotas(key_id, model_name);
CREATE INDEX IF NOT EXISTS idx_leases_key_id
    ON api_key_leases(key_id);
CREATE INDEX IF NOT EXISTS idx_leases_expires_at
    ON api_key_leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_usage_logs_created_at
    ON key_usage_logs(created_at);
"""


class RotatorDB:
    """Thread- and multi-process-safe SQLite WAL repository for key leases and quotas."""

    def __init__(self, db_path: Path, *, busy_timeout_ms: int = 5000) -> None:
        self.db_path = db_path.resolve()
        self.busy_timeout_ms = busy_timeout_ms
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE only
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def initialize(self) -> None:
        """Enable WAL once and apply schema migrations idempotently across processes."""
        if self._initialized and self.db_path.is_file():
            return
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(8):
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                row = conn.execute(
                    "SELECT version FROM schema_migrations WHERE version = 1"
                ).fetchone()
                if row is None:
                    for stmt in _SCHEMA_SQL_V1.split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            conn.execute(cleaned)
                    conn.execute(
                        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
                        "VALUES (1, ?)",
                        (format_utc_iso(utc_now()),),
                    )
                conn.execute("COMMIT")
                self._initialized = True
                return
            except sqlite3.OperationalError as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                last_exc = exc
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    time.sleep(0.03 * (attempt + 1))
                    continue
                raise
            finally:
                conn.close()
        if last_exc is not None:
            raise last_exc

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Run an atomic BEGIN IMMEDIATE write transaction and close cleanly (Windows-safe)."""
        self.initialize()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived read connection and close it cleanly."""
        self.initialize()
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _sweep_locked(self, conn: sqlite3.Connection, now_iso: str) -> int:
        """Reap expired leases and auto-recover expired COOLDOWN/EXHAUSTED quota buckets."""
        reaped = conn.execute(
            "DELETE FROM api_key_leases WHERE expires_at <= ?",
            (now_iso,),
        ).rowcount
        conn.execute(
            """
            UPDATE api_key_quotas
               SET status = 'ACTIVE',
                   cooldown_until = NULL,
                   updated_at = ?
             WHERE status = 'COOLDOWN'
               AND cooldown_until IS NOT NULL
               AND cooldown_until <= ?
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            UPDATE api_key_quotas
               SET status = 'ACTIVE',
                   daily_reset_at = NULL,
                   requests_today = 0,
                   tokens_today = 0,
                   consecutive_errors = 0,
                   updated_at = ?
             WHERE status = 'EXHAUSTED'
               AND daily_reset_at IS NOT NULL
               AND daily_reset_at <= ?
            """,
            (now_iso, now_iso),
        )
        return int(reaped)

    def sync_keys(self, specs: list[KeySpec], *, now: dt.datetime | None = None) -> int:
        """Idempotently sync env-discovered key descriptors without wiping existing health data."""
        if not specs:
            return 0
        now_iso = format_utc_iso(now or utc_now())
        synced = 0
        with self.write_tx() as conn:
            for spec in specs:
                by_fp = conn.execute(
                    "SELECT id, key_alias, quota_group FROM api_keys WHERE key_fingerprint = ?",
                    (spec.key_fingerprint,),
                ).fetchone()
                if by_fp is not None:
                    # Same secret already tracked: update alias/quota_group, keep health & quotas!
                    if by_fp["key_alias"] != spec.key_alias or (
                        spec.quota_group is not None and by_fp["quota_group"] != spec.quota_group
                    ):
                        # Free target alias first if another stale fingerprint held it
                        conn.execute(
                            "DELETE FROM api_keys WHERE key_alias = ? AND id != ?",
                            (spec.key_alias, int(by_fp["id"])),
                        )
                        conn.execute(
                            """
                            UPDATE api_keys
                               SET key_alias = ?,
                                   provider = ?,
                                   quota_group = COALESCE(?, quota_group),
                                   updated_at = ?
                             WHERE id = ?
                            """,
                            (
                                spec.key_alias,
                                spec.provider,
                                spec.quota_group,
                                now_iso,
                                int(by_fp["id"]),
                            ),
                        )
                    synced += 1
                    continue

                by_alias = conn.execute(
                    "SELECT id FROM api_keys WHERE key_alias = ?",
                    (spec.key_alias,),
                ).fetchone()
                if by_alias is not None:
                    # Same env var name now points to a brand-new secret: reset health/quotas
                    key_id = int(by_alias["id"])
                    conn.execute("DELETE FROM api_key_quotas WHERE key_id = ?", (key_id,))
                    conn.execute("DELETE FROM api_key_leases WHERE key_id = ?", (key_id,))
                    conn.execute(
                        """
                        UPDATE api_keys
                           SET provider = ?,
                               key_fingerprint = ?,
                               quota_group = ?,
                               status = 'ACTIVE',
                               last_error_code = NULL,
                               last_error_msg = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (spec.provider, spec.key_fingerprint, spec.quota_group, now_iso, key_id),
                    )
                    synced += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO api_keys(
                        provider, key_alias, key_fingerprint, quota_group,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?)
                    """,
                    (
                        spec.provider,
                        spec.key_alias,
                        spec.key_fingerprint,
                        spec.quota_group,
                        now_iso,
                        now_iso,
                    ),
                )
                synced += 1
        return synced

    def acquire_lease(
        self,
        *,
        provider: str,
        model_name: str,
        worker_id: str,
        ttl_seconds: int = 180,
        exclude_key_ids: set[int] | None = None,
        now: dt.datetime | None = None,
    ) -> KeyLease | None:
        """Atomically sweep expired leases/quotas and lease the fairest eligible key."""
        cur_now = now or utc_now()
        now_iso = format_utc_iso(cur_now)
        expires_iso = format_utc_iso(cur_now + dt.timedelta(seconds=max(5, ttl_seconds)))
        excluded = sorted(exclude_key_ids) if exclude_key_ids else []
        excl_clause = f"AND k.id NOT IN ({','.join('?' for _ in excluded)})" if excluded else ""

        with self.write_tx() as conn:
            self._sweep_locked(conn, now_iso)
            query = f"""
                SELECT
                    k.id,
                    k.provider,
                    k.key_alias,
                    k.quota_group,
                    (SELECT COUNT(*) FROM api_key_leases l WHERE l.key_id = k.id) AS active_leases,
                    q_model.last_used_at AS model_last_used_at
                  FROM api_keys k
                  LEFT JOIN api_key_quotas q_model
                    ON q_model.key_id = k.id AND q_model.model_name = ?
                 WHERE k.provider = ?
                   AND k.status = 'ACTIVE'
                   {excl_clause}
                   AND NOT EXISTS (
                       SELECT 1 FROM api_key_quotas qb
                        WHERE qb.key_id = k.id
                          AND qb.model_name IN ('*', ?)
                          AND qb.status IN ('COOLDOWN', 'EXHAUSTED')
                   )
                   AND (
                       k.quota_group IS NULL
                       OR NOT EXISTS (
                           SELECT 1
                             FROM api_keys ks
                             JOIN api_key_quotas qg ON qg.key_id = ks.id
                            WHERE ks.provider = k.provider
                              AND ks.quota_group = k.quota_group
                              AND qg.model_name IN ('*', ?)
                              AND qg.status IN ('COOLDOWN', 'EXHAUSTED')
                       )
                   )
                 ORDER BY
                    active_leases ASC,
                    CASE WHEN q_model.last_used_at IS NULL THEN 0 ELSE 1 END ASC,
                    q_model.last_used_at ASC,
                    k.id ASC
                 LIMIT 1
            """
            params: list[Any] = [model_name, provider, *excluded, model_name, model_name]
            row = conn.execute(query, params).fetchone()
            if row is None:
                return None

            key_id = int(row["id"])
            conn.execute(
                """
                INSERT INTO api_key_quotas(key_id, model_name, status, last_used_at, updated_at)
                VALUES (?, ?, 'ACTIVE', ?, ?)
                ON CONFLICT(key_id, model_name) DO UPDATE SET
                    last_used_at = excluded.last_used_at,
                    updated_at = excluded.updated_at
                """,
                (key_id, model_name, now_iso, now_iso),
            )
            lease_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO api_key_leases(
                    lease_id, key_id, worker_id, model_name, acquired_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (lease_id, key_id, worker_id, model_name, now_iso, expires_iso),
            )
            return KeyLease(
                lease_id=lease_id,
                key_id=key_id,
                provider=str(row["provider"]),
                key_alias=str(row["key_alias"]),
                quota_group=str(row["quota_group"]) if row["quota_group"] is not None else None,
                worker_id=worker_id,
                model_name=model_name,
                acquired_at=now_iso,
                expires_at=expires_iso,
            )

    def release_lease(self, lease_id: str) -> None:
        """Atomically release a held lease."""
        with self.write_tx() as conn:
            conn.execute("DELETE FROM api_key_leases WHERE lease_id = ?", (lease_id,))

    def _target_key_ids_for_quota(self, conn: sqlite3.Connection, key_id: int) -> list[int]:
        row = conn.execute(
            "SELECT provider, quota_group FROM api_keys WHERE id = ?",
            (key_id,),
        ).fetchone()
        if row is None:
            return [key_id]
        group = row["quota_group"]
        if not group:
            return [key_id]
        siblings = conn.execute(
            "SELECT id FROM api_keys WHERE provider = ? AND quota_group = ?",
            (row["provider"], group),
        ).fetchall()
        return [int(r["id"]) for r in siblings] or [key_id]

    def record_success(
        self,
        *,
        lease: KeyLease,
        job_id: str | None,
        http_status: int | None,
        latency_ms: int,
        tokens_used: int = 0,
        now: dt.datetime | None = None,
    ) -> None:
        now_iso = format_utc_iso(now or utc_now())
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO api_key_quotas(
                    key_id, model_name, status, requests_today, tokens_today,
                    consecutive_errors, last_used_at, updated_at
                ) VALUES (?, ?, 'ACTIVE', 1, ?, 0, ?, ?)
                ON CONFLICT(key_id, model_name) DO UPDATE SET
                    status = 'ACTIVE',
                    requests_today = requests_today + 1,
                    tokens_today = tokens_today + excluded.tokens_today,
                    consecutive_errors = 0,
                    cooldown_until = NULL,
                    last_used_at = excluded.last_used_at,
                    updated_at = excluded.updated_at
                """,
                (lease.key_id, lease.model_name, max(0, tokens_used), now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO key_usage_logs(
                    key_id, job_id, worker_id, provider, model_name,
                    outcome, http_status, latency_ms, tokens_used, created_at
                ) VALUES (?, ?, ?, ?, ?, 'SUCCESS', ?, ?, ?, ?)
                """,
                (
                    lease.key_id,
                    job_id,
                    lease.worker_id,
                    lease.provider,
                    lease.model_name,
                    http_status,
                    latency_ms,
                    max(0, tokens_used),
                    now_iso,
                ),
            )

    def get_consecutive_errors(self, key_id: int, scope: str) -> int:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT consecutive_errors FROM api_key_quotas WHERE key_id = ? AND model_name = ?",
                (key_id, scope),
            ).fetchone()
            return int(row["consecutive_errors"]) if row is not None else 0

    def record_key_global_status(
        self,
        *,
        lease: KeyLease,
        new_status: str,
        outcome: str,
        job_id: str | None,
        http_status: int | None,
        error_code: str | None,
        error_detail: str,
        latency_ms: int,
        now: dt.datetime | None = None,
    ) -> None:
        now_iso = format_utc_iso(now or utc_now())
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE api_keys
                   SET status = ?,
                       last_error_code = ?,
                       last_error_msg = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (new_status, error_code, error_detail[:500], now_iso, lease.key_id),
            )
            conn.execute(
                """
                INSERT INTO key_usage_logs(
                    key_id, job_id, worker_id, provider, model_name,
                    outcome, http_status, latency_ms, tokens_used, error_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    lease.key_id,
                    job_id,
                    lease.worker_id,
                    lease.provider,
                    lease.model_name,
                    outcome,
                    http_status,
                    latency_ms,
                    error_detail[:500],
                    now_iso,
                ),
            )

    def record_quota_block(
        self,
        *,
        lease: KeyLease,
        scope: str,
        new_status: str,
        outcome: str,
        job_id: str | None,
        http_status: int | None,
        error_code: str | None,
        error_detail: str,
        latency_ms: int,
        cooldown_until: dt.datetime | None = None,
        daily_reset_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        now_iso = format_utc_iso(now or utc_now())
        cd_iso = format_utc_iso(cooldown_until) if cooldown_until is not None else None
        reset_iso = format_utc_iso(daily_reset_at) if daily_reset_at is not None else None
        with self.write_tx() as conn:
            for target_key_id in self._target_key_ids_for_quota(conn, lease.key_id):
                conn.execute(
                    """
                    INSERT INTO api_key_quotas(
                        key_id, model_name, status, consecutive_errors,
                        last_used_at, cooldown_until, daily_reset_at, updated_at
                    ) VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                    ON CONFLICT(key_id, model_name) DO UPDATE SET
                        status = excluded.status,
                        consecutive_errors = consecutive_errors + 1,
                        cooldown_until = excluded.cooldown_until,
                        daily_reset_at = excluded.daily_reset_at,
                        updated_at = excluded.updated_at
                    """,
                    (target_key_id, scope, new_status, now_iso, cd_iso, reset_iso, now_iso),
                )
            conn.execute(
                """
                UPDATE api_keys
                   SET last_error_code = ?,
                       last_error_msg = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (error_code, error_detail[:500], now_iso, lease.key_id),
            )
            conn.execute(
                """
                INSERT INTO key_usage_logs(
                    key_id, job_id, worker_id, provider, model_name,
                    outcome, http_status, latency_ms, tokens_used, error_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    lease.key_id,
                    job_id,
                    lease.worker_id,
                    lease.provider,
                    lease.model_name,
                    outcome,
                    http_status,
                    latency_ms,
                    error_detail[:500],
                    now_iso,
                ),
            )

    def record_log_only(
        self,
        *,
        lease: KeyLease,
        outcome: str,
        job_id: str | None,
        http_status: int | None,
        latency_ms: int,
        error_detail: str,
        now: dt.datetime | None = None,
    ) -> None:
        now_iso = format_utc_iso(now or utc_now())
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO key_usage_logs(
                    key_id, job_id, worker_id, provider, model_name,
                    outcome, http_status, latency_ms, tokens_used, error_detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    lease.key_id,
                    job_id,
                    lease.worker_id,
                    lease.provider,
                    lease.model_name,
                    outcome,
                    http_status,
                    latency_ms,
                    error_detail[:500],
                    now_iso,
                ),
            )

    def get_earliest_recovery(
        self,
        provider: str,
        model_pool: list[str],
        *,
        now: dt.datetime | None = None,
    ) -> str | None:
        """Compute earliest future recovery ISO timestamp among ACTIVE keys in model_pool."""
        now_iso = format_utc_iso(now or utc_now())
        candidates: list[str] = []
        with self.read_conn() as conn:
            keys = conn.execute(
                "SELECT id, quota_group FROM api_keys WHERE provider = ? AND status = 'ACTIVE'",
                (provider,),
            ).fetchall()
            if not keys:
                return None
            for model in model_pool:
                for row in keys:
                    kid = int(row["id"])
                    group = row["quota_group"]
                    if group:
                        blocks = conn.execute(
                            """
                            SELECT q.status, q.cooldown_until, q.daily_reset_at
                              FROM api_keys ks
                              JOIN api_key_quotas q ON q.key_id = ks.id
                             WHERE ks.provider = ?
                               AND ks.quota_group = ?
                               AND q.model_name IN ('*', ?)
                               AND q.status IN ('COOLDOWN', 'EXHAUSTED')
                            """,
                            (provider, group, model),
                        ).fetchall()
                    else:
                        blocks = conn.execute(
                            """
                            SELECT status, cooldown_until, daily_reset_at
                              FROM api_key_quotas
                             WHERE key_id = ?
                               AND model_name IN ('*', ?)
                               AND status IN ('COOLDOWN', 'EXHAUSTED')
                            """,
                            (kid, model),
                        ).fetchall()
                    if not blocks:
                        return now_iso
                    # This (key, model) unblocks only when ALL its active blocks clear
                    unblock_times: list[str] = []
                    for b in blocks:
                        t_raw = (
                            b["cooldown_until"]
                            if b["status"] == "COOLDOWN"
                            else b["daily_reset_at"]
                        )
                        if t_raw:
                            unblock_times.append(str(t_raw))
                    if unblock_times:
                        candidates.append(max(unblock_times))
        future = [ts for ts in candidates if ts > now_iso]
        return min(future) if future else (min(candidates) if candidates else None)

    def count_keys(self, provider: str) -> int:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_keys WHERE provider = ?",
                (provider,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def get_status_snapshot(
        self, *, log_limit: int = 20, now: dt.datetime | None = None
    ) -> StatusSnapshot:
        """Return secret-free snapshot of keys, quotas, active leases, and recent logs."""
        now_iso = format_utc_iso(now or utc_now())
        with self.write_tx() as conn:
            self._sweep_locked(conn, now_iso)
            keys = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, provider, key_alias, substr(key_fingerprint, 1, 12) AS fp_prefix,
                           quota_group, status, last_error_code, last_error_msg, updated_at
                      FROM api_keys
                     ORDER BY provider, id
                    """
                ).fetchall()
            ]
            quotas = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT q.id, k.key_alias, q.key_id, q.model_name, q.status,
                           q.requests_today, q.tokens_today, q.consecutive_errors,
                           q.last_used_at, q.cooldown_until, q.daily_reset_at
                      FROM api_key_quotas q
                      JOIN api_keys k ON k.id = q.key_id
                     ORDER BY k.key_alias, q.model_name
                    """
                ).fetchall()
            ]
            leases = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.lease_id, k.key_alias, l.key_id, l.worker_id,
                           l.model_name, l.acquired_at, l.expires_at
                      FROM api_key_leases l
                      JOIN api_keys k ON k.id = l.key_id
                     ORDER BY l.acquired_at DESC
                    """
                ).fetchall()
            ]
            logs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT u.id, k.key_alias, u.job_id, u.worker_id, u.provider,
                           u.model_name, u.outcome, u.http_status, u.latency_ms,
                           u.tokens_used, u.error_detail, u.created_at
                      FROM key_usage_logs u
                      LEFT JOIN api_keys k ON k.id = u.key_id
                     ORDER BY u.id DESC
                     LIMIT ?
                    """,
                    (int(log_limit),),
                ).fetchall()
            ]
        return StatusSnapshot(keys=keys, quotas=quotas, active_leases=leases, recent_logs=logs)

    def reset_key(
        self,
        alias_or_id: str,
        *,
        model_name: str | None = None,
        now: dt.datetime | None = None,
    ) -> bool:
        """Manually reset a key (and all or one quota bucket) back to ACTIVE."""
        now_iso = format_utc_iso(now or utc_now())
        with self.write_tx() as conn:
            if alias_or_id.isdigit():
                row = conn.execute(
                    "SELECT id FROM api_keys WHERE id = ?", (int(alias_or_id),)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM api_keys WHERE key_alias = ?", (alias_or_id,)
                ).fetchone()
            if row is None:
                return False
            key_id = int(row["id"])
            if model_name:
                conn.execute(
                    """
                    UPDATE api_key_quotas
                       SET status = 'ACTIVE',
                           requests_today = 0,
                           tokens_today = 0,
                           consecutive_errors = 0,
                           cooldown_until = NULL,
                           daily_reset_at = NULL,
                           updated_at = ?
                     WHERE key_id = ? AND model_name = ?
                    """,
                    (now_iso, key_id, model_name),
                )
            else:
                conn.execute(
                    """
                    UPDATE api_keys
                       SET status = 'ACTIVE',
                           last_error_code = NULL,
                           last_error_msg = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, key_id),
                )
                conn.execute(
                    """
                    UPDATE api_key_quotas
                       SET status = 'ACTIVE',
                           requests_today = 0,
                           tokens_today = 0,
                           consecutive_errors = 0,
                           cooldown_until = NULL,
                           daily_reset_at = NULL,
                           updated_at = ?
                     WHERE key_id = ?
                    """,
                    (now_iso, key_id),
                )
            return True
