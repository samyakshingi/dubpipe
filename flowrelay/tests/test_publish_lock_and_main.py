"""Offline tests for double-publish race locking, safe workspace GC, and main.py invariants."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import DubRun, Job, JobStatus, MediaType, Post
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.scheduler.cron_engine import publish_job_now, run_scheduler_tick
from flowrelay.scheduler.watchdog import run_garbage_collector


class _SlowPublisher(BasePublisher):
    def __init__(self) -> None:
        self.call_count = 0

    async def publish_reel(self, video_url: str, caption: str, **_kw) -> PublishResult:
        del video_url, caption
        self.call_count += 1
        await asyncio.sleep(0.1)
        return PublishResult(
            external_post_id="ext_once",
            permalink="https://instagram.com/reel/ext_once",
        )

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        return await self.publish_reel(image_url, caption)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        return await self.publish_reel(image_urls[0], caption)

    async def fetch_analytics(self, external_post_id: str) -> dict:
        del external_post_id
        return {}


@pytest.mark.asyncio
async def test_publish_lock_prevents_double_publish_race(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "race.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    with sf() as db:
        job = Job(source_platform="telegram_channel", status=JobStatus.PUBLISHING_NOW)
        db.add(job)
        db.flush()
        db.add(
            Post(
                job_id=job.job_id,
                media_type=MediaType.REEL,
                asset_paths=["downloads/r1.mp4"],
                cjp_caption="One time only!",
            )
        )
        db.commit()
        jid = int(job.job_id)

    lock = asyncio.Lock()
    pub = _SlowPublisher()
    notices: list[str] = []

    async def _notify(msg: str) -> None:
        notices.append(msg)

    async def _t1() -> None:
        with sf() as s1:
            await publish_job_now(
                s1,
                jid,
                pub,
                "https://demo.trycloudflare.com",
                publish_lock=lock,
                on_publish_notify=_notify,
            )

    async def _t2() -> None:
        with sf() as s2:
            await run_scheduler_tick(
                s2,
                pub,
                "https://demo.trycloudflare.com",
                publish_lock=lock,
                on_publish_notify=_notify,
            )

    await asyncio.gather(_t1(), _t2())
    assert pub.call_count == 1
    assert len(notices) == 1
    assert "https://instagram.com/reel/ext_once" in notices[0]
    engine.dispose()


def test_safe_workspace_gc_only_deletes_terminal_fr_workspaces(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    dl_dir = tmp_path / "downloads"
    serve_dir = tmp_path / "media_out"
    previews_dir = serve_dir / "previews"
    for d in (ws_root, dl_dir, serve_dir, previews_dir):
        d.mkdir(parents=True)

    fr_done = ws_root / "fr_42_hi"
    fr_paused = ws_root / "fr_43_hi"
    manual_ws = ws_root / "mvp_test_hi"
    for d in (fr_done, fr_paused, manual_ws):
        d.mkdir()
        (d / "manifest.json").write_text("{}", encoding="utf-8")

    prev_done = previews_dir / "prev_42.mp4"
    prev_done.write_bytes(b"proxy")

    engine = create_sqlite_engine(tmp_path / "gc_ws.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    old_ts = datetime.now(timezone.utc) - timedelta(hours=30)

    with sf() as db:
        j_done = Job(
            job_id=42,
            source_platform="telegram_channel",
            status=JobStatus.PUBLISHED,
            created_at=old_ts,
            updated_at=old_ts,
        )
        j_paused = Job(
            job_id=43,
            source_platform="telegram_channel",
            status=JobStatus.DUB_PAUSED_NO_KEYS,
            created_at=old_ts,
            updated_at=old_ts,
        )
        db.add_all([j_done, j_paused])
        db.flush()
        db.add(
            DubRun(
                job_id=42,
                dubpipe_job_id="fr_42_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
            )
        )
        db.add(
            DubRun(
                job_id=43,
                dubpipe_job_id="fr_43_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
            )
        )
        db.commit()

        run_garbage_collector(
            db,
            downloads_dir=dl_dir,
            media_serve_dir=serve_dir,
            workspaces_dir=ws_root,
            clean_dubpipe_workspaces=True,
        )

    assert not fr_done.exists()
    assert not prev_done.exists()
    assert fr_paused.is_dir()
    assert manual_ws.is_dir()
    engine.dispose()


def test_main_uses_async_polling_not_run_polling_or_selector_loop() -> None:
    src = Path("flowrelay/main.py").read_text(encoding="utf-8")
    assert ".run_polling(" not in src
    assert "set_event_loop_policy" not in src
    assert "start_polling(" in src
