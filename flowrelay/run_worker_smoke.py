"""Standalone PRD-10 smoke runner: Telethon drop channel -> DubPipe queue -> plain DM pings."""

from __future__ import annotations

import asyncio
import sys

import httpx

from flowrelay.config.settings import settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import DubRun, Job, Post
from flowrelay.database.session import SessionLocal, engine
from flowrelay.ingestion.channel_listener import build_channel_listener_client
from flowrelay.scheduler.cron_engine import build_async_scheduler
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue

logger = setup_logger("WorkerSmoke")


def _assert_proactor_loop_on_windows() -> None:
    if sys.platform == "win32":
        selector_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if selector_cls is not None and isinstance(asyncio.get_event_loop_policy(), selector_cls):
            raise RuntimeError(
                "WindowsSelectorEventLoopPolicy is active; FlowRelay requires default "
                "ProactorEventLoop for asyncio.create_subprocess_exec."
            )


async def _send_admin_dm(text: str) -> None:
    """Send a concise plain-text ping to TG_ADMIN_CHAT_ID (never logs bot token)."""
    if not settings.TG_BOT_TOKEN or not settings.TG_ADMIN_CHAT_ID:
        logger.info("[DM skipped — bot token/admin chat unset] %s", text)
        return
    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                json={
                    "chat_id": settings.TG_ADMIN_CHAT_ID,
                    "text": text,
                },
            )
            if resp.status_code != 200:
                logger.warning("Admin DM ping failed (HTTP %d).", resp.status_code)
    except httpx.HTTPError as exc:
        logger.warning("Admin DM ping error: %s", exc.__class__.__name__)


async def _on_review_ready(job_id: int) -> None:
    with SessionLocal() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        post = db.query(Post).filter_by(job_id=job_id).first()
        dub_run = (
            db.query(DubRun)
            .filter_by(job_id=job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        headline = (post.headline or post.cjp_caption or "")[:120] if post else ""
        staged = dub_run.staged_media_filename if dub_run else ""
        voice = dub_run.voice_used if dub_run else ""
        qc = dub_run.qc_passed if dub_run else None
        status = job.status.value if job else "UNKNOWN"
    msg = (
        f"✅ Job #{job_id} ready ({status})\n"
        f"Voice: {voice or 'n/a'} | QC pass: {qc}\n"
        f"Staged: {staged}\n"
        f"Headline: {headline}"
    )
    logger.info(msg)
    await _send_admin_dm(msg)


async def run_smoke() -> None:
    _assert_proactor_loop_on_windows()
    ensure_schema(engine)

    client = DubPipeClient()
    queue = DubPipeWorkerQueue(
        session_factory=SessionLocal,
        client=client,
        on_review_ready=_on_review_ready,
        on_status_notify=_send_admin_dm,
    )
    queue.start()

    recovered = await queue.recover_pending_jobs()
    logger.info("Startup recovery enqueued %d pending/paused job(s).", recovered)

    scheduler = build_async_scheduler()
    scheduler.add_job(
        queue.poll_paused_dub_jobs,
        "interval",
        seconds=settings.DUB_POLL_INTERVAL_SECONDS,
        id="paused_dub_poller",
    )
    scheduler.start()

    tg_client, target_chat = build_channel_listener_client(
        queue, SessionLocal, notify_cb=_send_admin_dm
    )
    await tg_client.start()
    logger.info(
        "FlowRelay PRD-10 smoke runner active! Watching drop channel '%s' "
        "(event_loop=%s, max_concurrent=%d).",
        target_chat,
        asyncio.get_running_loop().__class__.__name__,
        settings.DUBPIPE_MAX_CONCURRENT_JOBS,
    )
    await _send_admin_dm(
        f"🟢 FlowRelay PRD-10 worker smoke runner started (watching {target_chat})."
    )
    try:
        await tg_client.run_until_disconnected()
    finally:
        scheduler.shutdown(wait=False)
        await queue.stop()


def main() -> None:
    try:
        asyncio.run(run_smoke())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Worker smoke runner stopped cleanly.")


if __name__ == "__main__":
    main()
