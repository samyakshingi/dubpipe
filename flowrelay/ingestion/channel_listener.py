"""Telethon MTProto single-channel listener, video validator, directive parser & dedup ingest."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from flowrelay.config.settings import REPO_ROOT, settings
from flowrelay.database.models import Brand, DubRun, Job, JobStatus, MediaType, Post, ReviewStatus
from flowrelay.utils.hashing import are_video_hashes_duplicate, compute_media_hashes
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue

logger = setup_logger("ChannelListener")

VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"})
_ALLOWED_LANGS = frozenset({"hi", "mr", "ta"})
_ALLOWED_STYLES = frozenset({"light_hinglish", "conversational", "pure_native"})
_DIRECTIVE_RE = re.compile(r"^(lang|voice|style|config)\s*:\s*(.+)$", re.IGNORECASE)


@dataclass(frozen=True)
class DropDirectives:
    """Optional caption overrides extracted from a private drop-channel video message."""

    lang: str | None = None
    voice: str | None = None
    style: str | None = None
    config_path: str | None = None
    raw_overrides: dict[str, str] = field(default_factory=dict)


def parse_chat_id(raw: str) -> int | str:
    """Normalize FLOWRELAY_INGESTION_CHAT_ID into int (-100...) or bare username."""
    text = (raw or "").strip()
    if not text:
        raise ValueError(
            "FLOWRELAY_INGESTION_CHAT_ID is empty; configure your private drop channel in root .env."
        )
    if text.lstrip("-").isdigit():
        return int(text)
    return text.lstrip("@")


def _extract_document_filename(document: Any) -> str:
    for attr in getattr(document, "attributes", None) or []:
        fname = getattr(attr, "file_name", None)
        if isinstance(fname, str) and fname.strip():
            return fname.strip()
    return ""


def extract_video_attachment(message: Any) -> tuple[bool, str]:
    """Return `(is_video, file_extension)` for Telegram videos and video documents."""
    if getattr(message, "video", None) is not None:
        doc = getattr(message, "document", None) or getattr(message, "video", None)
        fname = _extract_document_filename(doc)
        ext = Path(fname).suffix.lower() if fname else ""
        return True, (ext if ext in VIDEO_EXTENSIONS else ".mp4")

    document = getattr(message, "document", None)
    if document is not None:
        mime = str(getattr(document, "mime_type", "") or "").lower()
        fname = _extract_document_filename(document)
        ext = Path(fname).suffix.lower() if fname else ""
        if mime.startswith("video/"):
            return True, (ext if ext in VIDEO_EXTENSIONS else ".mp4")
        if ext in VIDEO_EXTENSIONS:
            return True, ext

    return False, ""


def _resolve_safe_config_name(raw_name: str) -> str | None:
    """Validate optional `config: <file.yaml>` strictly inside `<repo_root>/configs/`."""
    candidate_name = raw_name.strip()
    if not candidate_name or "\x00" in candidate_name:
        logger.warning("Rejected empty/invalid config directive.")
        return None
    if ".." in candidate_name or "/" in candidate_name or "\\" in candidate_name:
        logger.warning("Rejected unsafe config directive path traversal: %r", candidate_name)
        return None
    if Path(candidate_name).name != candidate_name:
        logger.warning("Rejected non-basename config directive: %r", candidate_name)
        return None
    configs_root = (REPO_ROOT / "configs").resolve()
    resolved = (configs_root / candidate_name).resolve()
    try:
        resolved.relative_to(configs_root)
    except ValueError:
        logger.warning("Rejected config directive escaping configs/: %r", candidate_name)
        return None
    return f"configs/{candidate_name}"


def parse_drop_directives(caption: str | None) -> DropDirectives:
    """Deterministically parse optional `lang:/voice:/style:/config:` lines from caption."""
    if not caption or not caption.strip():
        return DropDirectives()

    lang: str | None = None
    voice: str | None = None
    style: str | None = None
    config_rel: str | None = None
    raw_overrides: dict[str, str] = {}

    for raw_line in caption.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _DIRECTIVE_RE.match(line)
        if not match:
            continue
        key = match.group(1).lower()
        val = match.group(2).strip()
        if not val:
            continue
        if key == "lang":
            norm_lang = val.lower()
            if norm_lang in _ALLOWED_LANGS:
                lang = norm_lang
                raw_overrides["lang"] = norm_lang
            else:
                logger.warning("Ignoring unsupported lang directive: %r", val)
        elif key == "voice":
            voice = val
            raw_overrides["voice"] = val
        elif key == "style":
            norm_style = val.lower()
            if norm_style in _ALLOWED_STYLES:
                style = norm_style
                raw_overrides["style"] = norm_style
            else:
                logger.warning("Ignoring unsupported style directive: %r", val)
        elif key == "config":
            safe_rel = _resolve_safe_config_name(val)
            if safe_rel is not None:
                config_rel = safe_rel
                raw_overrides["config"] = safe_rel

    return DropDirectives(
        lang=lang,
        voice=voice,
        style=style,
        config_path=config_rel,
        raw_overrides=raw_overrides,
    )


async def ingest_channel_message(
    event_or_msg: Any,
    session_factory: sessionmaker[Session],
    queue: DubPipeWorkerQueue,
    notify_cb: Callable[[str], Awaitable[None]] | None = None,
    *,
    downloads_dir: Path | None = None,
    chat_id_override: int | str | None = None,
) -> int | None:
    """Download one dropped video, deduplicate, persist Job/Post/DubRun, and enqueue DubPipe."""
    # In Telethon, Event.message is a Message object, whereas Message.message is a caption str.
    raw_inner = getattr(event_or_msg, "message", None)
    message = (
        raw_inner if (raw_inner is not None and not isinstance(raw_inner, str)) else event_or_msg
    )
    is_video, ext = extract_video_attachment(message)
    if not is_video:
        logger.info("Ignoring non-video channel message id=%s.", getattr(message, "id", "?"))
        return None

    async def _notify(text: str) -> None:
        if notify_cb is None:
            return
        try:
            await notify_cb(text)
        except Exception as exc:
            logger.warning("Drop-channel notification failed: %s", exc)

    dl_dir = (downloads_dir or settings.DOWNLOADS_DIR).resolve()
    dl_dir.mkdir(parents=True, exist_ok=True)
    msg_id = int(getattr(message, "id", 0) or 0)
    chat_id = (
        chat_id_override
        if chat_id_override is not None
        else getattr(message, "chat_id", settings.FLOWRELAY_INGESTION_CHAT_ID)
    )
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    target_path = dl_dir / f"raw_{ts}_{msg_id}{ext}"

    downloaded = await message.download_media(file=str(target_path))
    if not downloaded:
        logger.error("Telethon download returned empty path for message id=%s.", msg_id)
        return None
    actual_path = Path(downloaded).resolve()
    if not actual_path.is_file():
        logger.error("Downloaded media missing on disk: %s", actual_path)
        return None

    hashes = await asyncio.to_thread(compute_media_hashes, actual_path)
    stored_phash = (
        hashes.composite_phash if len(hashes.frame_phashes) > 1 else hashes.phash
    )

    caption_text = getattr(message, "message", None) or getattr(message, "text", None) or ""
    directives = parse_drop_directives(str(caption_text))

    with session_factory() as db:
        candidates = (
            db.query(Post, Job)
            .join(Job, Job.job_id == Post.job_id)
            .filter(Job.status.notin_([JobStatus.DECLINED, JobStatus.FAILED_DUB]))
            .all()
        )
        for existing_post, existing_job in candidates:
            is_dup = False
            if existing_post.sha256_hash and existing_post.sha256_hash == hashes.sha256_hash:
                is_dup = True
            elif existing_post.phash and are_video_hashes_duplicate(
                hashes, existing_post.phash, threshold=5
            ):
                is_dup = True
            if is_dup:
                try:
                    actual_path.unlink(missing_ok=True)
                except OSError:
                    pass
                logger.warning(
                    "Duplicate reel skipped (msg_id=%s matches Job #%d).",
                    msg_id,
                    existing_job.job_id,
                )
                await _notify(
                    f"⚠️ Duplicate reel skipped (matches Job #{existing_job.job_id})."
                )
                return None

        brand = db.query(Brand).filter_by(is_active=True).order_by(Brand.brand_id.asc()).first()
        brand_id = brand.brand_id if brand is not None else None
        target_lang = (
            directives.lang
            or (brand.dub_target_lang if brand else None)
            or settings.DUBPIPE_DEFAULT_LANG
        )
        resolved_style = (
            directives.style
            or (brand.dub_style if brand else None)
            or settings.DUBPIPE_DEFAULT_STYLE
        )
        resolved_voice = (
            directives.voice
            or (brand.dub_voice if brand else None)
            or "auto"
        )
        resolved_config = (
            directives.config_path
            or (brand.dub_config_path if brand else None)
            or str(settings.DUBPIPE_CONFIG_DEFAULT)
        )

        job = Job(
            brand_id=brand_id,
            source_platform="telegram_channel",
            source_url=f"tg://channel/{chat_id}/{msg_id}",
            raw_content={
                "channel_id": str(chat_id),
                "message_id": msg_id,
                "raw_caption": str(caption_text),
                "directives": {
                    "lang": target_lang,
                    "style": resolved_style,
                    "voice": resolved_voice,
                    "config": resolved_config,
                    **directives.raw_overrides,
                },
            },
            status=JobStatus.QUEUED,
        )
        db.add(job)
        db.flush()

        post = Post(
            job_id=job.job_id,
            brand_id=brand_id,
            media_type=MediaType.REEL,
            asset_paths=[str(actual_path)],
            sha256_hash=hashes.sha256_hash,
            phash=stored_phash,
            dhash=hashes.dhash,
            review_status=ReviewStatus.PENDING,
        )
        dub_run = DubRun(
            job_id=job.job_id,
            dubpipe_job_id=f"fr_{job.job_id}_{target_lang}",
            dub_config=resolved_config,
            target_lang=target_lang,
        )
        db.add_all([post, dub_run])
        db.commit()
        created_job_id = int(job.job_id)

    await _notify(
        f"📥 Reel received (Job #{created_job_id}) — queued for {target_lang} dubbing."
    )
    await queue.enqueue_job(created_job_id, action="run")
    return created_job_id


def build_channel_listener_client(
    queue: DubPipeWorkerQueue,
    session_factory: sessionmaker[Session],
    notify_cb: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[Any, int | str]:
    """Build a Telethon client watching strictly `settings.FLOWRELAY_INGESTION_CHAT_ID`."""
    from telethon import TelegramClient, events

    if not settings.TG_API_ID or not settings.TG_API_HASH:
        raise ValueError("TG_API_ID and TG_API_HASH must be set in root .env.")
    target_chat = parse_chat_id(settings.FLOWRELAY_INGESTION_CHAT_ID)
    settings.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    session_path = str(settings.SESSIONS_DIR / "listener_client")

    client = TelegramClient(session_path, settings.TG_API_ID, settings.TG_API_HASH)

    @client.on(events.NewMessage(chats=[target_chat]))
    async def _on_new_channel_message(event: Any) -> None:
        await ingest_channel_message(
            event,
            session_factory,
            queue,
            notify_cb=notify_cb,
            chat_id_override=target_chat,
        )

    return client, target_chat
