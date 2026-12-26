"""Unified FlowRelay v2.1 + DubPipe production entrypoint (Windows ProactorEventLoop)."""

from __future__ import annotations

import asyncio
import signal
import sys

import uvicorn

from flowrelay.api.app import create_app
from flowrelay.api.deps import AppContext
from flowrelay.api.events import EventBus
from flowrelay.bot.studio_bot import StudioBot
from flowrelay.config.settings import settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.session import SessionLocal, engine
from flowrelay.ingestion.channel_listener import build_channel_listener_client
from flowrelay.publishers.base import BasePublisher
from flowrelay.publishers.cloudflare_bridge import start_media_server, stop_media_server
from flowrelay.publishers.instagram import InstagramPublisher
from flowrelay.publishers.youtube import YouTubePublisher
from flowrelay.scheduler.analytics_scraper import run_analytics_scraper_async
from flowrelay.scheduler.cron_engine import build_async_scheduler, process_scheduled_queue
from flowrelay.scheduler.watchdog import run_auto_expirer, run_garbage_collector
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue

logger = setup_logger("FlowRelayMain")


def _assert_proactor_loop_on_windows() -> None:
    if sys.platform == "win32":
        selector_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if selector_cls is not None and isinstance(asyncio.get_event_loop_policy(), selector_cls):
            raise RuntimeError(
                "WindowsSelectorEventLoopPolicy is active; FlowRelay requires default "
                "ProactorEventLoop for asyncio.create_subprocess_exec."
            )


def validate_runtime_env() -> None:
    """Fail fast on missing required env var names (never prints any values)."""
    missing: list[str] = []
    if not settings.TG_BOT_TOKEN:
        missing.append("TG_BOT_TOKEN")
    if not settings.TG_API_ID:
        missing.append("TG_API_ID")
    if not settings.TG_API_HASH:
        missing.append("TG_API_HASH")
    if not settings.TG_ADMIN_CHAT_ID:
        missing.append("TG_ADMIN_CHAT_ID")
    if not settings.FLOWRELAY_INGESTION_CHAT_ID:
        missing.append("FLOWRELAY_INGESTION_CHAT_ID")
    if missing:
        raise ValueError(
            "Missing required environment variable(s) in root .env: " + ", ".join(missing)
        )

    if not settings.CLOUDFLARE_TUNNEL_URL:
        logger.warning(
            "CLOUDFLARE_TUNNEL_URL is not set — dubbing & Telegram review work, "
            "but Instagram publishing requires a public HTTPS tunnel URL."
        )
    if not settings.META_ACCESS_TOKEN or not settings.INSTAGRAM_ACCOUNT_ID:
        logger.warning(
            "META_ACCESS_TOKEN or INSTAGRAM_ACCOUNT_ID is not set — dubbing & Telegram review "
            "work, but Instagram publishing is disabled until configured."
        )
    if settings.YOUTUBE_ENABLED:
        missing_yt = [
            name
            for name, val in (
                ("YOUTUBE_CLIENT_ID", settings.YOUTUBE_CLIENT_ID),
                ("YOUTUBE_CLIENT_SECRET", settings.YOUTUBE_CLIENT_SECRET),
                ("YOUTUBE_REFRESH_TOKEN", settings.YOUTUBE_REFRESH_TOKEN),
            )
            if not val
        ]
        if missing_yt:
            logger.warning(
                "YOUTUBE_ENABLED=true but missing %s — continuing with Instagram only.",
                ", ".join(missing_yt),
            )


def _build_publishers() -> dict[str, BasePublisher]:
    """Assemble active publisher drivers (fail-soft when YouTube is disabled/unconfigured)."""
    publishers: dict[str, BasePublisher] = {"instagram": InstagramPublisher()}
    if settings.YOUTUBE_ENABLED and (
        settings.YOUTUBE_CLIENT_ID
        and settings.YOUTUBE_CLIENT_SECRET
        and settings.YOUTUBE_REFRESH_TOKEN
    ):
        publishers["youtube"] = YouTubePublisher()
        logger.info("YouTube Shorts publisher enabled alongside Instagram Reels.")
    elif settings.YOUTUBE_ENABLED:
        logger.warning(
            "YouTube Shorts credentials incomplete; continuing with Instagram Reels only."
        )
    else:
        logger.info("YouTube Shorts publisher disabled (YOUTUBE_ENABLED=false).")
    return publishers


async def run_flowrelay() -> None:
    """Start all 5 FlowRelay services concurrently on one event loop with graceful shutdown."""
    _assert_proactor_loop_on_windows()
    validate_runtime_env()
    ensure_schema(engine)

    # 1. Local HTTP 206 media server (daemon thread on 127.0.0.1)
    start_media_server(port=settings.PORT_LOCAL_SERVER)

    # 2. Shared publish lock, event bus, multi-platform publishers, DubPipe client, queue & StudioBot
    publish_lock = asyncio.Lock()
    event_bus = EventBus()
    publishers = _build_publishers()
    dubpipe_client = DubPipeClient()
    queue = DubPipeWorkerQueue(
        session_factory=SessionLocal,
        client=dubpipe_client,
        on_state_change=event_bus.publish,
    )
    studio_bot = StudioBot(
        session_factory=SessionLocal,
        queue=queue,
        client=dubpipe_client,
        publisher=publishers.get("instagram"),
        publishers=publishers,
        publish_lock=publish_lock,
    )
    queue.on_review_ready = studio_bot.send_approval_card
    queue.on_status_notify = studio_bot.send_admin_notice

    # 3. python-telegram-bot v22 async lifecycle (NEVER call run_polling!)
    ptb_app = studio_bot.build_application(settings.TG_BOT_TOKEN)
    await ptb_app.initialize()
    await ptb_app.start()
    await studio_bot.register_command_menu()
    if ptb_app.updater is not None:
        await ptb_app.updater.start_polling(drop_pending_updates=False)

    # 4. Worker queue + startup crash recovery
    queue.start()
    recovered = await queue.recover_pending_jobs()
    logger.info("Startup recovery enqueued %d pending/paused job(s).", recovered)

    # 5. APScheduler locked to IST (Asia/Kolkata)
    scheduler = build_async_scheduler()
    scheduler.add_job(
        queue.poll_paused_dub_jobs,
        "interval",
        seconds=settings.DUB_POLL_INTERVAL_SECONDS,
        id="paused_dub_poller",
    )
    scheduler.add_job(
        process_scheduled_queue,
        "interval",
        seconds=60,
        kwargs={
            "publishers": publishers,
            "tunnel_url": settings.CLOUDFLARE_TUNNEL_URL,
            "publish_lock": publish_lock,
            "on_publish_notify": studio_bot.send_admin_notice,
            "on_state_change": event_bus.publish,
        },
        id="ist_publish_tick",
    )
    scheduler.add_job(run_auto_expirer, "interval", hours=1, id="auto_expirer")
    scheduler.add_job(run_garbage_collector, "cron", hour=2, minute=0, id="garbage_collector")
    scheduler.add_job(
        run_analytics_scraper_async,
        "cron",
        hour=3,
        minute=0,
        kwargs={"publishers": publishers},
        id="analytics_scraper",
    )
    scheduler.start()

    # 6. Telethon single-channel listener
    tg_client, drop_chat = build_channel_listener_client(
        queue, SessionLocal, notify_cb=studio_bot.send_admin_notice
    )
    await tg_client.start()

    # 7. FastAPI Web Studio backend (in-process on existing ProactorEventLoop)
    api_server: uvicorn.Server | None = None
    api_task: asyncio.Task[None] | None = None
    if settings.STUDIO_UI_ENABLED:
        ctx = AppContext(
            session_factory=SessionLocal,
            queue=queue,
            client=dubpipe_client,
            publishers=publishers,
            publish_lock=publish_lock,
            event_bus=event_bus,
            config=settings,
            notify_cb=studio_bot.send_admin_notice,
        )
        fastapi_app = create_app(ctx)
        uv_cfg = uvicorn.Config(
            fastapi_app,
            host=settings.STUDIO_UI_HOST,
            port=settings.STUDIO_UI_PORT,
            loop="none",
            log_level="warning",
        )
        api_server = uvicorn.Server(uv_cfg)
        api_task = asyncio.create_task(api_server.serve(), name="studio-fastapi")
        logger.info(
            "Web Studio API listening on http://%s:%d",
            settings.STUDIO_UI_HOST,
            settings.STUDIO_UI_PORT,
        )
    else:
        logger.info("Web Studio API disabled (STUDIO_UI_ENABLED=false).")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    logger.info(
        "FlowRelay + DubPipe online (event_loop=%s, drop_channel=%s, db=%s).",
        loop.__class__.__name__,
        drop_chat,
        settings.DATABASE_PATH,
    )
    await studio_bot.send_admin_notice(
        "🟢 FlowRelay + DubPipe online (IST). Watching drop channel."
    )

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Shutting down FlowRelay cleanly...")
        if api_server is not None and api_task is not None:
            api_server.should_exit = True
            try:
                await asyncio.wait_for(api_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError, Exception):
                api_task.cancel()
        try:
            await tg_client.disconnect()
        except Exception:
            pass
        try:
            if ptb_app.updater is not None and ptb_app.updater.running:
                await ptb_app.updater.stop()
            await ptb_app.stop()
            await ptb_app.shutdown()
        except Exception:
            pass
        try:
            if scheduler.running:
                scheduler.shutdown(wait=False)
        except Exception:
            pass
        await queue.stop()
        stop_media_server()
        logger.info("FlowRelay shutdown complete.")


def main() -> None:
    try:
        asyncio.run(run_flowrelay())
    except (KeyboardInterrupt, SystemExit):
        logger.info("FlowRelay exited.")


if __name__ == "__main__":
    main()
