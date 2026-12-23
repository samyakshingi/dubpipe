"""Offline MockTransport tests for Meta Graph API v26.0+ InstagramPublisher."""

from __future__ import annotations

import httpx
import pytest

from flowrelay.publishers.instagram import InstagramPublisher


@pytest.mark.asyncio
async def test_publish_reel_v26_flow_host_routing_and_permalink() -> None:
    calls: list[tuple[str, str]] = []
    poll_count = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        calls.append((request.method, str(request.url)))
        path = request.url.path
        if request.method == "POST" and path.endswith("/media"):
            return httpx.Response(200, json={"id": "cont_999"})
        if request.method == "GET" and path.endswith("/cont_999"):
            poll_count += 1
            status = "IN_PROGRESS" if poll_count == 1 else "FINISHED"
            return httpx.Response(200, json={"status_code": status})
        if request.method == "POST" and path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "media_777"})
        if request.method == "GET" and path.endswith("/media_777"):
            return httpx.Response(200, json={"permalink": "https://instagram.com/reel/xyz"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pub = InstagramPublisher(
            instagram_account_id="178400001",
            access_token="IGA_FAKE_TOKEN",
            http_client=client,
            poll_interval_sec=0.0,
        )
        assert pub.api_base == "https://graph.instagram.com/v26.0"
        res = await pub.publish_reel(
            "https://demo.trycloudflare.com/media/reel_hi.mp4",
            "Awesome Hinglish reel #reels",
        )

    assert res.external_post_id == "media_777"
    assert res.permalink == "https://instagram.com/reel/xyz"
    assert poll_count == 2
    assert all("/v26.0/" in url and "/v20.0/" not in url for _, url in calls)
    assert all(url.startswith("https://graph.instagram.com/") for _, url in calls)


@pytest.mark.asyncio
async def test_fb_token_routing_error_status_and_no_localhost_fallback() -> None:
    def _error_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "cont_bad"})
        return httpx.Response(200, json={"status_code": "ERROR", "status": "corrupt codec"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_error_handler)) as client:
        pub = InstagramPublisher(
            instagram_account_id="178400002",
            access_token="EAA_FAKE_FB_TOKEN",
            http_client=client,
            poll_interval_sec=0.0,
        )
        assert pub.api_base == "https://graph.facebook.com/v26.0"

        with pytest.raises(ValueError, match="CLOUDFLARE_TUNNEL_URL"):
            await pub.publish_reel("http://localhost:8000/media/test.mp4", "caption")

        with pytest.raises(RuntimeError, match="ERROR"):
            await pub.publish_reel("https://demo.trycloudflare.com/media/test.mp4", "caption")


@pytest.mark.asyncio
async def test_fetch_analytics_returns_normalized_metrics() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/insights"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"name": "reach", "values": [{"value": 1200}]},
                        {"name": "saved", "values": [{"value": 45}]},
                        {"name": "shares", "values": [{"value": 19}]},
                        {"name": "views", "values": [{"value": 2400}]},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"like_count": 310, "comments_count": 28, "media_product_type": "REELS"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pub = InstagramPublisher(
            instagram_account_id="178400001",
            access_token="IGA_FAKE_TOKEN",
            http_client=client,
        )
        metrics = await pub.fetch_analytics("media_777")

    assert metrics == {
        "impressions": 2400,
        "reach": 1200,
        "likes": 310,
        "comments": 28,
        "shares": 19,
        "saved": 45,
        "video_views": 2400,
        "media_product_type": "REELS",
    }
