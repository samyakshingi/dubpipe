"""Lightweight in-memory asyncio pub/sub EventBus for Server-Sent Events (/api/events)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any


def format_sse(event_type: str, data: dict[str, Any]) -> str:
    """Serialize one SSE frame with JSON data payload."""
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event_type}\ndata: {payload}\n\n"


class EventBus:
    """Fan-out event bus keeping PC, phone, and Telegram changes synchronized."""

    def __init__(self, max_queue_size: int = 100) -> None:
        self._max_queue_size = max(10, int(max_queue_size))
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    async def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        envelope = {
            "ts": datetime.now(timezone.utc).isoformat(),
            **(payload or {}),
        }
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((event_type, envelope))
            except asyncio.QueueFull:
                continue
