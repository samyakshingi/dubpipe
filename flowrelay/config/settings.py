"""Unified root-.env configuration loader and absolute path registry for FlowRelay."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

logger = logging.getLogger("flowrelay.config.settings")

FLOWRELAY_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = FLOWRELAY_ROOT.parent

# Timezone & Scheduling Constants
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")
IST_MORNING_WINDOW: tuple[int, int] = (8, 10)
IST_EVENING_WINDOW: tuple[int, int] = (19, 22)
MIN_PUBLISH_COOLDOWN_MINUTES = 120
AUTO_EXPIRE_HOURS = 6
GC_RETENTION_HOURS = 24
MAX_JOB_RETRIES = 3

_WARNED_ALIASES: set[str] = set()


def _load_env_file(env_file: Path | None = None) -> None:
    """Load root `<repo_root>/.env` (or explicit `FLOWRELAY_ENV_FILE`) without overriding env."""
    if env_file is not None:
        if env_file.is_file():
            load_dotenv(env_file, override=False)
        return
    explicit = os.environ.get("FLOWRELAY_ENV_FILE", "").strip()
    target = Path(explicit) if explicit else (REPO_ROOT / ".env")
    if target.is_file():
        load_dotenv(target, override=False)


def _env_with_alias(primary: str, legacy: str | None = None, default: str = "") -> str:
    """Read `primary` env var first; fall back to `legacy` with a one-time deprecation warning."""
    val = os.environ.get(primary, "").strip()
    if val:
        return val
    if legacy:
        legacy_val = os.environ.get(legacy, "").strip()
        if legacy_val:
            warn_key = f"{legacy}->{primary}"
            if warn_key not in _WARNED_ALIASES:
                _WARNED_ALIASES.add(warn_key)
                logger.warning(
                    "Using legacy env var %s; please standardize on %s in root .env",
                    legacy,
                    primary,
                )
            return legacy_val
    return default


def _parse_optional_int(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        logger.warning("Invalid integer setting ignored (length=%d).", len(text))
        return None


def _parse_int(raw: str, default: int) -> int:
    parsed = _parse_optional_int(raw)
    return parsed if parsed is not None else default


def _resolve_path(raw: str, default: Path, base: Path = FLOWRELAY_ROOT) -> Path:
    text = raw.strip()
    if not text:
        return default.resolve()
    candidate = Path(text)
    if candidate.is_absolute():
        return candidate.resolve()
    normalized = text.replace("\\", "/")
    if normalized.startswith("flowrelay/"):
        return (REPO_ROOT / candidate).resolve()
    return (base / candidate).resolve()


def _parse_bool(raw: str, default: bool) -> bool:
    text = raw.strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_csv(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items if items else default


def _default_dubpipe_exe() -> Path:
    if os.name == "nt":
        return (REPO_ROOT / ".venv" / "Scripts" / "dubpipe.exe").resolve()
    return (REPO_ROOT / ".venv" / "bin" / "dubpipe").resolve()


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of canonical FlowRelay configuration with absolute paths."""

    TG_BOT_TOKEN: str
    TG_API_ID: int | None
    TG_API_HASH: str
    TG_ADMIN_CHAT_ID: str
    FLOWRELAY_INGESTION_CHAT_ID: str
    CLOUDFLARE_TUNNEL_URL: str
    INSTAGRAM_ACCOUNT_ID: str
    META_ACCESS_TOKEN: str
    META_GRAPH_API_VERSION: str
    DATABASE_PATH: Path
    PORT_LOCAL_SERVER: int
    DOWNLOADS_DIR: Path
    MEDIA_SERVE_DIR: Path
    SESSIONS_DIR: Path
    LOGS_DIR: Path
    DUBPIPE_EXE: Path
    DUBPIPE_CONFIG_DEFAULT: Path
    DUBPIPE_DEFAULT_LANG: str
    DUBPIPE_DEFAULT_STYLE: str
    DUBPIPE_MAX_CONCURRENT_JOBS: int
    DUBPIPE_SUBPROCESS_TIMEOUT_SEC: int = 2400
    DUB_PAUSE_FALLBACK_RETRY_MINUTES: int = 15
    DUB_POLL_INTERVAL_SECONDS: int = 60
    TG_PREVIEW_MAX_MB: int = 48
    GC_CLEAN_DUBPIPE_WORKSPACES: bool = True
    SPEECHIFY_CONFIG_PATH: Path = REPO_ROOT / "configs" / "compare_speechify.yaml"
    YOUTUBE_ENABLED: bool = False
    YOUTUBE_CLIENT_ID: str = ""
    YOUTUBE_CLIENT_SECRET: str = ""
    YOUTUBE_REFRESH_TOKEN: str = ""
    YOUTUBE_PRIVACY_STATUS: str = "public"
    YOUTUBE_CATEGORY_ID: str = "22"
    YOUTUBE_MADE_FOR_KIDS: bool = False
    YOUTUBE_CONTAINS_SYNTHETIC_MEDIA: bool = True
    YOUTUBE_DEFAULT_LANGUAGE: str = "hi"
    STUDIO_UI_ENABLED: bool = True
    STUDIO_UI_HOST: str = "127.0.0.1"
    STUDIO_UI_PORT: int = 8080
    STUDIO_UI_PASSWORD_HASH: str = ""
    STUDIO_UI_PASSWORD: str = ""
    STUDIO_UI_SESSION_SECRET: str = ""
    STUDIO_UI_SESSION_DAYS: int = 7
    STUDIO_UI_COOKIE_SECURE: str = "auto"
    STUDIO_UI_ALLOWED_ORIGINS: tuple[str, ...] = (
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://localhost:5173",
    )
    STUDIO_UI_DIST_DIR: Path = FLOWRELAY_ROOT / "web" / "dist"
    STUDIO_UI_MAX_UPLOAD_MB: int = 500
    DUBPIPE_ROTATOR_DB_PATH: Path = REPO_ROOT / "state" / "api_key_rotator.db"
    DUBPIPE_VOICE_CATALOG_PATH: Path = REPO_ROOT / "configs" / "style_guides" / "voice_catalog.yaml"
    IST_TIMEZONE: ZoneInfo = IST_TIMEZONE
    IST_MORNING_WINDOW: tuple[int, int] = IST_MORNING_WINDOW
    IST_EVENING_WINDOW: tuple[int, int] = IST_EVENING_WINDOW
    MIN_PUBLISH_COOLDOWN_MINUTES: int = MIN_PUBLISH_COOLDOWN_MINUTES
    AUTO_EXPIRE_HOURS: int = AUTO_EXPIRE_HOURS
    GC_RETENTION_HOURS: int = GC_RETENTION_HOURS
    MAX_JOB_RETRIES: int = MAX_JOB_RETRIES


def load_settings(*, env_file: Path | None = None, reset_warnings: bool = False) -> Settings:
    """Load root `.env` and construct a canonical `Settings` object with absolute paths."""
    if reset_warnings:
        _WARNED_ALIASES.clear()
    _load_env_file(env_file)

    default_db = FLOWRELAY_ROOT / "database" / "app.db"
    default_downloads = FLOWRELAY_ROOT / "downloads"
    default_media_serve = FLOWRELAY_ROOT / "media_out"
    default_sessions = FLOWRELAY_ROOT / "sessions"
    default_logs = FLOWRELAY_ROOT / "logs"
    default_dub_cfg = REPO_ROOT / "configs" / "expressive_gemini.yaml"
    default_speechify_cfg = REPO_ROOT / "configs" / "compare_speechify.yaml"

    return Settings(
        TG_BOT_TOKEN=_env_with_alias("TG_BOT_TOKEN"),
        TG_API_ID=_parse_optional_int(_env_with_alias("TG_API_ID")),
        TG_API_HASH=_env_with_alias("TG_API_HASH"),
        TG_ADMIN_CHAT_ID=_env_with_alias("TG_ADMIN_CHAT_ID", legacy="TG_ADMIN_USER_ID"),
        FLOWRELAY_INGESTION_CHAT_ID=_env_with_alias("FLOWRELAY_INGESTION_CHAT_ID"),
        CLOUDFLARE_TUNNEL_URL=_env_with_alias("CLOUDFLARE_TUNNEL_URL", legacy="TUNNEL_URL"),
        INSTAGRAM_ACCOUNT_ID=_env_with_alias("INSTAGRAM_ACCOUNT_ID", legacy="IG_USER_ID"),
        META_ACCESS_TOKEN=_env_with_alias("META_ACCESS_TOKEN", legacy="IG_ACCESS_TOKEN"),
        META_GRAPH_API_VERSION=_env_with_alias("META_GRAPH_API_VERSION", default="v26.0"),
        DATABASE_PATH=_resolve_path(_env_with_alias("DATABASE_PATH"), default_db),
        PORT_LOCAL_SERVER=_parse_int(_env_with_alias("PORT_LOCAL_SERVER"), 8000),
        DOWNLOADS_DIR=_resolve_path(_env_with_alias("DOWNLOADS_DIR"), default_downloads),
        MEDIA_SERVE_DIR=_resolve_path(_env_with_alias("MEDIA_SERVE_DIR"), default_media_serve),
        SESSIONS_DIR=_resolve_path(_env_with_alias("SESSIONS_DIR"), default_sessions),
        LOGS_DIR=_resolve_path(_env_with_alias("LOGS_DIR"), default_logs),
        DUBPIPE_EXE=_resolve_path(
            _env_with_alias("DUBPIPE_EXE"), _default_dubpipe_exe(), base=REPO_ROOT
        ),
        DUBPIPE_CONFIG_DEFAULT=_resolve_path(
            _env_with_alias("DUBPIPE_CONFIG_DEFAULT"), default_dub_cfg, base=REPO_ROOT
        ),
        DUBPIPE_DEFAULT_LANG=_env_with_alias("DUBPIPE_DEFAULT_LANG", default="hi"),
        DUBPIPE_DEFAULT_STYLE=_env_with_alias("DUBPIPE_DEFAULT_STYLE", default="light_hinglish"),
        DUBPIPE_MAX_CONCURRENT_JOBS=max(
            1, _parse_int(_env_with_alias("DUBPIPE_MAX_CONCURRENT_JOBS"), 1)
        ),
        DUBPIPE_SUBPROCESS_TIMEOUT_SEC=max(
            10, _parse_int(_env_with_alias("DUBPIPE_SUBPROCESS_TIMEOUT_SEC"), 2400)
        ),
        DUB_PAUSE_FALLBACK_RETRY_MINUTES=max(
            1, _parse_int(_env_with_alias("DUB_PAUSE_FALLBACK_RETRY_MINUTES"), 15)
        ),
        DUB_POLL_INTERVAL_SECONDS=max(
            5, _parse_int(_env_with_alias("DUB_POLL_INTERVAL_SECONDS"), 60)
        ),
        TG_PREVIEW_MAX_MB=max(
            1, _parse_int(_env_with_alias("TG_PREVIEW_MAX_MB"), 48)
        ),
        GC_CLEAN_DUBPIPE_WORKSPACES=_parse_bool(
            _env_with_alias("GC_CLEAN_DUBPIPE_WORKSPACES"), True
        ),
        SPEECHIFY_CONFIG_PATH=_resolve_path(
            _env_with_alias("SPEECHIFY_CONFIG_PATH"), default_speechify_cfg, base=REPO_ROOT
        ),
        YOUTUBE_ENABLED=_parse_bool(_env_with_alias("YOUTUBE_ENABLED"), False),
        YOUTUBE_CLIENT_ID=_env_with_alias("YOUTUBE_CLIENT_ID"),
        YOUTUBE_CLIENT_SECRET=_env_with_alias("YOUTUBE_CLIENT_SECRET"),
        YOUTUBE_REFRESH_TOKEN=_env_with_alias("YOUTUBE_REFRESH_TOKEN"),
        YOUTUBE_PRIVACY_STATUS=(
            _env_with_alias("YOUTUBE_PRIVACY_STATUS", default="public").lower()
            if _env_with_alias("YOUTUBE_PRIVACY_STATUS", default="public").lower()
            in {"public", "unlisted", "private"}
            else "public"
        ),
        YOUTUBE_CATEGORY_ID=_env_with_alias("YOUTUBE_CATEGORY_ID", default="22") or "22",
        YOUTUBE_MADE_FOR_KIDS=_parse_bool(_env_with_alias("YOUTUBE_MADE_FOR_KIDS"), False),
        YOUTUBE_CONTAINS_SYNTHETIC_MEDIA=_parse_bool(
            _env_with_alias("YOUTUBE_CONTAINS_SYNTHETIC_MEDIA"), True
        ),
        YOUTUBE_DEFAULT_LANGUAGE=_env_with_alias("YOUTUBE_DEFAULT_LANGUAGE", default="hi") or "hi",
        STUDIO_UI_ENABLED=_parse_bool(_env_with_alias("STUDIO_UI_ENABLED"), True),
        STUDIO_UI_HOST=_env_with_alias("STUDIO_UI_HOST", default="127.0.0.1") or "127.0.0.1",
        STUDIO_UI_PORT=max(1, _parse_int(_env_with_alias("STUDIO_UI_PORT"), 8080)),
        STUDIO_UI_PASSWORD_HASH=_env_with_alias("STUDIO_UI_PASSWORD_HASH"),
        STUDIO_UI_PASSWORD=_env_with_alias("STUDIO_UI_PASSWORD"),
        STUDIO_UI_SESSION_SECRET=_env_with_alias("STUDIO_UI_SESSION_SECRET"),
        STUDIO_UI_SESSION_DAYS=max(1, _parse_int(_env_with_alias("STUDIO_UI_SESSION_DAYS"), 7)),
        STUDIO_UI_COOKIE_SECURE=(
            _env_with_alias("STUDIO_UI_COOKIE_SECURE", default="auto").lower()
            if _env_with_alias("STUDIO_UI_COOKIE_SECURE", default="auto").lower()
            in {"true", "false", "auto"}
            else "auto"
        ),
        STUDIO_UI_ALLOWED_ORIGINS=_parse_csv(
            _env_with_alias("STUDIO_UI_ALLOWED_ORIGINS"),
            (
                "http://127.0.0.1:8080",
                "http://localhost:8080",
                "http://localhost:5173",
            ),
        ),
        STUDIO_UI_DIST_DIR=_resolve_path(
            _env_with_alias("STUDIO_UI_DIST_DIR"),
            FLOWRELAY_ROOT / "web" / "dist",
            base=FLOWRELAY_ROOT,
        ),
        STUDIO_UI_MAX_UPLOAD_MB=max(
            1, _parse_int(_env_with_alias("STUDIO_UI_MAX_UPLOAD_MB"), 500)
        ),
        DUBPIPE_ROTATOR_DB_PATH=_resolve_path(
            _env_with_alias("DUBPIPE_ROTATOR_DB_PATH"),
            REPO_ROOT / "state" / "api_key_rotator.db",
            base=REPO_ROOT,
        ),
        DUBPIPE_VOICE_CATALOG_PATH=_resolve_path(
            _env_with_alias("DUBPIPE_VOICE_CATALOG_PATH"),
            REPO_ROOT / "configs" / "style_guides" / "voice_catalog.yaml",
            base=REPO_ROOT,
        ),
    )


settings = load_settings()


def reload_settings(*, env_file: Path | None = None) -> Settings:
    """Refresh the module-level `settings` snapshot (used mainly in tests)."""
    global settings
    settings = load_settings(env_file=env_file, reset_warnings=True)
    return settings
