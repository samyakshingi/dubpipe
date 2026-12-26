"""Async 24/7 rolling 2-hour queue publishing engine (Instagram Reels + YouTube Shorts)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.orm import Session

from flowrelay.config.settings import (
    FLOWRELAY_ROOT,
    IST_EVENING_WINDOW,
    IST_MORNING_WINDOW,
    IST_TIMEZONE,
    MAX_JOB_RETRIES,
    MIN_PUBLISH_COOLDOWN_MINUTES,
    REPO_ROOT,
    settings,
)
from flowrelay.database.models import (
    DubRun,
    Job,
    JobStatus,
    MediaType,
    Post,
    PostPublication,
    ReviewStatus,
)
from flowrelay.database.session import SessionLocal
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.publishers.youtube import YouTubeAuthExpiredError
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.utils.tunnel import build_public_media_url
from flowrelay.workers.dubpipe_client import redact_secrets

logger = setup_logger("CronEngine")


def build_async_scheduler() -> AsyncIOScheduler:
    """Create an AsyncIOScheduler locked to Asia/Kolkata (IST)."""
    return AsyncIOScheduler(timezone=IST_TIMEZONE)


def _as_utc(dt_val: datetime | None) -> datetime:
    if dt_val is None:
        return datetime.now(timezone.utc)
    if dt_val.tzinfo is None:
        return dt_val.replace(tzinfo=timezone.utc)
    return dt_val.astimezone(timezone.utc)


def is_within_ist_window(now_dt: datetime | None = None) -> bool:
    """Check whether `now_dt` falls inside 08:00-10:00 or 19:00-22:00 IST."""
    ist_dt = _as_utc(now_dt).astimezone(IST_TIMEZONE)
    hour, minute = ist_dt.hour, ist_dt.minute
    m_start, m_end = IST_MORNING_WINDOW
    if m_start <= hour < m_end or (hour == m_end and minute == 0):
        return True
    e_start, e_end = IST_EVENING_WINDOW
    if e_start <= hour < e_end or (hour == e_end and minute == 0):
        return True
    return False


def get_cooldown_remaining_seconds(
    brand_id: int | None = None,
    db_session: Session | None = None,
    *,
    now_utc: datetime | None = None,
    cooldown_minutes: int = MIN_PUBLISH_COOLDOWN_MINUTES,
) -> float:
    """Seconds remaining in the rolling cooldown after the latest published job/publication."""
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    try:
        latest_ts: datetime | None = None

        job_q = db_session.query(Job).filter(Job.status == JobStatus.PUBLISHED)
        if brand_id is not None:
            job_q = job_q.filter(Job.brand_id == brand_id)
        last_job = job_q.order_by(Job.updated_at.desc()).first()
        if last_job is not None and last_job.updated_at is not None:
            latest_ts = _as_utc(last_job.updated_at)

        pub_q = db_session.query(PostPublication).filter(
            PostPublication.status == "PUBLISHED",
            PostPublication.published_at.isnot(None),
        )
        if brand_id is not None:
            pub_q = pub_q.join(Post, Post.post_id == PostPublication.post_id).filter(
                Post.brand_id == brand_id
            )
        last_pub = pub_q.order_by(PostPublication.published_at.desc()).first()
        if last_pub is not None and last_pub.published_at is not None:
            pub_ts = _as_utc(last_pub.published_at)
            if latest_ts is None or pub_ts > latest_ts:
                latest_ts = pub_ts

        if latest_ts is None:
            return 0.0

        now = _as_utc(now_utc)
        elapsed = now - latest_ts
        min_gap = timedelta(minutes=cooldown_minutes)
        remaining = (min_gap - elapsed).total_seconds()
        return max(0.0, remaining)
    finally:
        if close_session:
            db_session.close()


def is_pacing_cooldown_clear(
    brand_id: int | None = None,
    db_session: Session | None = None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if at least MIN_PUBLISH_COOLDOWN_MINUTES elapsed since the last publish."""
    remaining = get_cooldown_remaining_seconds(
        brand_id=brand_id,
        db_session=db_session,
        now_utc=now_utc,
        cooldown_minutes=MIN_PUBLISH_COOLDOWN_MINUTES,
    )
    if remaining > 0.0:
        logger.info(
            "Rolling %dm queue cooldown active: %.1fm remaining.",
            MIN_PUBLISH_COOLDOWN_MINUTES,
            remaining / 60.0,
        )
        return False
    return True


def get_next_approved_job(
    db_session: Session | None = None,
    *,
    now_utc: datetime | None = None,
    only_due_scheduled: bool = False,
) -> Job | None:
    """Return oldest eligible APPROVED job (FIFO), honoring future `target_publish_time`."""
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    try:
        now = _as_utc(now_utc)
        jobs = (
            db_session.query(Job)
            .filter(Job.status == JobStatus.APPROVED)
            .order_by(Job.created_at.asc())
            .all()
        )
        for job in jobs:
            if not job.posts:
                continue
            target = job.posts[0].target_publish_time
            if target is not None:
                if now < _as_utc(target):
                    continue
                return job
            if not only_due_scheduled:
                return job
        return None
    finally:
        if close_session:
            db_session.close()


def _normalize_publishers(
    publisher: BasePublisher | Mapping[str, BasePublisher] | None,
    publishers: Mapping[str, BasePublisher] | None = None,
) -> dict[str, BasePublisher]:
    if publishers is not None:
        return {str(k).strip().lower(): v for k, v in publishers.items()}
    if isinstance(publisher, Mapping):
        return {str(k).strip().lower(): v for k, v in publisher.items()}
    if publisher is not None:
        return {"instagram": publisher}
    return {}


def _redact_publisher_secrets(message: str, pub_map: Mapping[str, BasePublisher]) -> str:
    out = redact_secrets(message)
    for pub in pub_map.values():
        for attr in ("access_token", "refresh_token", "client_secret", "_cached_access_token"):
            secret = getattr(pub, attr, None)
            if isinstance(secret, str) and secret:
                out = out.replace(secret, "<REDACTED>")
    return out


def _resolve_caption(post: Post) -> str:
    base = (post.cjp_caption or "").strip()
    tags = post.hashtags or []
    if not tags or "#" in base:
        return base
    tag_str = " ".join(t if str(t).startswith("#") else f"#{t}" for t in tags if str(t).strip())
    return f"{base}\n\n{tag_str}".strip() if base else tag_str


def _resolve_local_mp4_path(
    post: Post,
    latest_dub: DubRun | None,
    media_serve_dir: Path,
) -> str:
    candidates: list[Path] = []
    if latest_dub is not None and latest_dub.staged_media_filename:
        candidates.append(media_serve_dir / Path(latest_dub.staged_media_filename).name)
    if latest_dub is not None and latest_dub.output_mp4_path:
        candidates.append(Path(latest_dub.output_mp4_path))
    asset_paths = list(post.asset_paths or [])
    if asset_paths:
        raw_asset = Path(str(asset_paths[0]))
        candidates.append(raw_asset)
        if not raw_asset.is_absolute():
            candidates.append(FLOWRELAY_ROOT / raw_asset)
            candidates.append(REPO_ROOT / raw_asset)

    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return str(candidates[0]) if candidates else ""


def _resolve_target_platforms(
    job: Job,
    post: Post,
    pub_map: Mapping[str, BasePublisher],
) -> tuple[list[str], list[str]]:
    brand = job.brand or post.brand
    ordered_keys: list[str] = [k for k in ("instagram", "youtube") if k in pub_map]
    ordered_keys.extend(k for k in pub_map if k not in ordered_keys)

    ig_override = getattr(post, "publish_instagram_override", None)
    yt_override = getattr(post, "publish_youtube_override", None)
    ig_enabled = (
        bool(ig_override)
        if ig_override is not None
        else (True if brand is None else bool(brand.publish_instagram))
    )
    yt_enabled = (
        bool(yt_override)
        if yt_override is not None
        else (True if brand is None else bool(brand.publish_youtube))
    )

    targets: list[str] = []
    skipped: list[str] = []
    for platform in ordered_keys:
        if platform == "instagram" and not ig_enabled:
            skipped.append(platform)
            continue
        if platform == "youtube":
            if (not yt_enabled) or (post.media_type != MediaType.REEL):
                skipped.append(platform)
                continue
        targets.append(platform)
    return targets, skipped


def _get_or_create_publication(
    session: Session,
    post_id: int,
    platform: str,
    now: datetime,
) -> PostPublication:
    row = (
        session.query(PostPublication)
        .filter_by(post_id=post_id, platform=platform)
        .first()
    )
    if row is None:
        row = PostPublication(
            post_id=post_id,
            platform=platform,
            status="PENDING",
            retry_count=0,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
    return row


def _format_success_notice(job_id: int, published_rows: list[PostPublication]) -> str:
    if len(published_rows) == 1 and published_rows[0].platform == "instagram":
        row = published_rows[0]
        link_line = f"\n🔗 {row.external_permalink}" if row.external_permalink else ""
        return (
            f"🚀 Job #{job_id} published to Instagram Reels! "
            f"(id={row.external_post_id}){link_line}"
        )

    lines = [f"✅ Job #{job_id} published!"]
    for row in published_rows:
        display = row.external_permalink or f"id={row.external_post_id}"
        if row.platform == "instagram":
            lines.append(f"📸 Instagram: {display}")
        elif row.platform == "youtube":
            lines.append(f"▶️ YouTube Shorts: {display}")
        else:
            lines.append(f"🔗 {row.platform}: {display}")
    return "\n".join(lines)


async def _safe_notify(
    notify_cb: Callable[[str], Awaitable[None]] | None,
    message: str,
) -> None:
    if notify_cb is None:
        return
    try:
        await notify_cb(message)
    except Exception as exc:
        logger.warning("Publish notification callback failed: %s", exc)


async def _safe_emit_state(
    state_cb: Callable[[str, dict[str, object]], Awaitable[None]] | None,
    event_type: str,
    payload: dict[str, object],
) -> None:
    if state_cb is None:
        return
    try:
        await state_cb(event_type, payload)
    except Exception as exc:
        logger.warning("State-change callback failed (%s): %s", event_type, exc)


async def publish_job_now(
    session: Session,
    job_id: int,
    publisher: BasePublisher | Mapping[str, BasePublisher] | None = None,
    tunnel_url: str = "",
    *,
    publishers: Mapping[str, BasePublisher] | None = None,
    media_serve_dir: Path | None = None,
    expected_statuses: set[JobStatus] | None = None,
    now_utc: datetime | None = None,
    publish_lock: asyncio.Lock | None = None,
    on_publish_notify: Callable[[str], Awaitable[None]] | None = None,
    on_state_change: Callable[[str, dict[str, object]], Awaitable[None]] | None = None,
) -> PublishResult | None:
    """Publish a job safely across enabled platforms under `publish_lock` with zero double-posts."""
    pub_map = _normalize_publishers(publisher, publishers)
    serve_dir = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
    allowed_statuses = (
        expected_statuses
        if expected_statuses is not None
        else {JobStatus.APPROVED, JobStatus.PUBLISHING_NOW}
    )

    lock_ctx = publish_lock if publish_lock is not None else nullcontext()
    async with lock_ctx:
        now = _as_utc(now_utc)
        job = session.query(Job).filter(Job.job_id == job_id).first()
        if job is None:
            raise LookupError(f"Job id={job_id} not found.")
        session.refresh(job)
        if job.status not in allowed_statuses:
            logger.info(
                "Skipping publish for Job #%d; status is '%s' (expected %s).",
                job_id,
                job.status.value,
                sorted(s.value for s in allowed_statuses),
            )
            return None
        if not job.posts:
            raise ValueError(f"Job id={job_id} has no associated Post record.")
        if not pub_map:
            raise ValueError(f"Job id={job_id} has no configured publishers.")

        post = job.posts[0]
        latest_dub = (
            session.query(DubRun)
            .filter(DubRun.job_id == job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        caption = _resolve_caption(post)
        targets, skipped = _resolve_target_platforms(job, post, pub_map)
        if not targets:
            raise ValueError(f"Job id={job_id} has no enabled target publishers.")

        for skip_plat in skipped:
            row = _get_or_create_publication(session, post.post_id, skip_plat, now)
            if row.status != "PUBLISHED":
                row.status = "SKIPPED"
                row.updated_at = now
        session.commit()

        published_rows: list[PostPublication] = []
        platform_results: dict[str, PublishResult] = {}
        failures: list[tuple[str, Exception, str]] = []
        auth_alerts: list[str] = []

        asset_paths = list(post.asset_paths or [])
        cover_url = (
            build_public_media_url(Path(post.cover_image_path).name, tunnel_url)
            if post.cover_image_path
            else None
        )
        media_type = post.media_type

        for platform in targets:
            pub_driver = pub_map[platform]
            pub_row = _get_or_create_publication(session, post.post_id, platform, now)
            if pub_row.status == "PUBLISHED":
                logger.info(
                    "Skipping already-PUBLISHED platform '%s' for Job #%d (id=%s).",
                    platform,
                    job_id,
                    pub_row.external_post_id,
                )
                published_rows.append(pub_row)
                continue

            try:
                if platform == "youtube":
                    local_mp4 = _resolve_local_mp4_path(post, latest_dub, serve_dir)
                    if not local_mp4:
                        raise ValueError(
                            f"Job id={job_id} has no local MP4 path for YouTube Shorts."
                        )
                    result = await pub_driver.publish_reel(
                        video_url=local_mp4,
                        caption=post.cjp_caption or caption,
                        share_to_feed=True,
                        cover_url=None,
                        headline=post.headline,
                        hashtags=post.hashtags,
                    )
                elif media_type == MediaType.REEL:
                    filename = (
                        latest_dub.staged_media_filename
                        if latest_dub is not None and latest_dub.staged_media_filename
                        else (Path(asset_paths[0]).name if asset_paths else "")
                    )
                    if not filename:
                        raise ValueError(
                            f"Job id={job_id} has no staged reel filename or asset_paths."
                        )
                    video_url = build_public_media_url(filename, tunnel_url)
                    result = await pub_driver.publish_reel(
                        video_url=video_url,
                        caption=caption,
                        share_to_feed=True,
                        cover_url=cover_url,
                    )
                elif media_type == MediaType.CAROUSEL:
                    image_urls = [
                        build_public_media_url(Path(p).name, tunnel_url) for p in asset_paths
                    ]
                    result = await pub_driver.publish_carousel(
                        image_urls=image_urls, caption=caption
                    )
                else:
                    if not asset_paths:
                        raise ValueError(f"Job id={job_id} has no image asset_paths.")
                    image_url = build_public_media_url(Path(asset_paths[0]).name, tunnel_url)
                    result = await pub_driver.publish_single_image(
                        image_url=image_url, caption=caption
                    )
            except Exception as exc:
                safe_err = _redact_publisher_secrets(str(exc), pub_map)[:1000]
                pub_row.status = "FAILED"
                pub_row.retry_count = int(pub_row.retry_count or 0) + 1
                pub_row.error_log = safe_err
                pub_row.updated_at = now
                session.commit()
                failures.append((platform, exc, safe_err))
                if isinstance(exc, YouTubeAuthExpiredError):
                    auth_alerts.append(
                        f"🔐 YouTube auth expired for Job #{job_id}: {safe_err[:350]}"
                    )
                continue

            pub_row.status = "PUBLISHED"
            pub_row.external_post_id = result.external_post_id
            pub_row.external_permalink = result.permalink
            pub_row.error_log = None
            pub_row.published_at = now
            pub_row.updated_at = now
            if platform == "instagram":
                post.external_post_id = result.external_post_id
                post.external_permalink = result.permalink
            session.commit()
            logger.info(
                "Published Job #%d to %s -> external_post_id=%s",
                job_id,
                platform,
                result.external_post_id,
            )
            published_rows.append(pub_row)
            platform_results[platform] = result

        for alert in auth_alerts:
            await _safe_notify(on_publish_notify, alert)

        if failures:
            combined_err = "; ".join(f"{plat}: {err}" for plat, _, err in failures)[:1000]
            job.retry_count = int(job.retry_count or 0) + 1
            job.error_log = combined_err
            job.updated_at = now
            done_names = [r.platform for r in published_rows]
            done_note = (
                f" (already live on {', '.join(done_names)}; will not re-upload)"
                if done_names
                else ""
            )
            if job.retry_count >= MAX_JOB_RETRIES:
                job.status = JobStatus.FAILED_PUBLISH
                logger.error(
                    "Job #%d failed %d/%d times; moved to FAILED_PUBLISH%s: %s",
                    job_id,
                    job.retry_count,
                    MAX_JOB_RETRIES,
                    done_note,
                    combined_err,
                )
                session.commit()
                await _safe_notify(
                    on_publish_notify,
                    f"❌ Job #{job_id} failed publish {job.retry_count}/{MAX_JOB_RETRIES} "
                    f"(moved to FAILED_PUBLISH){done_note}: {combined_err[:300]}",
                )
                await _safe_emit_state(
                    on_state_change,
                    "job_updated",
                    {"job_id": job_id, "status": JobStatus.FAILED_PUBLISH.value},
                )
            else:
                job.status = JobStatus.APPROVED
                logger.warning(
                    "Job #%d publish failed (%d/%d); returning to APPROVED for retry%s: %s",
                    job_id,
                    job.retry_count,
                    MAX_JOB_RETRIES,
                    done_note,
                    combined_err,
                )
                session.commit()
                await _safe_notify(
                    on_publish_notify,
                    f"⚠️ Job #{job_id} publish failed ({job.retry_count}/{MAX_JOB_RETRIES}); "
                    f"will retry{done_note}: {combined_err[:300]}",
                )
                await _safe_emit_state(
                    on_state_change,
                    "job_updated",
                    {"job_id": job_id, "status": JobStatus.APPROVED.value},
                )
            raise failures[0][1]

        job.status = JobStatus.PUBLISHED
        job.updated_at = now
        job.error_log = None
        post.review_status = ReviewStatus.APPROVED
        if post.approved_at is None:
            post.approved_at = now
        session.commit()

        primary_result = platform_results.get("instagram") or next(
            iter(platform_results.values()),
            PublishResult(
                external_post_id=published_rows[0].external_post_id or "",
                permalink=published_rows[0].external_permalink,
            ),
        )
        notice_text = _format_success_notice(job_id, published_rows)
        permalinks = {r.platform: r.external_permalink for r in published_rows}

    await _safe_notify(on_publish_notify, notice_text)
    await _safe_emit_state(
        on_state_change,
        "publish_completed",
        {"job_id": job_id, "status": JobStatus.PUBLISHED.value, "permalinks": permalinks},
    )
    return primary_result


async def run_scheduler_tick(
    session: Session,
    publisher: BasePublisher | Mapping[str, BasePublisher] | None = None,
    tunnel_url: str = "",
    now_ist: datetime | None = None,
    *,
    publishers: Mapping[str, BasePublisher] | None = None,
    media_serve_dir: Path | None = None,
    publish_lock: asyncio.Lock | None = None,
    on_publish_notify: Callable[[str], Awaitable[None]] | None = None,
    on_state_change: Callable[[str, dict[str, object]], Awaitable[None]] | None = None,
) -> Job | None:
    """Execute one 24/7 tick: Priority 1 PUBLISHING_NOW, Priority 2 queued APPROVED (2h gap)."""
    ref_utc = _as_utc(now_ist) if now_ist is not None else datetime.now(timezone.utc)

    # Priority 1: instant override bypasses IST window and pacing cooldown
    urgent = (
        session.query(Job)
        .filter(Job.status == JobStatus.PUBLISHING_NOW)
        .order_by(Job.updated_at.asc())
        .first()
    )
    if urgent is not None:
        res = await publish_job_now(
            session,
            urgent.job_id,
            publisher,
            tunnel_url,
            publishers=publishers,
            media_serve_dir=media_serve_dir,
            expected_statuses={JobStatus.PUBLISHING_NOW},
            now_utc=ref_utc,
            publish_lock=publish_lock,
            on_publish_notify=on_publish_notify,
            on_state_change=on_state_change,
        )
        return urgent if res is not None else None

    # Priority 2: 24/7 FIFO APPROVED queue gated only by rolling 2h cooldown
    if not is_pacing_cooldown_clear(db_session=session, now_utc=ref_utc):
        logger.info("Rolling 2h queue cooldown active; holding queue.")
        return None

    candidate = get_next_approved_job(
        db_session=session,
        now_utc=ref_utc,
        only_due_scheduled=False,
    )
    if candidate is None:
        logger.info("No eligible APPROVED jobs in queue.")
        return None

    res = await publish_job_now(
        session,
        candidate.job_id,
        publisher,
        tunnel_url,
        publishers=publishers,
        media_serve_dir=media_serve_dir,
        expected_statuses={JobStatus.APPROVED},
        now_utc=ref_utc,
        publish_lock=publish_lock,
        on_publish_notify=on_publish_notify,
        on_state_change=on_state_change,
    )
    return candidate if res is not None else None


async def process_scheduled_queue(
    publisher: BasePublisher | Mapping[str, BasePublisher] | None = None,
    tunnel_url: str | None = None,
    override_now: datetime | None = None,
    *,
    publishers: Mapping[str, BasePublisher] | None = None,
    media_serve_dir: Path | None = None,
    publish_lock: asyncio.Lock | None = None,
    on_publish_notify: Callable[[str], Awaitable[None]] | None = None,
    on_state_change: Callable[[str, dict[str, object]], Awaitable[None]] | None = None,
) -> Job | None:
    """Convenience entry point for APScheduler ticks using global settings and SessionLocal."""
    from flowrelay.publishers.instagram import InstagramPublisher

    pub_map = _normalize_publishers(publisher, publishers)
    if not pub_map:
        pub_map = {"instagram": InstagramPublisher()}
    active_tunnel = tunnel_url if tunnel_url is not None else settings.CLOUDFLARE_TUNNEL_URL
    with SessionLocal() as db:
        return await run_scheduler_tick(
            db,
            None,
            active_tunnel,
            now_ist=override_now,
            publishers=pub_map,
            media_serve_dir=media_serve_dir,
            publish_lock=publish_lock,
            on_publish_notify=on_publish_notify,
            on_state_change=on_state_change,
        )
