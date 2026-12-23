"""SQLite WAL engine and session factory anchored to settings.DATABASE_PATH."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from flowrelay.config.settings import settings


def _apply_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode = WAL;")
        cursor.execute("PRAGMA busy_timeout = 30000;")
        cursor.execute("PRAGMA foreign_keys = ON;")
        cursor.execute("PRAGMA synchronous = NORMAL;")
    finally:
        cursor.close()


def create_sqlite_engine(db_path: Path | None = None, *, echo: bool = False) -> Engine:
    """Create a WAL-configured SQLite engine for `db_path` (defaults to `settings.DATABASE_PATH`)."""
    target = (db_path or settings.DATABASE_PATH).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{target.as_posix()}"
    eng = create_engine(url, connect_args={"timeout": 30}, echo=echo)
    event.listen(eng, "connect", _apply_sqlite_pragmas)
    return eng


def create_session_factory(target_engine: Engine) -> sessionmaker[Session]:
    """Return a sessionmaker bound to `target_engine`."""
    return sessionmaker(autocommit=False, autoflush=False, bind=target_engine)


DB_FILE_PATH = str(settings.DATABASE_PATH)
DATABASE_URL = f"sqlite:///{settings.DATABASE_PATH.as_posix()}"

engine = create_sqlite_engine(settings.DATABASE_PATH)
SessionLocal = create_session_factory(engine)


def get_db() -> Generator[Session, None, None]:
    """Yield a scoped SQLAlchemy session and close it cleanly."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
