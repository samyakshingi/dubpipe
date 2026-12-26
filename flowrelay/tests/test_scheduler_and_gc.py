"""Offline tests for IST cron publishing, instant override, DLQ retries, and safe GC."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from flowrelay.config.settings import IST_TIMEZONE
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import DubRun, Job, JobStatus, MediaType, Post, PostPublication
from flowrelay.database.session import create_sqlite_engine
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.scheduler.cron_engine import build_async_scheduler, run_scheduler_tick
from flowrelay.scheduler.watchdog import run_auto_expirer, run_garbage_collector


class _FakePublisher(BasePublisher):
    def __init__(self, *, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls: list[tuple[str, str]] = []
        self.access_token = "SECRET_TOKEN_DO_NOT_LOG"

    async def publish_reel(
        self,
        video_url: str,
        caption: str,
        share_to_feed: bool = True,
        cover_url: str | None = None,
    ) -> PublishResult:
        del share_to_feed, cover_url
        self.calls.append((video_url, caption))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError(f"Meta outage with token={self.access_token}")
        return PublishResult(
            external_post_id=f"ext_{len(self.calls)}",
            permalink=f"https://instagram.com/reel/ext_{len(self.calls)}",
        )

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        return await self.publish_reel(image_url, caption)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        return await self.publish_reel(image_urls[0], caption)

    async def fetch_analytics(self, external_post_id: str) -> dict[str, int]:
        del external_post_id
        return {}


@pytest.mark.asyncio
async def test_scheduler_ist_windows_cooldown_override_and_dlq(tmp_path: Path) -> None:
    sched = build_async_scheduler()
    assert str(sched.timezone) == str(IST_TIMEZONE)

    engine = create_sqlite_engine(tmp_path / "sched.db")
    ensure_schema(engine)
    tunnel = "https://demo.trycloudflare.com"
    pub = _FakePublisher()

    with Session(engine) as session:
        j1 = Job(source_platform="telegram", status=JobStatus.APPROVED)
        session.add(j1)
        session.flush()
        session.add(
            Post(
                job_id=j1.job_id,
                media_type=MediaType.REEL,
                asset_paths=["downloads/r1.mp4"],
                cjp_caption="Reel one",
            )
        )
        session.commit()

        # 14:00 IST (no IST window restriction!) -> publishes immediately when 2h clear
        t_start = datetime(2026, 12, 23, 14, 0, tzinfo=IST_TIMEZONE)
        res_job = await run_scheduler_tick(session, pub, tunnel, now_ist=t_start)
        assert res_job is not None and res_job.job_id == j1.job_id
        assert len(pub.calls) == 1
        session.refresh(j1)
        assert j1.status == JobStatus.PUBLISHED
        assert j1.posts[0].external_permalink == "https://instagram.com/reel/ext_1"

        # Add a second APPROVED job -> blocked at +119m by rolling 2h cooldown
        j2 = Job(source_platform="telegram", status=JobStatus.APPROVED)
        session.add(j2)
        session.flush()
        session.add(
            Post(
                job_id=j2.job_id,
                media_type=MediaType.REEL,
                asset_paths=["downloads/r2.mp4"],
                cjp_caption="Reel two",
            )
        )
        session.commit()
        assert (
            await run_scheduler_tick(session, pub, tunnel, now_ist=t_start + timedelta(minutes=119))
            is None
        )
        assert len(pub.calls) == 1

        # PUBLISHING_NOW bypasses the 2h cooldown immediately!
        j_now = Job(source_platform="telegram", status=JobStatus.PUBLISHING_NOW)
        session.add(j_now)
        session.flush()
        session.add(
            Post(
                job_id=j_now.job_id,
                media_type=MediaType.REEL,
                asset_paths=["downloads/now.mp4"],
                cjp_caption="Urgent reel",
            )
        )
        session.commit()
        urgent_res = await run_scheduler_tick(
            session, pub, tunnel, now_ist=t_start + timedelta(minutes=30)
        )
        assert urgent_res is not None and urgent_res.job_id == j_now.job_id
        assert len(pub.calls) == 2

        # Once 2h passes after the latest publish (t_start + 30m + 121m = +151m), j2 auto-publishes!
        res_j2 = await run_scheduler_tick(
            session, pub, tunnel, now_ist=t_start + timedelta(minutes=151)
        )
        assert res_j2 is not None and res_j2.job_id == j2.job_id
        assert len(pub.calls) == 3

        # Partial publication (e.g. YT PUBLISHED 10m ago while Job isn't PUBLISHED) also holds 2h!
        j_partial = Job(source_platform="telegram", status=JobStatus.APPROVED)
        j_waiting = Job(source_platform="telegram", status=JobStatus.APPROVED)
        session.add_all([j_partial, j_waiting])
        session.flush()
        p_partial = Post(
            job_id=j_partial.job_id,
            media_type=MediaType.REEL,
            asset_paths=["downloads/part.mp4"],
            cjp_caption="Partial",
        )
        session.add_all(
            [
                p_partial,
                Post(
                    job_id=j_waiting.job_id,
                    media_type=MediaType.REEL,
                    asset_paths=["downloads/wait.mp4"],
                    cjp_caption="Waiting",
                ),
            ]
        )
        session.flush()
        t_after = t_start + timedelta(minutes=400)
        session.add(
            PostPublication(
                post_id=p_partial.post_id,
                platform="youtube",
                status="PUBLISHED",
                external_post_id="yt_partial",
                published_at=t_after - timedelta(minutes=10),
            )
        )
        session.commit()
        assert await run_scheduler_tick(session, pub, tunnel, now_ist=t_after) is None
        assert len(pub.calls) == 3

        # 3 consecutive failures -> FAILED_PUBLISH DLQ + secret redacted
        t_off = t_after
        fail_pub = _FakePublisher(fail_times=3)
        j_fail = Job(source_platform="telegram", status=JobStatus.PUBLISHING_NOW)
        session.add(j_fail)
        session.flush()
        session.add(
            Post(
                job_id=j_fail.job_id,
                media_type=MediaType.REEL,
                asset_paths=["downloads/fail.mp4"],
                cjp_caption="Fail reel",
            )
        )
        session.commit()
        for _ in range(3):
            j_fail.status = JobStatus.PUBLISHING_NOW
            session.commit()
            with pytest.raises(RuntimeError):
                await run_scheduler_tick(session, fail_pub, tunnel, now_ist=t_off)
        session.refresh(j_fail)
        assert j_fail.status == JobStatus.FAILED_PUBLISH
        assert j_fail.retry_count == 3
        assert fail_pub.access_token not in (j_fail.error_log or "")
        assert "<REDACTED>" in (j_fail.error_log or "")

    engine.dispose()


def test_watchdog_protects_dubbing_paused_and_publishing_now(tmp_path: Path) -> None:
    dl_dir = tmp_path / "downloads"
    serve_dir = tmp_path / "media_out"
    dl_dir.mkdir()
    serve_dir.mkdir()

    engine = create_sqlite_engine(tmp_path / "gc.db")
    ensure_schema(engine)
    old_ts = datetime.now(timezone.utc) - timedelta(hours=48)

    protected_files: list[Path] = []
    with Session(engine) as session:
        for st in (
            JobStatus.DUBBING,
            JobStatus.DUB_PAUSED_NO_KEYS,
            JobStatus.PUBLISHING_NOW,
            JobStatus.APPROVED,
        ):
            f = dl_dir / f"{st.value}.mp4"
            sf = serve_dir / f"{st.value}_staged.mp4"
            f.write_bytes(b"keep")
            sf.write_bytes(b"keep")
            protected_files.extend([f, sf])
            j = Job(
                source_platform="telegram",
                status=st,
                created_at=old_ts,
                updated_at=old_ts,
            )
            session.add(j)
            session.flush()
            session.add(Post(job_id=j.job_id, media_type=MediaType.REEL, asset_paths=[str(f)]))
            session.add(
                DubRun(
                    job_id=j.job_id,
                    dubpipe_job_id=f"dp_{st.value}",
                    dub_config="configs/expressive_gemini.yaml",
                    target_lang="hi",
                    staged_media_filename=sf.name,
                )
            )

        # IN_REVIEW old job should expire; PUBLISHED old job should be GC'd
        rev_file = dl_dir / "review_old.mp4"
        pub_file = dl_dir / "pub_old.mp4"
        pub_staged = serve_dir / "pub_old_staged.mp4"
        rev_file.write_bytes(b"expire")
        pub_file.write_bytes(b"gc")
        pub_staged.write_bytes(b"gc")

        j_rev = Job(
            source_platform="telegram",
            status=JobStatus.IN_REVIEW,
            created_at=old_ts,
            updated_at=old_ts,
        )
        j_pub = Job(
            source_platform="telegram",
            status=JobStatus.PUBLISHED,
            created_at=old_ts,
            updated_at=old_ts,
        )
        session.add_all([j_rev, j_pub])
        session.flush()
        session.add(Post(job_id=j_rev.job_id, media_type=MediaType.REEL, asset_paths=[str(rev_file)]))
        session.add(Post(job_id=j_pub.job_id, media_type=MediaType.REEL, asset_paths=[str(pub_file)]))
        session.add(
            DubRun(
                job_id=j_pub.job_id,
                dubpipe_job_id="dp_pub",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                staged_media_filename=pub_staged.name,
            )
        )
        session.commit()

        assert (
            run_auto_expirer(session, downloads_dir=dl_dir, media_serve_dir=serve_dir) == 1
        )
        assert not rev_file.exists()

        purged = run_garbage_collector(session, downloads_dir=dl_dir, media_serve_dir=serve_dir)
        assert purged == 2
        assert not pub_file.exists()
        assert not pub_staged.exists()

        for p in protected_files:
            assert p.exists(), f"Protected file was wrongly deleted: {p}"

    engine.dispose()
