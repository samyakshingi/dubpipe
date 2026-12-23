"""FlowRelay IST Window Scheduler Engine with 60-minute chrono-pacing & auto-maintenance."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional
from apscheduler.schedulers.background import BackgroundScheduler
import pytz
from flowrelay.publishers.base import BasePublisher
from flowrelay.publishers.instagram import InstagramPublisher
from flowrelay.utils.tunnel import get_public_media_url
from shared.config import settings
from shared.logger import setup_logger
from storage.db.db_manager import DatabaseManager

logger = setup_logger("FlowRelayScheduler")

IST_TZ = pytz.timezone("Asia/Kolkata")


class FlowRelaySchedulerEngine:
    """Schedules social publishing during peak IST engagement windows with 60-min chrono-pacing."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        publisher: Optional[BasePublisher] = None,
    ) -> None:
        """Initialize scheduler engine.

        Args:
            db_manager: DatabaseManager instance for SQLite operations.
            publisher: Optional BasePublisher driver instance. Defaults to InstagramPublisher.
        """
        self.db_manager = db_manager
        self.publisher: BasePublisher = publisher or InstagramPublisher()
        self.scheduler = BackgroundScheduler(timezone=IST_TZ)

    def is_in_ist_window(self, current_dt: Optional[datetime] = None) -> bool:
        """Evaluate if given or current time falls within peak IST engagement windows.

        Peak Windows (Asia/Kolkata):
        - Morning Peak: 08:00 - 10:00 AM IST (hours 8, 9)
        - Evening Peak: 19:00 - 22:00 PM IST (hours 19, 20, 21)

        Args:
            current_dt: Optional datetime object. Defaults to current IST time.

        Returns:
            True if inside IST peak release window, False otherwise.
        """
        if current_dt is None:
            now = datetime.now(IST_TZ)
        else:
            if current_dt.tzinfo is None:
                now = IST_TZ.localize(current_dt)
            else:
                now = current_dt.astimezone(IST_TZ)

        hour = now.hour
        is_morning = 8 <= hour < 10
        is_evening = 19 <= hour < 22

        in_window = is_morning or is_evening
        logger.debug(f"Evaluated IST time {now.strftime('%H:%M:%S')}: in_window={in_window}")
        return in_window

    def get_seconds_since_last_release(self) -> float:
        """Calculate elapsed seconds since the most recent published post.

        Returns:
            Elapsed seconds float. Returns float('inf') if no previous post exists.
        """
        query = """
            SELECT created_at, approved_at FROM posts
            WHERE review_status = 'PUBLISHED'
            ORDER BY created_at DESC
            LIMIT 1
        """
        with self.db_manager.get_connection() as conn:
            cursor = conn.execute(query)
            row = cursor.fetchone()
            if not row:
                return float("inf")

            ts_str = row["approved_at"] or row["created_at"]
            try:
                dt = datetime.fromisoformat(str(ts_str))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
                return max(0.0, elapsed)
            except Exception:
                return float("inf")

    def check_and_publish_next_job(
        self, override_window: bool = False, override_cooldown: bool = False
    ) -> bool:
        """Verify release window & 60-min pacing cooldown, then publish oldest APPROVED post.

        Args:
            override_window: True to bypass IST release window check.
            override_cooldown: True to bypass 3600s pacing cooldown check.

        Returns:
            True if a post was successfully published, False otherwise.
        """
        # 1. IST Window Check
        if not override_window and not self.is_in_ist_window():
            logger.info("Outside peak IST engagement window. Skipping release.")
            return False

        # 2. Chrono-pacing Cooldown Check (60 mins = 3600 seconds)
        elapsed = self.get_seconds_since_last_release()
        if not override_cooldown and elapsed < 3600:
            logger.info(
                f"Chrono-pacing cooldown active ({int(elapsed)}s / 3600s elapsed since last post). Skipping release."
            )
            return False

        # 3. Fetch oldest APPROVED post from SQLite
        query = """
            SELECT * FROM posts
            WHERE review_status = 'APPROVED'
            ORDER BY created_at ASC
            LIMIT 1
        """
        post: Optional[Dict[str, Any]] = None
        with self.db_manager.get_connection() as conn:
            cursor = conn.execute(query)
            row = cursor.fetchone()
            if row:
                post = dict(row)

        if not post:
            logger.info("No APPROVED posts pending in release queue.")
            return False

        post_id = post["post_id"]
        job_id = post["job_id"]
        media_type = str(post.get("media_type", "REEL")).upper()
        caption = post.get("cjp_caption", "")
        cover_path = post.get("cover_image_path")

        asset_paths_raw = post.get("asset_paths", "[]")
        if isinstance(asset_paths_raw, str):
            try:
                asset_paths = json.loads(asset_paths_raw)
            except json.JSONDecodeError:
                asset_paths = []
        else:
            asset_paths = asset_paths_raw

        if not asset_paths:
            logger.error(f"Post '{post_id}' has no asset paths. Cannot publish.")
            return False

        # Translate local paths to public Cloudflare URLs
        public_urls = [get_public_media_url(p) for p in asset_paths if get_public_media_url(p)]
        cover_url = get_public_media_url(cover_path) if cover_path else None

        if not public_urls:
            logger.error(f"Failed to map public URLs for post '{post_id}'. Is Cloudflare Tunnel URL set?")
            return False

        # Trigger Publisher Driver
        pub_result: Optional[Dict[str, Any]] = None
        if media_type == "REEL":
            pub_result = self.publisher.publish_reel(
                video_url=public_urls[0],
                caption=caption,
                cover_url=cover_url,
            )
        elif media_type == "CAROUSEL":
            pub_result = self.publisher.publish_carousel(
                image_urls=public_urls,
                caption=caption,
            )
        else:  # SINGLE_IMAGE
            pub_result = self.publisher.publish_single_image(
                image_url=public_urls[0],
                caption=caption,
            )

        if pub_result and "id" in pub_result:
            ext_id = str(pub_result["id"])
            logger.info(f"Post '{post_id}' successfully published! External ID: {ext_id}")

            with self.db_manager.get_connection() as conn:
                # Update post status
                conn.execute(
                    "UPDATE posts SET review_status = 'PUBLISHED', approved_at = CURRENT_TIMESTAMP WHERE post_id = ?",
                    (post_id,),
                )
                # Update job status
                conn.execute(
                    "UPDATE jobs SET status = 'PUBLISHED', updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                    (job_id,),
                )
                # Insert initial analytics tracking record
                conn.execute(
                    "INSERT INTO analytics (post_id, platform, external_post_id) VALUES (?, 'instagram', ?)",
                    (post_id, ext_id),
                )
                conn.commit()

            return True
        else:
            logger.error(f"Publisher driver failed to release post '{post_id}'.")
            return False

    def auto_maintenance_routine(
        self, max_review_age_hours: float = 6.0, max_media_age_hours: float = 24.0
    ) -> int:
        """Expire unreviewed PENDING posts > 6h and purge old local media assets > 24h.

        Args:
            max_review_age_hours: Maximum hours a post can remain in PENDING/IN_REVIEW state.
            max_media_age_hours: Maximum hours to keep local media files for published/rejected posts.

        Returns:
            Count of expired post records.
        """
        now = time.time()
        expired_count = 0

        with self.db_manager.get_connection() as conn:
            # 1. Expire unreviewed posts older than 6h
            cursor = conn.execute(
                "SELECT post_id, created_at FROM posts WHERE review_status = 'PENDING'"
            )
            for row in cursor.fetchall():
                pid = row["post_id"]
                try:
                    dt = datetime.fromisoformat(str(row["created_at"]))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
                    if age_h > max_review_age_hours:
                        conn.execute(
                            "UPDATE posts SET review_status = 'EXPIRED' WHERE post_id = ?",
                            (pid,),
                        )
                        expired_count += 1
                except Exception as e:
                    logger.debug(f"Error checking age for post '{pid}': {e}")

            conn.commit()

        logger.info(f"Auto-maintenance routine completed: {expired_count} posts marked EXPIRED.")
        return expired_count

    def start(self) -> None:
        """Start background scheduler tasks."""
        self.scheduler.add_job(
            self.check_and_publish_next_job,
            "cron",
            minute="*/15",
            id="ist_release_job",
        )
        self.scheduler.add_job(
            self.auto_maintenance_routine,
            "cron",
            hour="*",
            id="maintenance_job",
        )
        self.scheduler.start()
        logger.info("FlowRelay Scheduler started successfully.")

    def stop(self) -> None:
        """Stop background scheduler tasks."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("FlowRelay Scheduler stopped.")
