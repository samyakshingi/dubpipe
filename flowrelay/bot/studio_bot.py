"""Telegram DM Approval Studio (PTB v22): 2-part review cards, edits, publishing & commands."""

from __future__ import annotations

import asyncio
import json
import math
import re
import shutil
import subprocess
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from telegram import BotCommand, BotCommandScopeChat, MenuButtonCommands, Update
from telegram.error import TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from flowrelay.bot.keyboards import (
    build_approval_keyboard,
    build_redub_keyboard,
    parse_callback_data,
)
from flowrelay.config.settings import IST_TIMEZONE, REPO_ROOT, settings
from flowrelay.database.models import (
    DubRun,
    EditingSession,
    Job,
    JobStatus,
    MediaType,
    Post,
    ReviewStatus,
)
from flowrelay.publishers.base import BasePublisher
from flowrelay.scheduler.cron_engine import (
    get_cooldown_remaining_seconds,
    publish_job_now,
    run_scheduler_tick,
)
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.utils.preview_proxy import prepare_telegram_preview
from flowrelay.workers.dubpipe_client import DubPipeClient, redact_secrets
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue

logger = setup_logger("StudioBot")

_TG_TEXT_LIMIT = 4000
_TG_CAPTION_LIMIT = 1000
_TG_MODELS_MAX_LEN = 320
_TG_CONNECT_TIMEOUT = 30
_TG_UPLOAD_READ_TIMEOUT = 180
_TG_UPLOAD_WRITE_TIMEOUT = 180
_TG_POOL_TIMEOUT = 30
_HASHTAG_LINE_RE = re.compile(r"^(?:#[\w\u0900-\u097F\u0B80-\u0BFF]+\s*)+$")

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("status", "Job counts, publishers & queue depth"),
    ("queue", "List last 10 non-published jobs"),
    ("keys", "DubPipe API key rotator status"),
    ("retry", "Retry failed or paused job (/retry <id>)"),
    ("cancel", "Cancel active caption/dub edit session"),
    ("help", "Show all commands and usage"),
    ("start", "Show FlowRelay Studio command menu"),
)


def _format_models_line(models: str, max_len: int = _TG_MODELS_MAX_LEN) -> str:
    """Trim comma-separated model telemetry without chopping a model ID mid-word."""
    cleaned = " ".join((models or "").split())
    if not cleaned:
        return "n/a"
    if len(cleaned) <= max_len:
        return cleaned
    kept: list[str] = []
    for part in (p.strip() for p in cleaned.split(",") if p.strip()):
        candidate = ", ".join([*kept, part])
        if len(candidate) + 1 > max_len:
            break
        kept.append(part)
    if kept:
        return ", ".join(kept) + "…"
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def _probe_video_meta(video_path: Path) -> dict[str, int]:
    """Return display `width`, `height`, and rounded `duration` seconds via ffprobe."""
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,duration:stream_tags=rotate:stream_side_data=rotation:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        data = json.loads(proc.stdout)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        logger.debug("ffprobe metadata unavailable for %s: %s", video_path.name, exc)
        return {}

    streams = data.get("streams") or []
    stream = streams[0] if streams and isinstance(streams[0], dict) else {}
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}

    meta: dict[str, int] = {}
    width = stream.get("width")
    height = stream.get("height")
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        w_int, h_int = int(width), int(height)
        if w_int > 0 and h_int > 0:
            rotation = 0.0
            tags = stream.get("tags") or {}
            if isinstance(tags, dict) and tags.get("rotate") is not None:
                try:
                    rotation = float(tags["rotate"])
                except (ValueError, TypeError):
                    rotation = 0.0
            else:
                for item in stream.get("side_data_list") or []:
                    if isinstance(item, dict) and item.get("rotation") is not None:
                        try:
                            rotation = float(item["rotation"])
                            break
                        except (ValueError, TypeError):
                            continue
            if abs(int(round(rotation))) % 180 == 90:
                w_int, h_int = h_int, w_int
            meta["width"] = w_int
            meta["height"] = h_int

    raw_dur = stream.get("duration") or fmt.get("duration")
    if raw_dur is not None:
        try:
            dur_int = int(round(float(raw_dur)))
            if dur_int > 0:
                meta["duration"] = dur_int
        except (ValueError, TypeError):
            pass
    return meta


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_ist(dt_val: datetime | None) -> str:
    if dt_val is None:
        return "n/a"
    aware = dt_val.replace(tzinfo=timezone.utc) if dt_val.tzinfo is None else dt_val
    return aware.astimezone(IST_TIMEZONE).strftime("%d-%b %H:%M IST")


def _chunk_text(text: str, limit: int = _TG_TEXT_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return [c for c in chunks if c]


def parse_caption_and_hashtags(raw_text: str) -> tuple[str, list[str] | None]:
    """Split a trailing `#hashtag` line off a DM caption edit without mangling body text."""
    lines = raw_text.strip().splitlines()
    if not lines:
        return "", None
    hashtags: list[str] = []
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and _HASHTAG_LINE_RE.match(lines[-1].strip()):
        tag_line = lines.pop().strip()
        seen: set[str] = set()
        for tok in tag_line.split():
            cleaned = tok.strip()
            key = cleaned.lower()
            if cleaned.startswith("#") and key not in seen:
                seen.add(key)
                hashtags.append(cleaned)
    body = "\n".join(lines).strip()
    return body, (hashtags if hashtags else None)


def _resolve_config_path(raw: str | None) -> Path:
    if not raw:
        return settings.DUBPIPE_CONFIG_DEFAULT
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (REPO_ROOT / p).resolve()


class StudioBot:
    """Admin-only Telegram DM studio driving approval, hybrid edits, re-dubs, and IG publish."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        queue: DubPipeWorkerQueue,
        client: DubPipeClient,
        publisher: BasePublisher | None = None,
        publishers: Mapping[str, BasePublisher] | None = None,
        publish_lock: asyncio.Lock | None = None,
        admin_chat_id: str | int | None = None,
        tunnel_url: str | None = None,
        media_serve_dir: Path | None = None,
        preview_max_mb: int | None = None,
        bot: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.queue = queue
        self.client = client
        self.publisher = publisher
        if publishers is not None:
            self.publishers: dict[str, BasePublisher] = {
                str(k).strip().lower(): v for k, v in publishers.items()
            }
        elif publisher is not None:
            self.publishers = {"instagram": publisher}
        else:
            self.publishers = {}
        self.publish_lock = publish_lock or asyncio.Lock()
        self.admin_chat_id = str(
            admin_chat_id if admin_chat_id is not None else settings.TG_ADMIN_CHAT_ID
        ).strip()
        self.tunnel_url = (
            tunnel_url if tunnel_url is not None else settings.CLOUDFLARE_TUNNEL_URL
        ).strip()
        self.media_serve_dir = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
        self.preview_max_mb = (
            int(preview_max_mb) if preview_max_mb is not None else settings.TG_PREVIEW_MAX_MB
        )
        self._bot_override = bot
        self._app: Application | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def _bot(self) -> Any:
        if self._bot_override is not None:
            return self._bot_override
        if self._app is not None:
            return self._app.bot
        raise RuntimeError("StudioBot has no active Telegram Bot instance.")

    def _admin_chat_int(self) -> int:
        if not self.admin_chat_id:
            raise ValueError("TG_ADMIN_CHAT_ID is not configured.")
        return int(self.admin_chat_id)

    def _is_authorized(self, update: Update) -> bool:
        chat = getattr(update, "effective_chat", None)
        if chat is None or not self.admin_chat_id:
            return False
        allowed = str(chat.id) == self.admin_chat_id
        if not allowed:
            logger.warning("Ignored unauthorized Telegram access from chat_id=%s.", chat.id)
        return allowed

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def send_admin_notice(self, text: str) -> None:
        """Send a concise plain-text notification strictly to TG_ADMIN_CHAT_ID."""
        if not self.admin_chat_id:
            return
        safe_text = redact_secrets(text)
        for chunk in _chunk_text(safe_text):
            await self._bot.send_message(chat_id=self._admin_chat_int(), text=chunk)

    def _build_full_caption_text(self, post: Post) -> str:
        body = (post.cjp_caption or "").strip()
        tags = " ".join(
            t if str(t).startswith("#") else f"#{t}" for t in (post.hashtags or []) if str(t).strip()
        )
        return f"{body}\n\n{tags}".strip() if tags else body

    def _resolve_master_mp4(self, post: Post, dub_run: DubRun | None) -> Path | None:
        if dub_run is not None and dub_run.staged_media_filename:
            candidate = self.media_serve_dir / Path(dub_run.staged_media_filename).name
            if candidate.is_file():
                return candidate
        if dub_run is not None and dub_run.output_mp4_path:
            candidate = Path(dub_run.output_mp4_path)
            if candidate.is_file():
                return candidate
        for raw in post.asset_paths or []:
            candidate = Path(str(raw))
            if candidate.is_file():
                return candidate
        return None

    def _target_labels(self, job: Job, post: Post) -> str:
        brand = job.brand or post.brand
        labels: list[str] = []
        ig_ok = "instagram" in self.publishers and (
            brand is None or brand.publish_instagram is not False
        )
        yt_ok = (
            "youtube" in self.publishers
            and post.media_type == MediaType.REEL
            and (brand is None or brand.publish_youtube is not False)
        )
        if ig_ok:
            labels.append("IG Reels")
        if yt_ok:
            labels.append("YT Shorts")
        for key in self.publishers:
            if key not in {"instagram", "youtube"}:
                labels.append(key.title())
        return " + ".join(labels) if labels else "none"

    async def send_approval_card(self, job_id: int) -> None:
        """Send 2-part Approval Card: compact video preview + full caption w/ 8-button keyboard."""
        with self.session_factory() as db:
            job = db.query(Job).filter_by(job_id=job_id).first()
            if job is None or not job.posts:
                logger.error("Cannot send approval card: Job #%d missing.", job_id)
                return
            post = job.posts[0]
            dub_run = (
                db.query(DubRun)
                .filter_by(job_id=job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            target_lang = (dub_run.target_lang if dub_run else settings.DUBPIPE_DEFAULT_LANG).upper()
            voice = (dub_run.voice_used if dub_run else None) or "n/a"
            genre = (dub_run.genre_archetype if dub_run else None) or "n/a"
            qc_passed = dub_run.qc_passed if dub_run else None
            qc_summary = (dub_run.qc_summary_json or {}) if dub_run else {}
            warn_cnt = int(qc_summary.get("qc_warning_count", 0) or 0)
            models = (dub_run.models_used if dub_run else None) or "n/a"
            headline = (post.headline or "").strip()
            full_caption = self._build_full_caption_text(post)
            virality = job.ai_virality_score
            confidence = job.ai_confidence_score
            master_mp4 = self._resolve_master_mp4(post, dub_run)
            targets_label = self._target_labels(job, post)

        is_proxy = False
        preview_path: Path | None = None
        if master_mp4 is not None:
            previews_dir = self.media_serve_dir / "previews"
            preview_path, is_proxy = await prepare_telegram_preview(
                master_mp4, job_id, previews_dir, max_mb=self.preview_max_mb
            )

        qc_badge = "✅ Passed" if qc_passed else ("⚠️ Warnings" if qc_passed is False else "Pending")
        header_lines = [
            f"🎬 Job #{job_id} ({target_lang}) — Ready for Review",
            f"🎯 Targets: {targets_label}",
            f"🎙️ Voice: {voice} | Genre: {genre}",
            f"🛡️ QC: {qc_badge} ({warn_cnt} warnings)",
            f"🤖 Models: {_format_models_line(models)}",
        ]
        if is_proxy:
            header_lines.append("ℹ️ 720p preview shown; lossless master will publish to IG.")
        header_text = "\n".join(header_lines)[:_TG_CAPTION_LIMIT]

        chat_id = self._admin_chat_int()
        video_ack_timed_out = False
        if preview_path is not None and preview_path.is_file():
            video_meta = await asyncio.to_thread(_probe_video_meta, preview_path)
            try:
                with open(preview_path, "rb") as video_f:
                    await self._bot.send_video(
                        chat_id=chat_id,
                        video=video_f,
                        caption=header_text,
                        supports_streaming=True,
                        connect_timeout=_TG_CONNECT_TIMEOUT,
                        read_timeout=_TG_UPLOAD_READ_TIMEOUT,
                        write_timeout=_TG_UPLOAD_WRITE_TIMEOUT,
                        pool_timeout=_TG_POOL_TIMEOUT,
                        **video_meta,
                    )
            except TimedOut:
                video_ack_timed_out = True
                logger.warning(
                    "Telegram send_video ACK timed out for Job #%d; continuing to send caption card.",
                    job_id,
                )
        else:
            await self._bot.send_message(chat_id=chat_id, text=header_text)

        score_parts: list[str] = []
        if virality is not None:
            score_parts.append(f"🚀 Virality: {virality}/100")
        if confidence is not None:
            score_parts.append(f"🎯 Confidence: {confidence}/100")
        meta_line = " | ".join(score_parts)
        ack_note = (
            "⚠️ Video upload ACK timed out — check the video preview above."
            if video_ack_timed_out
            else ""
        )
        card_sections = [
            s for s in (ack_note, f"📌 {headline}" if headline else "", meta_line, full_caption) if s
        ]
        card_text = "\n\n".join(card_sections) if card_sections else f"Job #{job_id} ready."
        chunks = _chunk_text(card_text)
        keyboard = build_approval_keyboard(job_id)
        for idx, chunk in enumerate(chunks):
            markup = keyboard if idx == len(chunks) - 1 else None
            await self._bot.send_message(chat_id=chat_id, text=chunk, reply_markup=markup)

    async def _run_scheduled_queue_check(self) -> None:
        if not self.publishers:
            return
        with self.session_factory() as db:
            try:
                await run_scheduler_tick(
                    db,
                    None,
                    self.tunnel_url,
                    publishers=self.publishers,
                    media_serve_dir=self.media_serve_dir,
                    publish_lock=self.publish_lock,
                    on_publish_notify=self.send_admin_notice,
                )
            except Exception as exc:
                logger.error("Queued publish check failed: %s", redact_secrets(str(exc)))

    async def _run_post_now(self, job_id: int) -> None:
        if not self.publishers:
            await self.send_admin_notice(
                f"⚠️ Cannot publish Job #{job_id}: no publishers configured."
            )
            return
        with self.session_factory() as db:
            try:
                await publish_job_now(
                    db,
                    job_id,
                    None,
                    self.tunnel_url,
                    publishers=self.publishers,
                    media_serve_dir=self.media_serve_dir,
                    expected_statuses={JobStatus.PUBLISHING_NOW},
                    publish_lock=self.publish_lock,
                    on_publish_notify=self.send_admin_notice,
                )
            except Exception as exc:
                logger.error("Instant publish failed for Job #%d: %s", job_id, redact_secrets(str(exc)))

    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        query = update.callback_query
        if query is None:
            return
        await query.answer()

        parsed = parse_callback_data(query.data)
        if parsed is None:
            return

        action, job_id, arg = parsed.action, parsed.job_id, parsed.arg
        if action == "redubmenu":
            await query.edit_message_reply_markup(reply_markup=build_redub_keyboard(job_id))
            return
        if action == "back":
            await query.edit_message_reply_markup(reply_markup=build_approval_keyboard(job_id))
            return

        chat_id = str(update.effective_chat.id)
        now = _utc_now()

        if action == "approve":
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=job_id).first()
                if job is None or not job.posts:
                    await query.edit_message_text(f"❌ Job #{job_id} not found.")
                    return
                if job.status != JobStatus.IN_REVIEW:
                    await query.edit_message_text(
                        f"ℹ️ Job #{job_id} is currently '{job.status.value}'."
                    )
                    return
                job.status = JobStatus.APPROVED
                job.updated_at = now
                job.posts[0].review_status = ReviewStatus.APPROVED
                job.posts[0].approved_at = now
                targets_label = self._target_labels(job, job.posts[0])
                remaining_sec = get_cooldown_remaining_seconds(db_session=db, now_utc=now)
                db.commit()
            if remaining_sec <= 0.0:
                await query.edit_message_text(
                    f"✅ Added Job #{job_id} to queue — 2h window is clear, "
                    f"publishing to {targets_label} now!"
                )
                if self.publishers:
                    self._spawn_bg(self._run_scheduled_queue_check())
            else:
                mins_left = int(math.ceil(remaining_sec / 60.0))
                ready_at = now + timedelta(seconds=remaining_sec)
                await query.edit_message_text(
                    f"✅ Added Job #{job_id} to queue — 2h cooldown active ({mins_left}m left). "
                    f"Will auto-publish after {_format_ist(ready_at)}."
                )
            return

        if action == "postnow":
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=job_id).first()
                if job is None or not job.posts:
                    await query.edit_message_text(f"❌ Job #{job_id} not found.")
                    return
                if job.status not in {JobStatus.IN_REVIEW, JobStatus.APPROVED}:
                    await query.edit_message_text(
                        f"ℹ️ Job #{job_id} cannot post from status '{job.status.value}'."
                    )
                    return
                job.status = JobStatus.PUBLISHING_NOW
                job.updated_at = now
                job.posts[0].review_status = ReviewStatus.APPROVED
                job.posts[0].approved_at = now
                targets_label = self._target_labels(job, job.posts[0])
                db.commit()
            await query.edit_message_text(f"⚡ Publishing Job #{job_id} to {targets_label} now...")
            self._spawn_bg(self._run_post_now(job_id))
            return

        if action == "delay":
            target_dt = now + timedelta(hours=2)
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=job_id).first()
                if job is None or not job.posts:
                    await query.edit_message_text(f"❌ Job #{job_id} not found.")
                    return
                job.status = JobStatus.APPROVED
                job.updated_at = now
                job.posts[0].review_status = ReviewStatus.APPROVED
                job.posts[0].approved_at = now
                job.posts[0].target_publish_time = target_dt
                db.commit()
            await query.edit_message_text(
                f"⏳ Job #{job_id} delayed +2h — scheduled for {_format_ist(target_dt)}."
            )
            return

        if action == "copycap":
            with self.session_factory() as db:
                post = db.query(Post).filter_by(job_id=job_id).first()
                if post is None:
                    await self.send_admin_notice(f"❌ Job #{job_id} caption not found.")
                    return
                plain_copy = self._build_full_caption_text(post)
            await self._bot.send_message(chat_id=self._admin_chat_int(), text=plain_copy)
            return

        if action == "decline":
            staged_to_remove: list[Path] = [self.media_serve_dir / "previews" / f"prev_{job_id}.mp4"]
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=job_id).first()
                if job is None:
                    await query.edit_message_text(f"❌ Job #{job_id} not found.")
                    return
                job.status = JobStatus.DECLINED
                job.updated_at = now
                for post in job.posts:
                    post.review_status = ReviewStatus.REJECTED
                for dub_run in db.query(DubRun).filter_by(job_id=job_id).all():
                    if dub_run.staged_media_filename:
                        staged_to_remove.append(
                            self.media_serve_dir / Path(dub_run.staged_media_filename).name
                        )
                db.query(EditingSession).filter_by(job_id=job_id).delete()
                db.commit()
            for p in staged_to_remove:
                try:
                    resolved = p.resolve()
                    resolved.relative_to(self.media_serve_dir)
                    if resolved.is_file():
                        resolved.unlink()
                except (OSError, ValueError):
                    pass
            await query.edit_message_text(f"❌ Job #{job_id} declined and archived.")
            return

        if action == "editcap":
            with self.session_factory() as db:
                sess = db.query(EditingSession).filter_by(chat_id=chat_id).first()
                if sess is None:
                    db.add(EditingSession(chat_id=chat_id, job_id=job_id, mode="caption"))
                else:
                    sess.job_id = job_id
                    sess.mode = "caption"
                    sess.created_at = now
                db.commit()
            await self.send_admin_notice(
                f"📝 Reply with the new caption + hashtags for Job #{job_id} (or send /cancel):"
            )
            return

        if action == "editdub":
            with self.session_factory() as db:
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                if dub_run is None:
                    await self.send_admin_notice(f"❌ No DubRun found for Job #{job_id}.")
                    return
                dp_id = dub_run.dubpipe_job_id
                cfg_path = _resolve_config_path(dub_run.dub_config)
                sess = db.query(EditingSession).filter_by(chat_id=chat_id).first()
                if sess is None:
                    db.add(EditingSession(chat_id=chat_id, job_id=job_id, mode="dub_feedback"))
                else:
                    sess.job_id = job_id
                    sess.mode = "dub_feedback"
                    sess.created_at = now
                db.commit()

            insp = await self.client.inspect_job(dp_id, cfg_path)
            segs = (insp.parsed_json or {}).get("segments") or [] if insp.status == "ok" else []
            if segs:
                lines = [
                    f"{s.get('id')}. {s.get('target_text') or ''}" for s in segs
                ]
                await self.send_admin_notice(f"📜 Job #{job_id} Script:\n" + "\n".join(lines))
            await self.send_admin_notice(
                f"✏️ Reply with your edit for Job #{job_id}:\n"
                "• Direct line edit: 3: नई हिंदी लाइन।\n"
                "• Switch voice: voice: Orus\n"
                "• Or describe freely: line 2 sounds too formal, make it darker and shorter\n"
                "Send /cancel to abort."
            )
            return

        if action == "redub":
            if arg == "speechify":
                cfg_path = settings.SPEECHIFY_CONFIG_PATH
                force_stage = "synthesize"
            elif arg == "full":
                cfg_path = settings.DUBPIPE_CONFIG_DEFAULT
                force_stage = "translate"
            else:
                cfg_path = settings.DUBPIPE_CONFIG_DEFAULT
                force_stage = "synthesize"
            with self.session_factory() as db:
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                if dub_run is not None:
                    dub_run.dub_config = str(cfg_path)
                    dub_run.updated_at = now
                    db.commit()
            await self.queue.enqueue_redub(job_id, config_path=cfg_path, force_stage=force_stage)
            await query.edit_message_text(
                f"🔄 Re-dubbing Job #{job_id} ({arg})... I'll send the updated preview shortly."
            )

    async def handle_admin_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        msg = update.message
        if msg is None or not msg.text:
            return
        chat_id = str(update.effective_chat.id)
        text = msg.text.strip()

        with self.session_factory() as db:
            sess = db.query(EditingSession).filter_by(chat_id=chat_id).first()
            if sess is None:
                await msg.reply_text("No active edit session. Send /help for commands.")
                return
            job_id = int(sess.job_id)
            mode = str(sess.mode)
            if mode == "caption":
                post = db.query(Post).filter_by(job_id=job_id).first()
                if post is not None:
                    body, parsed_tags = parse_caption_and_hashtags(text)
                    post.cjp_caption = body
                    if parsed_tags is not None:
                        post.hashtags = parsed_tags
                    post.review_status = ReviewStatus.MODIFIED
                db.delete(sess)
                db.commit()
            else:
                db.delete(sess)
                db.commit()

        if mode == "caption":
            await msg.reply_text(f"✅ Caption updated for Job #{job_id}.")
            await self.send_approval_card(job_id)
            return

        if mode == "dub_feedback":
            await msg.reply_text(f"🛠️ Applying edit to Job #{job_id}...")
            ok, summary = await self.queue.enqueue_feedback_edit(job_id, text)
            if ok:
                await msg.reply_text(
                    f"✅ Applied edit:\n{summary}\n\n"
                    "⏳ Re-rendering touched segments... I'll send the updated video shortly."
                )
            else:
                await msg.reply_text(
                    f"⚠️ Could not apply edit: {summary}\n"
                    "Tap 🎬 Edit Dub / Voice to try again."
                )

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        with self.session_factory() as db:
            counts = {st: db.query(Job).filter_by(status=st).count() for st in JobStatus}
        lines = [
            f"📊 FlowRelay Status ({_format_ist(_utc_now())})",
            f"QUEUED: {counts[JobStatus.QUEUED]} | DUBBING: {counts[JobStatus.DUBBING]}",
            f"PAUSED_QUOTA: {counts[JobStatus.DUB_PAUSED_NO_KEYS]} | IN_REVIEW: {counts[JobStatus.IN_REVIEW]}",
            f"APPROVED: {counts[JobStatus.APPROVED]} | PUBLISHING_NOW: {counts[JobStatus.PUBLISHING_NOW]}",
            f"PUBLISHED: {counts[JobStatus.PUBLISHED]}",
            f"FAILED_DUB: {counts[JobStatus.FAILED_DUB]} | FAILED_PUBLISH: {counts[JobStatus.FAILED_PUBLISH]}",
            f"Publishers: IG={'ON' if 'instagram' in self.publishers else 'OFF'} | YT={'ON' if 'youtube' in self.publishers else 'OFF'}",
            f"GPU Queue Depth: {self.queue._queue.qsize()}",
        ]
        await update.message.reply_text("\n".join(lines))

    async def cmd_queue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        with self.session_factory() as db:
            jobs = (
                db.query(Job)
                .filter(Job.status != JobStatus.PUBLISHED)
                .order_by(Job.updated_at.desc())
                .limit(10)
                .all()
            )
            if not jobs:
                await update.message.reply_text("Queue is empty (no pending jobs).")
                return
            lines = ["📋 Recent Active Jobs:"]
            for job in jobs:
                dub = (
                    db.query(DubRun)
                    .filter_by(job_id=job.job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                voice = dub.voice_used if dub and dub.voice_used else "-"
                retry_txt = (
                    f" | retry {_format_ist(dub.pause_retry_at)}"
                    if dub and dub.pause_retry_at
                    else ""
                )
                lines.append(f"• #{job.job_id}: {job.status.value} | voice={voice}{retry_txt}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_keys(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        res = await self.client._exec(["keys", "status", "--logs", "5"], expect_json=False)
        body = redact_secrets((res.stdout or res.stderr_tail or "No output.").strip())
        await update.message.reply_text(body[:3800])

    async def cmd_retry(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update):
            return
        args = context.args or []
        if not args or not args[0].isdigit():
            await update.message.reply_text("Usage: /retry <job_id>")
            return
        job_id = int(args[0])
        with self.session_factory() as db:
            job = db.query(Job).filter_by(job_id=job_id).first()
            if job is None:
                await update.message.reply_text(f"Job #{job_id} not found.")
                return
            if job.status == JobStatus.FAILED_PUBLISH:
                job.retry_count = 0
                job.status = JobStatus.PUBLISHING_NOW
                job.updated_at = _utc_now()
                db.commit()
                self._spawn_bg(self._run_post_now(job_id))
                await update.message.reply_text(f"🔁 Retrying publish for Job #{job_id} now.")
                return
            if job.status in {JobStatus.FAILED_DUB, JobStatus.DUB_PAUSED_NO_KEYS}:
                dub = (
                    db.query(DubRun)
                    .filter_by(job_id=job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                action = "caption_only" if (dub and dub.pause_stage == "caption") else "resume"
                await self.queue.enqueue_job(job_id, action=action)  # type: ignore[arg-type]
                await update.message.reply_text(
                    f"🔁 Re-enqueued Job #{job_id} ({action})."
                )
                return
            await update.message.reply_text(
                f"Job #{job_id} status '{job.status.value}' is not retryable."
            )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        chat_id = str(update.effective_chat.id)
        with self.session_factory() as db:
            deleted = db.query(EditingSession).filter_by(chat_id=chat_id).delete()
            db.commit()
        if deleted:
            await update.message.reply_text("✅ Cancelled active edit session.")
        else:
            await update.message.reply_text("No active edit session to cancel.")

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not self._is_authorized(update):
            return
        lines = ["FlowRelay Studio Commands:"]
        lines.extend(f"/{cmd} — {desc}" for cmd, desc in BOT_COMMANDS)
        await update.message.reply_text("\n".join(lines))

    async def register_command_menu(self) -> None:
        """Register Telegram's native `/` menu button strictly for TG_ADMIN_CHAT_ID."""
        if not self.admin_chat_id:
            return
        chat_id = self._admin_chat_int()
        commands = [BotCommand(command=cmd, description=desc) for cmd, desc in BOT_COMMANDS]
        try:
            await self._bot.set_my_commands(
                commands=commands,
                scope=BotCommandScopeChat(chat_id=chat_id),
            )
            await self._bot.set_chat_menu_button(
                chat_id=chat_id,
                menu_button=MenuButtonCommands(),
            )
            logger.info("Registered %d Telegram bot menu commands for admin chat.", len(commands))
        except Exception as exc:
            logger.warning(
                "Could not register Telegram command menu: %s",
                redact_secrets(str(exc)),
            )

    def build_application(self, bot_token: str | None = None) -> Application:
        """Build python-telegram-bot v22 Application (never calls run_polling!)."""
        token = (bot_token or settings.TG_BOT_TOKEN).strip()
        if not token:
            raise ValueError("TG_BOT_TOKEN is required to build StudioBot Application.")
        app = (
            Application.builder()
            .token(token)
            .connect_timeout(_TG_CONNECT_TIMEOUT)
            .read_timeout(_TG_UPLOAD_READ_TIMEOUT)
            .write_timeout(_TG_UPLOAD_WRITE_TIMEOUT)
            .pool_timeout(_TG_POOL_TIMEOUT)
            .build()
        )
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("queue", self.cmd_queue))
        app.add_handler(CommandHandler("keys", self.cmd_keys))
        app.add_handler(CommandHandler("retry", self.cmd_retry))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("start", self.cmd_help))
        app.add_handler(CallbackQueryHandler(self.handle_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_admin_text))
        self._app = app
        return app
