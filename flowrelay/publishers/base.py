"""Abstract async base interface and result dataclass for FlowRelay publishers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PublishResult:
    """Normalized result returned by platform publisher drivers."""

    external_post_id: str
    permalink: str | None = None
    raw_response: dict[str, Any] = field(default_factory=dict)


class BasePublisher(ABC):
    """Abstract async base class for platform publishing drivers (Instagram, Meta, etc.)."""

    @abstractmethod
    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        """Publish a single image post from a public HTTPS URL."""

    @abstractmethod
    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        """Publish a multi-image carousel post (2-10 slides)."""

    @abstractmethod
    async def publish_reel(
        self,
        video_url: str,
        caption: str,
        share_to_feed: bool = True,
        cover_url: str | None = None,
    ) -> PublishResult:
        """Publish a vertical video Reel from a public HTTPS MP4 URL."""

    @abstractmethod
    async def fetch_analytics(self, external_post_id: str) -> dict[str, Any]:
        """Fetch normalized post insights/metrics matching the analytics table columns."""
