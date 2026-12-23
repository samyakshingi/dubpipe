"""Offline tests for SQLite WAL pragmas, idempotent migrations, and new v2.1 ORM tables."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import (
    Brand,
    DubRun,
    EditingSession,
    Job,
    JobStatus,
    MediaType,
    Post,
)
from flowrelay.database.session import create_sqlite_engine


def test_ensure_schema_idempotent_wal_and_v21_models(tmp_path: Path) -> None:
    db_file = tmp_path / "flowrelay_test.db"
    engine = create_sqlite_engine(db_file)

    first = ensure_schema(engine)
    assert first["seeded_brand"] is True

    second = ensure_schema(engine)
    assert second["seeded_brand"] is False
    assert second["added_columns"] == []

    with engine.connect() as conn:
        journal = conn.execute(text("PRAGMA journal_mode;")).scalar()
        busy = conn.execute(text("PRAGMA busy_timeout;")).scalar()
        fk = conn.execute(text("PRAGMA foreign_keys;")).scalar()
        indexes = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
            ).fetchall()
        }

    assert str(journal).lower() == "wal"
    assert int(busy) == 30000
    assert int(fk) == 1
    assert {"idx_posts_phash", "idx_posts_sha256_hash", "idx_jobs_status"} <= indexes

    # Confirm all PRD-09 JobStatus enum states exist and persist cleanly
    expected_statuses = {
        "QUEUED",
        "DUBBING",
        "DUB_PAUSED_NO_KEYS",
        "FAILED_DUB",
        "IN_REVIEW",
        "REGENERATE_REQUESTED",
        "APPROVED",
        "PUBLISHING_NOW",
        "PUBLISHED",
        "FAILED_PUBLISH",
        "EXPIRED",
        "DECLINED",
    }
    assert {s.value for s in JobStatus} == expected_statuses

    with Session(engine) as session:
        brand = session.query(Brand).filter_by(brand_name="default_hinglish").one()
        assert brand.dub_enabled is True
        assert brand.dub_target_lang == "hi"
        assert brand.dub_voice == "auto"

        job = Job(
            brand_id=brand.brand_id,
            source_platform="telegram",
            status=JobStatus.DUB_PAUSED_NO_KEYS,
        )
        session.add(job)
        session.flush()

        post = Post(
            job_id=job.job_id,
            brand_id=brand.brand_id,
            media_type=MediaType.REEL,
            asset_paths=["downloads/reel.mp4"],
            external_permalink="https://instagram.com/reel/abc123",
        )
        dub_run = DubRun(
            job_id=job.job_id,
            dubpipe_job_id="reel_hi_001",
            dub_config="configs/expressive_gemini.yaml",
            target_lang="hi",
            voice_used="gemini_preset_fenrir",
            qc_passed=True,
        )
        edit_sess = EditingSession(chat_id="123456", job_id=job.job_id, mode="dub_feedback")
        session.add_all([post, dub_run, edit_sess])
        session.commit()

        assert session.query(DubRun).filter_by(dubpipe_job_id="reel_hi_001").count() == 1
        loaded_sess = session.query(EditingSession).filter_by(chat_id="123456").one()
        assert loaded_sess.mode == "dub_feedback"

    engine.dispose()
