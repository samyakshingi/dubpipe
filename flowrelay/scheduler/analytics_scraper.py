"""Daily multi-platform analytics scraper for Instagram Reels and YouTube Shorts."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from flowrelay.database.models import Analytics, Post, PostPublication
from flowrelay.database.session import SessionLocal
from flowrelay.publishers.base import BasePublisher
from flowrelay.publishers.instagram import InstagramPublisher
from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("AnalyticsScraper")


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
    return {"instagram": InstagramPublisher()}


def _upsert_analytics(
    db_session: Session,
    *,
    post_id: int,
    platform_upper: str,
    external_post_id: str,
    metrics: dict[str, object],
) -> None:
    rec = (
        db_session.query(Analytics)
        .filter_by(post_id=post_id, platform=platform_upper)
        .first()
    )
    if rec is None:
        rec = Analytics(
            post_id=post_id,
            platform=platform_upper,
            external_post_id=external_post_id,
        )
        db_session.add(rec)

    rec.external_post_id = external_post_id
    rec.impressions = int(metrics.get("impressions", rec.impressions or 0))
    rec.reach = int(metrics.get("reach", rec.reach or 0))
    rec.likes = int(metrics.get("likes", rec.likes or 0))
    rec.comments = int(metrics.get("comments", rec.comments or 0))
    rec.shares = int(metrics.get("shares", rec.shares or 0))
    rec.saves = int(metrics.get("saved", rec.saves or 0))
    rec.watch_time_seconds = float(
        metrics.get("video_views", metrics.get("views", rec.watch_time_seconds or 0.0))
    )
    rec.fetched_at = datetime.now(timezone.utc)


async def run_analytics_scraper_async(
    db_session: Session | None = None,
    publisher: BasePublisher | Mapping[str, BasePublisher] | None = None,
    *,
    publishers: Mapping[str, BasePublisher] | None = None,
) -> int:
    """Scrape metrics from PostPublication rows plus legacy Post.external_post_id IG records."""
    close_session = False
    if db_session is None:
        db_session = SessionLocal()
        close_session = True
    pub_map = _normalize_publishers(publisher, publishers)

    try:
        scraped_count = 0
        seen_ig_post_ids: set[int] = set()

        pub_rows = (
            db_session.query(PostPublication)
            .filter(
                PostPublication.status == "PUBLISHED",
                PostPublication.external_post_id.isnot(None),
            )
            .all()
        )
        for row in pub_rows:
            platform = (row.platform or "").strip().lower()
            if platform == "instagram":
                seen_ig_post_ids.add(int(row.post_id))
            driver = pub_map.get(platform)
            if driver is None or not row.external_post_id:
                continue
            try:
                metrics = await driver.fetch_analytics(row.external_post_id)
            except Exception as exc:
                logger.warning(
                    "Analytics fetch failed for post=%s platform=%s id=%s: %s",
                    row.post_id,
                    platform,
                    row.external_post_id,
                    exc,
                )
                continue
            if not metrics:
                continue
            _upsert_analytics(
                db_session,
                post_id=int(row.post_id),
                platform_upper=platform.upper(),
                external_post_id=row.external_post_id,
                metrics=metrics,
            )
            scraped_count += 1

        # Backward compatibility: scrape pre-PRD-12 Instagram posts lacking PostPublication rows
        ig_driver = pub_map.get("instagram")
        if ig_driver is not None:
            legacy_posts = (
                db_session.query(Post).filter(Post.external_post_id.isnot(None)).all()
            )
            for post in legacy_posts:
                if int(post.post_id) in seen_ig_post_ids or not post.external_post_id:
                    continue
                try:
                    metrics = await ig_driver.fetch_analytics(post.external_post_id)
                except Exception as exc:
                    logger.warning(
                        "Legacy IG analytics fetch failed for post=%s id=%s: %s",
                        post.post_id,
                        post.external_post_id,
                        exc,
                    )
                    continue
                if not metrics:
                    continue
                _upsert_analytics(
                    db_session,
                    post_id=int(post.post_id),
                    platform_upper="INSTAGRAM",
                    external_post_id=post.external_post_id,
                    metrics=metrics,
                )
                scraped_count += 1

        if scraped_count > 0:
            db_session.commit()
            logger.info("Analytics Scraper: updated metrics for %d publication(s).", scraped_count)
        return scraped_count
    finally:
        if close_session:
            db_session.close()


def run_analytics_scraper(
    db_session: Session | None = None,
    publisher: BasePublisher | Mapping[str, BasePublisher] | None = None,
    *,
    publishers: Mapping[str, BasePublisher] | None = None,
) -> int | None:
    """Synchronous wrapper for running the analytics scraper outside an event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run_analytics_scraper_async(db_session, publisher, publishers=publishers))
    loop.create_task(run_analytics_scraper_async(db_session, publisher, publishers=publishers))
    return None
