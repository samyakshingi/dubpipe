"""Offline tests for multi-platform fan-out, zero double-posting, auth alerts & analytics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from flowrelay.bot.studio_bot import StudioBot
from flowrelay.config.settings import IST_TIMEZONE, load_settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import (
    Analytics,
    Brand,
    DubRun,
    Job,
    JobStatus,
    MediaType,
    Post,
    PostPublication,
)
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.main import _build_publishers
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.publishers.youtube import YouTubeAuthExpiredError
from flowrelay.scheduler.analytics_scraper import run_analytics_scraper_async
from flowrelay.scheduler.cron_engine import publish_job_now, run_scheduler_tick
from flowrelay.tests.test_studio_bot import _FakeBot, _FakeClient, _FakeQueue


class _CountingPublisher(BasePublisher):
    def __init__(
        self,
        platform: str,
        *,
        fail_with: list[Exception] | None = None,
        delay: float = 0.0,
        metrics: dict | None = None,
    ) -> None:
        self.platform = platform
        self.fail_with = list(fail_with or [])
        self.delay = delay
        self.metrics = metrics or {}
        self.calls: list[dict] = []
        self.access_token = f"{platform.upper()}_ACC_SECRET"
        self.refresh_token = f"{platform.upper()}_REF_SECRET"

    async def publish_reel(
        self,
        video_url: str,
        caption: str,
        share_to_feed: bool = True,
        cover_url: str | None = None,
        **kwargs,
    ) -> PublishResult:
        del share_to_feed, cover_url
        self.calls.append({"video_url": video_url, "caption": caption, **kwargs})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_with:
            raise self.fail_with.pop(0)
        idx = len(self.calls)
        if self.platform == "youtube":
            return PublishResult(
                external_post_id=f"yt_{idx}",
                permalink=f"https://youtube.com/shorts/yt_{idx}",
            )
        return PublishResult(
            external_post_id=f"ig_{idx}",
            permalink=f"https://instagram.com/reel/ig_{idx}",
        )

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        return await self.publish_reel(image_url, caption)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        return await self.publish_reel(image_urls[0], caption)

    async def fetch_analytics(self, external_post_id: str) -> dict:
        del external_post_id
        return dict(self.metrics)


@pytest.mark.asyncio
async def test_partial_failure_never_double_posts_instagram_and_uses_local_mp4_for_yt(
    tmp_path: Path,
) -> None:
    engine = create_sqlite_engine(tmp_path / "multi.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    serve_dir = tmp_path / "media_out"
    serve_dir.mkdir()
    staged_mp4 = serve_dir / "job1_fr_1_hi.mp4"
    staged_mp4.write_bytes(b"LOSSLESS_MP4")

    with sf() as db:
        job = Job(source_platform="telegram_channel", status=JobStatus.PUBLISHING_NOW)
        db.add(job)
        db.flush()
        post = Post(
            job_id=job.job_id,
            media_type=MediaType.REEL,
            headline="Ghost Train",
            cjp_caption="Full Hinglish hook",
            hashtags=["#Hindi", "#Horror"],
            asset_paths=[str(staged_mp4)],
        )
        db.add(post)
        db.add(
            DubRun(
                job_id=job.job_id,
                dubpipe_job_id="fr_1_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                staged_media_filename=staged_mp4.name,
                qc_passed=True,
            )
        )
        db.commit()
        jid = int(job.job_id)
        pid = int(post.post_id)

    ig = _CountingPublisher("instagram")
    yt = _CountingPublisher(
        "youtube",
        fail_with=[YouTubeAuthExpiredError("YouTube OAuth refresh token expired YOUTUBE_REF_SECRET")],
    )
    notices: list[str] = []

    async def _notify(msg: str) -> None:
        notices.append(msg)

    # Attempt 1: IG succeeds, YT fails with auth expiry -> alert DM sent, job returns to APPROVED
    with sf() as db:
        with pytest.raises(YouTubeAuthExpiredError):
            await publish_job_now(
                db,
                jid,
                publishers={"instagram": ig, "youtube": yt},
                tunnel_url="https://demo.trycloudflare.com",
                media_serve_dir=serve_dir,
                on_publish_notify=_notify,
            )

    assert len(ig.calls) == 1
    assert len(yt.calls) == 1
    assert ig.calls[0]["video_url"] == "https://demo.trycloudflare.com/media/job1_fr_1_hi.mp4"
    assert Path(yt.calls[0]["video_url"]) == staged_mp4.resolve()
    assert any("YouTube auth expired" in n for n in notices)
    assert all("YOUTUBE_REF_SECRET" not in n for n in notices)

    with sf() as db:
        j = db.query(Job).filter_by(job_id=jid).one()
        p = db.query(Post).filter_by(post_id=pid).one()
        ig_row = db.query(PostPublication).filter_by(post_id=pid, platform="instagram").one()
        yt_row = db.query(PostPublication).filter_by(post_id=pid, platform="youtube").one()
        assert j.status == JobStatus.APPROVED
        assert j.retry_count == 1
        assert p.external_post_id == "ig_1"
        assert p.external_permalink == "https://instagram.com/reel/ig_1"
        assert ig_row.status == "PUBLISHED"
        assert yt_row.status == "FAILED"
        assert yt_row.retry_count == 1
        assert "YOUTUBE_REF_SECRET" not in (yt_row.error_log or "")

    # Attempt 2: IG MUST NOT be called again (total == 1); YT retries and succeeds (total == 2)
    notices.clear()
    with sf() as db:
        await publish_job_now(
            db,
            jid,
            publishers={"instagram": ig, "youtube": yt},
            tunnel_url="https://demo.trycloudflare.com",
            media_serve_dir=serve_dir,
            on_publish_notify=_notify,
        )

    assert len(ig.calls) == 1
    assert len(yt.calls) == 2
    assert len(notices) == 1
    assert "https://instagram.com/reel/ig_1" in notices[0]
    assert "https://youtube.com/shorts/yt_2" in notices[0]

    with sf() as db:
        assert db.query(Job).filter_by(job_id=jid).one().status == JobStatus.PUBLISHED
        assert (
            db.query(PostPublication).filter_by(post_id=pid, platform="youtube").one().status
            == "PUBLISHED"
        )
    engine.dispose()


@pytest.mark.asyncio
async def test_waiting_scheduler_tick_does_not_immediately_burn_retry_after_postnow_failure(
    tmp_path: Path,
) -> None:
    engine = create_sqlite_engine(tmp_path / "retry_race.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    with sf() as db:
        job = Job(source_platform="telegram_channel", status=JobStatus.PUBLISHING_NOW)
        db.add(job)
        db.flush()
        db.add(Post(job_id=job.job_id, media_type=MediaType.REEL, asset_paths=["downloads/r.mp4"]))
        db.commit()
        jid = int(job.job_id)

    lock = asyncio.Lock()
    ig = _CountingPublisher("instagram", fail_with=[RuntimeError("boom")], delay=0.05)

    async def _postnow() -> None:
        with sf() as s1:
            with pytest.raises(RuntimeError):
                await publish_job_now(
                    s1,
                    jid,
                    publishers={"instagram": ig},
                    tunnel_url="https://demo.trycloudflare.com",
                    expected_statuses={JobStatus.PUBLISHING_NOW},
                    publish_lock=lock,
                )

    async def _tick() -> None:
        with sf() as s2:
            await run_scheduler_tick(
                s2,
                publishers={"instagram": ig},
                tunnel_url="https://demo.trycloudflare.com",
                publish_lock=lock,
            )

    await asyncio.gather(_postnow(), _tick())
    assert len(ig.calls) == 1
    with sf() as db:
        j = db.query(Job).filter_by(job_id=jid).one()
        assert j.status == JobStatus.APPROVED
        assert j.retry_count == 1
    engine.dispose()


@pytest.mark.asyncio
async def test_brand_flags_youtube_disabled_approval_header_and_multiplatform_analytics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. YOUTUBE_ENABLED=false keeps Instagram-only behavior cleanly
    monkeypatch.delenv("YOUTUBE_ENABLED", raising=False)
    monkeypatch.delenv("YOUTUBE_CLIENT_ID", raising=False)
    monkeypatch.delenv("YOUTUBE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("YOUTUBE_REFRESH_TOKEN", raising=False)
    fake_env = tmp_path / "root.env"
    fake_env.write_text("YOUTUBE_ENABLED=false\n", encoding="utf-8")
    cfg = load_settings(env_file=fake_env, reset_warnings=True)
    with patch("flowrelay.main.settings", cfg):
        built = _build_publishers()
    assert list(built.keys()) == ["instagram"]

    # 2. Brand flag publish_youtube=False skips YT cleanly
    engine = create_sqlite_engine(tmp_path / "brand_analytics.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    serve_dir = tmp_path / "media_out"
    serve_dir.mkdir()
    mp4 = serve_dir / "job1.mp4"
    mp4.write_bytes(b"MP4")

    with sf() as db:
        ig_only_brand = Brand(
            brand_name="ig_only",
            publish_instagram=True,
            publish_youtube=False,
        )
        db.add(ig_only_brand)
        db.flush()
        j_ig = Job(
            brand_id=ig_only_brand.brand_id,
            source_platform="telegram",
            status=JobStatus.APPROVED,
        )
        db.add(j_ig)
        db.flush()
        p_ig = Post(
            job_id=j_ig.job_id,
            brand_id=ig_only_brand.brand_id,
            media_type=MediaType.REEL,
            headline="IG Only",
            cjp_caption="Caption",
            asset_paths=[str(mp4)],
        )
        db.add(p_ig)

        # Legacy pre-PRD-12 Instagram post (no PostPublication row)
        j_legacy = Job(source_platform="telegram", status=JobStatus.PUBLISHED)
        db.add(j_legacy)
        db.flush()
        p_legacy = Post(
            job_id=j_legacy.job_id,
            media_type=MediaType.REEL,
            asset_paths=[str(mp4)],
            external_post_id="ig_legacy",
        )
        db.add(p_legacy)

        # Dual-published job for analytics check
        j_dual = Job(source_platform="telegram", status=JobStatus.IN_REVIEW)
        db.add(j_dual)
        db.flush()
        p_dual = Post(
            job_id=j_dual.job_id,
            media_type=MediaType.REEL,
            headline="Dual Reel",
            cjp_caption="Both platforms!",
            asset_paths=[str(mp4)],
        )
        db.add(p_dual)
        db.flush()
        db.add_all(
            [
                PostPublication(
                    post_id=p_dual.post_id,
                    platform="instagram",
                    status="PUBLISHED",
                    external_post_id="ig_dual",
                ),
                PostPublication(
                    post_id=p_dual.post_id,
                    platform="youtube",
                    status="PUBLISHED",
                    external_post_id="yt_dual",
                ),
            ]
        )
        db.commit()
        j_ig_id = int(j_ig.job_id)
        j_dual_id = int(j_dual.job_id)
        p_ig_id = int(p_ig.post_id)
        p_dual_id = int(p_dual.post_id)
        p_legacy_id = int(p_legacy.post_id)

    ig_pub = _CountingPublisher(
        "instagram",
        metrics={"impressions": 1000, "reach": 800, "likes": 50, "comments": 5, "video_views": 1000},
    )
    yt_pub = _CountingPublisher(
        "youtube",
        metrics={"impressions": 5000, "reach": 5000, "likes": 400, "comments": 20, "video_views": 5000},
    )

    with sf() as db:
        await publish_job_now(
            db,
            j_ig_id,
            publishers={"instagram": ig_pub, "youtube": yt_pub},
            tunnel_url="https://demo.trycloudflare.com",
            media_serve_dir=serve_dir,
        )
        assert len(ig_pub.calls) == 1
        assert len(yt_pub.calls) == 0
        assert (
            db.query(PostPublication).filter_by(post_id=p_ig_id, platform="youtube").one().status
            == "SKIPPED"
        )

    # 3. StudioBot Approval Card header shows both target platforms
    bot = _FakeBot()
    studio = StudioBot(
        session_factory=sf,
        queue=_FakeQueue(),
        client=_FakeClient(),
        publishers={"instagram": ig_pub, "youtube": yt_pub},
        admin_chat_id="123456",
        media_serve_dir=serve_dir,
        bot=bot,
    )
    await studio.send_approval_card(j_dual_id)
    assert "🎯 Targets: IG Reels + YT Shorts" in bot.videos[0]["caption"]

    # 4. Analytics scraper collects IG + YT PostPublication rows + legacy IG post
    with sf() as db:
        updated = await run_analytics_scraper_async(
            db, publishers={"instagram": ig_pub, "youtube": yt_pub}
        )
        assert updated == 4
        yt_metric = db.query(Analytics).filter_by(post_id=p_dual_id, platform="YOUTUBE").one()
        ig_metric = db.query(Analytics).filter_by(post_id=p_dual_id, platform="INSTAGRAM").one()
        leg_metric = db.query(Analytics).filter_by(post_id=p_legacy_id, platform="INSTAGRAM").one()
        assert yt_metric.likes == 400 and yt_metric.impressions == 5000
        assert ig_metric.likes == 50 and leg_metric.reach == 800

    # Keep IST_TIMEZONE reference valid in case future test assertions need it
    assert IST_TIMEZONE is not None
    engine.dispose()
