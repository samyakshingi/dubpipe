"""Shared runtime dependency container mounted into FastAPI app.state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session, sessionmaker

from flowrelay.api.auth import AuthManager
from flowrelay.api.events import EventBus
from flowrelay.config.settings import REPO_ROOT, Settings, settings as default_settings
from flowrelay.publishers.base import BasePublisher
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue


@dataclass
class AppContext:
    """In-process dependencies shared cleanly across FastAPI routes, StudioBot, and queue."""

    session_factory: sessionmaker[Session]
    queue: DubPipeWorkerQueue
    client: DubPipeClient
    publishers: Mapping[str, BasePublisher] = field(default_factory=dict)
    publish_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    event_bus: EventBus = field(default_factory=EventBus)
    config: Settings = field(default_factory=lambda: default_settings)
    notify_cb: Callable[[str], Awaitable[None]] | None = None
    tunnel_url: str | None = None
    downloads_dir: Path | None = None
    media_serve_dir: Path | None = None
    workspaces_dir: Path | None = None
    rotator_db_path: Path | None = None
    voice_catalog_path: Path | None = None
    dist_dir: Path | None = None
    max_upload_mb: int | None = None
    auth_manager: AuthManager | None = None
    bg_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    last_analytics_refresh_monotonic: float = 0.0

    def __post_init__(self) -> None:
        if self.tunnel_url is None:
            self.tunnel_url = self.config.CLOUDFLARE_TUNNEL_URL
        if self.downloads_dir is None:
            self.downloads_dir = self.config.DOWNLOADS_DIR
        if self.media_serve_dir is None:
            self.media_serve_dir = self.config.MEDIA_SERVE_DIR
        if self.workspaces_dir is None:
            self.workspaces_dir = (REPO_ROOT / "workspaces").resolve()
        if self.rotator_db_path is None:
            self.rotator_db_path = self.config.DUBPIPE_ROTATOR_DB_PATH
        if self.voice_catalog_path is None:
            self.voice_catalog_path = self.config.DUBPIPE_VOICE_CATALOG_PATH
        if self.dist_dir is None:
            self.dist_dir = self.config.STUDIO_UI_DIST_DIR
        if self.max_upload_mb is None:
            self.max_upload_mb = self.config.STUDIO_UI_MAX_UPLOAD_MB
        if self.auth_manager is None:
            self.auth_manager = AuthManager.from_settings(self.config)

    def spawn_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)
        return task

    async def notify(self, text: str) -> None:
        if self.notify_cb is None:
            return
        try:
            await self.notify_cb(text)
        except Exception:
            pass

    async def emit(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        await self.event_bus.publish(event_type, payload)


def get_ctx(request: Request) -> AppContext:
    """FastAPI dependency returning the bound AppContext."""
    return request.app.state.ctx
