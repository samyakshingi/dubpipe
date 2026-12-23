"""Lifecycle auto-expirer, safe garbage collector, and DLQ retry helper."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from flowrelay.config.settings import (
    AUTO_EXPIRE_HOURS,
    GC_RETENTION_HOURS,
    MAX_JOB_RETRIES,
    REPO_ROOT,
    settings,
)
from flowrelay.database.models import DubRun, Job, JobStatus
from flowrelay.database.session import SessionLocal
from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("Watchdog")

# Never expire or delete local files for active/in-flight/paused/approved jobs.
PROTECTED_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.QUEUED,
        JobStatus.DUBBING,
        JobStatus.DUB_PAUSED_NO_KEYS,
        JobStatus.PUBLISHING_NOW,
        JobStatus.APPROVED,
    }
)


def _as_utc(dt_val: datetime | None) -> datetime:
    if dt_val is None:
        return datetime.now(timezone.utc)
    if dt_val.tzinfo is None:
        return dt_val.replace(tzinfo=timezone.utc)
    return dt_val.astimezone(timezone.utc)


def _safe_unlink(candidate: Path, *, allowed_roots: tuple[Path, ...]) -> bool:
    """Delete `candidate` only if it resolves strictly inside one of `allowed_roots`."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    in_allowed = False
    for root in allowed_roots:
        try:
            resolved.relative_to(root.resolve())
            in_allowed = True
            break
        except ValueError:
            continue
    if not in_allowed or not resolved.is_file():
        return False
    try:
        resolved.unlink()
        return True
    except OSError as exc:
        logger.error("Error purging file '%s': %s", resolved, exc)
        return False


def run_auto_expirer(
    db_session: Session | None = None,
    *,
    now_utc: datetime | None = None,
    downloads_dir: Path | None = None,
    media_serve_dir: Path | None = None,
) -> int:
    """Expire ONLY IN_REVIEW jobs older than AUTO_EXPIRE_HOURS (never protected statuses)."""
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    allowed = (
        (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve(),
        (downloads_dir or settings.DOWNLOADS_DIR).resolve(),
    )
    try:
        now = _as_utc(now_utc)
        cutoff = now - timedelta(hours=AUTO_EXPIRE_HOURS)
        stale_jobs = (
            db_session.query(Job)
            .filter(Job.status == JobStatus.IN_REVIEW, Job.created_at < cutoff)
            .all()
        )
        expired_count = 0
        for job in stale_jobs:
            if job.status in PROTECTED_STATUSES:
                continue
            job.status = JobStatus.EXPIRED
            job.updated_at = now
            expired_count += 1
            for post in job.posts:
                for raw_path in post.asset_paths or []:
                    if raw_path:
                        p = Path(str(raw_path))
                        if _safe_unlink(p, allowed_roots=allowed):
                            logger.info("Purged expired media file: %s", p)
        if expired_count > 0:
            db_session.commit()
            logger.info("Auto-expirer: transitioned %d stale jobs to EXPIRED.", expired_count)
        return expired_count
    finally:
        if close_session:
            db_session.close()


def run_garbage_collector(
    db_session: Session | None = None,
    *,
    now_utc: datetime | None = None,
    downloads_dir: Path | None = None,
    media_serve_dir: Path | None = None,
    workspaces_dir: Path | None = None,
    clean_dubpipe_workspaces: bool | None = None,
) -> int:
    """Purge FlowRelay downloads, staged files, preview proxies, and terminal `fr_*` workspaces.

    Never touches PROTECTED_STATUSES or manual (non-`fr_`) DubPipe workspaces.
    """
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    serve_root = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
    previews_root = (serve_root / "previews").resolve()
    dl_root = (downloads_dir or settings.DOWNLOADS_DIR).resolve()
    ws_root = (workspaces_dir or (REPO_ROOT / "workspaces")).resolve()
    should_clean_ws = (
        settings.GC_CLEAN_DUBPIPE_WORKSPACES
        if clean_dubpipe_workspaces is None
        else bool(clean_dubpipe_workspaces)
    )
    allowed = (serve_root, dl_root)
    try:
        now = _as_utc(now_utc)
        cutoff = now - timedelta(hours=GC_RETENTION_HOURS)
        terminal_jobs = (
            db_session.query(Job)
            .filter(
                Job.status.in_([JobStatus.PUBLISHED, JobStatus.DECLINED, JobStatus.EXPIRED]),
                Job.updated_at < cutoff,
            )
            .all()
        )
        purged_files = 0
        for job in terminal_jobs:
            if job.status in PROTECTED_STATUSES:
                continue
            for post in job.posts:
                for raw_path in post.asset_paths or []:
                    if raw_path and _safe_unlink(Path(str(raw_path)), allowed_roots=allowed):
                        purged_files += 1
            preview_file = previews_root / f"prev_{job.job_id}.mp4"
            if _safe_unlink(preview_file, allowed_roots=(previews_root,)):
                purged_files += 1
            dub_runs = db_session.query(DubRun).filter(DubRun.job_id == job.job_id).all()
            for run in dub_runs:
                if run.staged_media_filename:
                    staged = serve_root / Path(run.staged_media_filename).name
                    if _safe_unlink(staged, allowed_roots=(serve_root,)):
                        purged_files += 1
                if should_clean_ws and run.dubpipe_job_id:
                    dp_name = Path(run.dubpipe_job_id).name
                    if dp_name == run.dubpipe_job_id and dp_name.startswith("fr_"):
                        ws_candidate = (ws_root / dp_name).resolve()
                        if ws_candidate.parent == ws_root and ws_candidate.is_dir():
                            try:
                                shutil.rmtree(ws_candidate)
                                purged_files += 1
                                logger.info("Removed terminal workspace: %s", ws_candidate)
                            except OSError as exc:
                                logger.error("Error removing workspace '%s': %s", ws_candidate, exc)
        logger.info("Garbage Collector: purged %d old FlowRelay items.", purged_files)
        return purged_files
    finally:
        if close_session:
            db_session.close()


def handle_job_failure(
    job_id: int,
    exception_trace: str,
    db_session: Session | None = None,
    *,
    secret_to_redact: str | None = None,
) -> None:
    """Increment retry_count; move to FAILED_PUBLISH DLQ once retries hit MAX_JOB_RETRIES."""
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    try:
        job = db_session.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            return
        safe_trace = (
            exception_trace.replace(secret_to_redact, "<REDACTED>")
            if secret_to_redact
            else exception_trace
        )
        job.retry_count = int(job.retry_count or 0) + 1
        job.error_log = safe_trace[:1000]
        if job.retry_count >= MAX_JOB_RETRIES:
            job.status = JobStatus.FAILED_PUBLISH
            logger.error("Job #%d exceeded max retries (%d) -> FAILED_PUBLISH.", job_id, MAX_JOB_RETRIES)
        else:
            job.status = JobStatus.APPROVED
            logger.warning("Job #%d failed attempt %d; queued for retry.", job_id, job.retry_count)
        db_session.commit()
    finally:
        if close_session:
            db_session.close()
