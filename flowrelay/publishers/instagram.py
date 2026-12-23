"""Async Meta Graph API (v26.0+) Instagram Publisher with zero third-party upload fallback."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from flowrelay.config.settings import settings
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.utils.tunnel import validate_public_https_url

logger = setup_logger("InstagramPublisher")


class InstagramPublisher(BasePublisher):
    """Instagram Graph API driver implementing Reels, Single Image, Carousel, and Analytics."""

    def __init__(
        self,
        instagram_account_id: str | None = None,
        access_token: str | None = None,
        auth_flow: str | None = None,
        *,
        api_version: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        poll_interval_sec: float = 5.0,
        max_wait_sec: float = 300.0,
    ) -> None:
        self.instagram_account_id = (
            instagram_account_id
            if instagram_account_id is not None
            else settings.INSTAGRAM_ACCOUNT_ID
        )
        self.access_token = access_token if access_token is not None else settings.META_ACCESS_TOKEN
        self.auth_flow = auth_flow
        self.api_version = (api_version or settings.META_GRAPH_API_VERSION or "v26.0").strip()
        self._http_client = http_client
        self.poll_interval_sec = max(0.0, float(poll_interval_sec))
        self.max_wait_sec = max(1.0, float(max_wait_sec))

    @property
    def api_base(self) -> str:
        """Route `IGA*` tokens to graph.instagram.com and other tokens to graph.facebook.com."""
        if self.auth_flow == "INSTAGRAM_LOGIN" or (
            self.access_token and self.access_token.startswith("IGA")
        ):
            return f"https://graph.instagram.com/{self.api_version}"
        return f"https://graph.facebook.com/{self.api_version}"

    def _redact(self, text: str) -> str:
        return text.replace(self.access_token, "<REDACTED>") if self.access_token else text

    def _require_credentials(self) -> None:
        if not self.instagram_account_id or not self.access_token:
            raise ValueError("Missing META_ACCESS_TOKEN or INSTAGRAM_ACCOUNT_ID.")

    def _validate_media_url(self, media_url: str) -> str:
        if not media_url or not media_url.strip():
            raise ValueError(
                "CLOUDFLARE_TUNNEL_URL must be a public HTTPS URL; refusing to upload "
                "unpublished media to third-party hosts."
            )
        return validate_public_https_url(media_url)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.request(
                method, url, params=params, data=data, timeout=timeout
            )
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(method, url, params=params, data=data)

    async def poll_container_status(self, container_id: str) -> dict[str, Any]:
        """Poll Meta container status until FINISHED; raise RuntimeError on ERROR/EXPIRED/timeout."""
        deadline = time.monotonic() + self.max_wait_sec
        url = f"{self.api_base}/{container_id}"
        params = {
            "fields": "status_code,status",
            "access_token": self.access_token,
        }
        while True:
            res = await self._request("GET", url, params=params, timeout=20.0)
            payload: dict[str, Any] = res.json() if res.content else {}
            if res.status_code != 200:
                raise RuntimeError(
                    f"Meta status poll failed (HTTP {res.status_code}): "
                    f"{self._redact(res.text[:400])}"
                )
            status_code = str(payload.get("status_code") or "").upper()
            logger.info("Container '%s' status: %s", container_id, status_code)
            if status_code in {"FINISHED", "PUBLISHED"}:
                return payload
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(
                    f"Meta container '{container_id}' failed with status '{status_code}': "
                    f"{self._redact(str(payload))}"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Meta container '{container_id}' polling timed out after {self.max_wait_sec}s"
                )
            if self.poll_interval_sec > 0:
                await asyncio.sleep(self.poll_interval_sec)

    async def _fetch_permalink(self, media_id: str) -> str | None:
        url = f"{self.api_base}/{media_id}"
        try:
            res = await self._request(
                "GET",
                url,
                params={"fields": "permalink", "access_token": self.access_token},
                timeout=15.0,
            )
            if res.status_code == 200 and res.content:
                link = res.json().get("permalink")
                return str(link) if link else None
        except Exception as exc:
            logger.warning("Best-effort permalink lookup failed for '%s': %s", media_id, exc)
        return None

    async def _publish_container(self, container_id: str) -> PublishResult:
        url = f"{self.api_base}/{self.instagram_account_id}/media_publish"
        res = await self._request(
            "POST",
            url,
            data={"creation_id": container_id, "access_token": self.access_token},
            timeout=30.0,
        )
        data: dict[str, Any] = res.json() if res.content else {}
        if res.status_code != 200 or "id" not in data:
            raise RuntimeError(
                f"Meta media_publish failed (HTTP {res.status_code}): "
                f"{self._redact(res.text[:400])}"
            )
        media_id = str(data["id"])
        permalink = await self._fetch_permalink(media_id)
        logger.info("Published Instagram media id=%s permalink=%s", media_id, permalink)
        return PublishResult(external_post_id=media_id, permalink=permalink, raw_response=data)

    async def publish_reel(
        self,
        video_url: str,
        caption: str,
        share_to_feed: bool = True,
        cover_url: str | None = None,
    ) -> PublishResult:
        """Execute full 3-step Instagram Reels publish flow (container -> poll -> publish)."""
        self._require_credentials()
        valid_video_url = self._validate_media_url(video_url)
        valid_cover_url = self._validate_media_url(cover_url) if cover_url else None

        url = f"{self.api_base}/{self.instagram_account_id}/media"
        payload: dict[str, Any] = {
            "media_type": "REELS",
            "video_url": valid_video_url,
            "caption": caption,
            "share_to_feed": "true" if share_to_feed else "false",
            "access_token": self.access_token,
        }
        if valid_cover_url:
            payload["cover_url"] = valid_cover_url

        res = await self._request("POST", url, data=payload, timeout=30.0)
        data: dict[str, Any] = res.json() if res.content else {}
        if res.status_code != 200 or "id" not in data:
            raise RuntimeError(
                f"Reel container creation failed (HTTP {res.status_code}): "
                f"{self._redact(res.text[:400])}"
            )
        container_id = str(data["id"])
        await self.poll_container_status(container_id)
        return await self._publish_container(container_id)

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        """Publish a single image post from a validated public HTTPS URL."""
        self._require_credentials()
        valid_image_url = self._validate_media_url(image_url)
        url = f"{self.api_base}/{self.instagram_account_id}/media"
        res = await self._request(
            "POST",
            url,
            data={
                "image_url": valid_image_url,
                "caption": caption,
                "access_token": self.access_token,
            },
            timeout=30.0,
        )
        data: dict[str, Any] = res.json() if res.content else {}
        if res.status_code != 200 or "id" not in data:
            raise RuntimeError(
                f"Single image container creation failed (HTTP {res.status_code}): "
                f"{self._redact(res.text[:400])}"
            )
        container_id = str(data["id"])
        await self.poll_container_status(container_id)
        return await self._publish_container(container_id)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        """Publish a multi-image carousel post (2-10 validated public HTTPS URLs)."""
        self._require_credentials()
        if not (2 <= len(image_urls) <= 10):
            raise ValueError(f"Carousel requires 2-10 image URLs; got {len(image_urls)}.")
        valid_urls = [self._validate_media_url(u) for u in image_urls]

        item_ids: list[str] = []
        media_url = f"{self.api_base}/{self.instagram_account_id}/media"
        for img_url in valid_urls:
            res = await self._request(
                "POST",
                media_url,
                data={
                    "image_url": img_url,
                    "is_carousel_item": "true",
                    "access_token": self.access_token,
                },
                timeout=30.0,
            )
            data: dict[str, Any] = res.json() if res.content else {}
            if res.status_code != 200 or "id" not in data:
                raise RuntimeError(
                    f"Carousel item creation failed (HTTP {res.status_code}): "
                    f"{self._redact(res.text[:400])}"
                )
            item_ids.append(str(data["id"]))

        parent_res = await self._request(
            "POST",
            media_url,
            data={
                "media_type": "CAROUSEL",
                "children": ",".join(item_ids),
                "caption": caption,
                "access_token": self.access_token,
            },
            timeout=30.0,
        )
        parent_data: dict[str, Any] = parent_res.json() if parent_res.content else {}
        if parent_res.status_code != 200 or "id" not in parent_data:
            raise RuntimeError(
                f"Carousel parent creation failed (HTTP {parent_res.status_code}): "
                f"{self._redact(parent_res.text[:400])}"
            )
        parent_id = str(parent_data["id"])
        await self.poll_container_status(parent_id)
        return await self._publish_container(parent_id)

    async def fetch_analytics(self, external_post_id: str) -> dict[str, Any]:
        """Fetch normalized Instagram post counts and Insights metrics gracefully."""
        self._require_credentials()
        normalized: dict[str, Any] = {
            "impressions": 0,
            "reach": 0,
            "likes": 0,
            "comments": 0,
            "shares": 0,
            "saved": 0,
            "video_views": 0,
            "media_product_type": None,
        }

        meta_res = await self._request(
            "GET",
            f"{self.api_base}/{external_post_id}",
            params={
                "fields": "like_count,comments_count,media_product_type",
                "access_token": self.access_token,
            },
            timeout=20.0,
        )
        if meta_res.status_code == 200 and meta_res.content:
            meta_json = meta_res.json()
            normalized["likes"] = int(meta_json.get("like_count") or 0)
            normalized["comments"] = int(meta_json.get("comments_count") or 0)
            normalized["media_product_type"] = meta_json.get("media_product_type")

        try:
            ins_res = await self._request(
                "GET",
                f"{self.api_base}/{external_post_id}/insights",
                params={
                    "metric": "reach,saved,shares,views",
                    "access_token": self.access_token,
                },
                timeout=20.0,
            )
            if ins_res.status_code == 200 and ins_res.content:
                for item in ins_res.json().get("data") or []:
                    name = str(item.get("name") or "")
                    values = item.get("values") or []
                    val = values[0].get("value", 0) if values else 0
                    val_int = int(val or 0)
                    if name == "reach":
                        normalized["reach"] = val_int
                    elif name == "saved":
                        normalized["saved"] = val_int
                    elif name == "shares":
                        normalized["shares"] = val_int
                    elif name == "views":
                        normalized["video_views"] = val_int
                        normalized["impressions"] = val_int
        except Exception as exc:
            logger.warning("Insights lookup unavailable for '%s': %s", external_post_id, exc)

        return normalized
