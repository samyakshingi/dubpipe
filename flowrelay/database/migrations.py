"""Idempotent SQLite schema migrations and default brand seeding for FlowRelay v2.1."""

from __future__ import annotations

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from flowrelay.database.models import Base, Brand

_BRAND_COLUMNS: dict[str, str] = {
    "dub_enabled": "BOOLEAN NOT NULL DEFAULT 1",
    "dub_config_path": "VARCHAR(255) NOT NULL DEFAULT 'configs/expressive_gemini.yaml'",
    "dub_target_lang": "VARCHAR(16) NOT NULL DEFAULT 'hi'",
    "dub_style": "VARCHAR(64) NOT NULL DEFAULT 'light_hinglish'",
    "dub_voice": "VARCHAR(64) NOT NULL DEFAULT 'auto'",
    "publish_instagram": "BOOLEAN NOT NULL DEFAULT 1",
    "publish_youtube": "BOOLEAN NOT NULL DEFAULT 1",
}

_POST_COLUMNS: dict[str, str] = {
    "external_permalink": "VARCHAR(512)",
    "publish_instagram_override": "BOOLEAN",
    "publish_youtube_override": "BOOLEAN",
}

_DUB_RUN_COLUMNS: dict[str, str] = {
    "pause_stage": "VARCHAR(32)",
}

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_posts_phash ON posts(phash)",
    "CREATE INDEX IF NOT EXISTS idx_posts_sha256_hash ON posts(sha256_hash)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)",
)


def _existing_columns(engine: Engine, table_name: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        return {str(row[1]) for row in rows}


def _add_missing_columns(engine: Engine, table_name: str, columns: dict[str, str]) -> list[str]:
    present = _existing_columns(engine, table_name)
    added: list[str] = []
    with engine.begin() as conn:
        for col_name, col_ddl in columns.items():
            if col_name not in present:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}"))
                added.append(f"{table_name}.{col_name}")
    return added


def ensure_schema(engine: Engine) -> dict[str, object]:
    """Idempotently create tables, add missing v2.1 columns/indexes, and seed default brand."""
    Base.metadata.create_all(engine)

    added_columns: list[str] = []
    added_columns.extend(_add_missing_columns(engine, "brands", _BRAND_COLUMNS))
    added_columns.extend(_add_missing_columns(engine, "posts", _POST_COLUMNS))
    added_columns.extend(_add_missing_columns(engine, "dub_runs", _DUB_RUN_COLUMNS))

    with engine.begin() as conn:
        for stmt in _INDEX_STATEMENTS:
            conn.execute(text(stmt))

    seeded_brand = False
    with Session(engine) as session:
        if session.query(Brand).count() == 0:
            session.add(
                Brand(
                    brand_name="default_hinglish",
                    tone_prompt="Engaging, punchy Hinglish storytelling reel",
                    is_active=True,
                    dub_enabled=True,
                    dub_config_path="configs/expressive_gemini.yaml",
                    dub_target_lang="hi",
                    dub_style="light_hinglish",
                    dub_voice="auto",
                    publish_instagram=True,
                    publish_youtube=True,
                )
            )
            session.commit()
            seeded_brand = True

    return {"added_columns": added_columns, "seeded_brand": seeded_brand}
