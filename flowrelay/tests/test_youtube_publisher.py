"""Offline MockTransport tests for YouTubePublisher metadata, OAuth, resumable upload & stats."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from flowrelay.publishers.youtube import (
    CHUNK_ALIGNMENT,
    OAUTH_TOKEN_URL,
    YOUTUBE_UPLOAD_URL,
    YOUTUBE_VIDEOS_URL,
    YouTubeAuthExpiredError,
    YouTubePublisher,
    build_shorts_metadata,
)


def test_build_shorts_metadata_sanitizes_and_enforces_limits() -> None:
    long_title = "A <super> long Hinglish hook " + ("story " * 30)
    devanagari_desc = ("हिंदी कहानी <script> " * 400).strip()
    many_tags = [f"#tag{i:03d}_<bad>" for i in range(120)]

    meta = build_shorts_metadata(
        headline=long_title,
        caption=devanagari_desc,
        hashtags=many_tags,
        privacy_status="unlisted",
        category_id="24",
        made_for_kids=False,
        contains_synthetic_media=True,
        default_language="hi",
    )

    snippet = meta["snippet"]
    status = meta["status"]

    assert len(snippet["title"]) <= 100
    assert "<" not in snippet["title"] and ">" not in snippet["title"]

    desc_bytes = snippet["description"].encode("utf-8")
    assert len(desc_bytes) <= 5000
    assert "<" not in snippet["description"] and ">" not in snippet["description"]
    assert "#shorts" in snippet["description"].lower()

    tags_csv = ",".join(snippet["tags"])
    assert len(tags_csv) <= 500
    assert all(not t.startswith("#") and "<" not in t and ">" not in t for t in snippet["tags"])

    assert status == {
        "privacyStatus": "unlisted",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
        "embeddable": True,
    }
    assert snippet["categoryId"] == "24"
    assert snippet["defaultLanguage"] == "hi"


@pytest.mark.asyncio
async def test_oauth_caching_and_invalid_grant_raises_without_secret_leak() -> None:
    token_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url) == OAUTH_TOKEN_URL:
            token_calls += 1
            return httpx.Response(200, json={"access_token": "ACC_SUPER_SECRET", "expires_in": 3600})
        if str(request.url).startswith(YOUTUBE_VIDEOS_URL):
            assert request.headers.get("authorization") == "Bearer ACC_SUPER_SECRET"
            return httpx.Response(
                200,
                json={"items": [{"statistics": {"viewCount": "4200", "likeCount": "310", "commentCount": "19"}}]},
            )
        raise AssertionError(f"Unexpected URL: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pub = YouTubePublisher(
            client_id="cid_123",
            client_secret="SEC_TOP_SECRET",
            refresh_token="REF_TOP_SECRET",
            http_client=client,
        )
        m1 = await pub.fetch_analytics("yt_1")
        m2 = await pub.fetch_analytics("yt_1")

    assert token_calls == 1
    assert m1 == m2 == {
        "impressions": 4200,
        "reach": 4200,
        "views": 4200,
        "video_views": 4200,
        "likes": 310,
        "comments": 19,
        "shares": 0,
        "saved": 0,
    }

    def _expired_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Token revoked SEC_TOP_SECRET REF_TOP_SECRET",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_expired_handler)) as client:
        pub_exp = YouTubePublisher(
            client_id="cid_123",
            client_secret="SEC_TOP_SECRET",
            refresh_token="REF_TOP_SECRET",
            http_client=client,
        )
        with pytest.raises(YouTubeAuthExpiredError) as exc_info:
            await pub_exp.fetch_analytics("yt_1")

    msg = str(exc_info.value)
    assert "In Production" in msg
    assert "flowrelay.scripts.youtube_auth" in msg
    assert "SEC_TOP_SECRET" not in msg
    assert "REF_TOP_SECRET" not in msg


@pytest.mark.asyncio
async def test_resumable_multichunk_upload_and_alignment_guard(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="multiple of 262144"):
        YouTubePublisher(
            client_id="c",
            client_secret="s",
            refresh_token="r",
            chunk_size=100_000,
        )

    mp4 = tmp_path / "short.mp4"
    total_bytes = CHUNK_ALIGNMENT * 2 + 12345  # 3 chunks
    payload_bytes = b"V" * total_bytes
    mp4.write_bytes(payload_bytes)

    seen_ranges: list[str] = []
    received = bytearray()
    init_body: dict = {}
    session_uri = "https://upload.example.test/session/abc"

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal init_body
        url = str(request.url)
        if url == OAUTH_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "tok_ok", "expires_in": 3600})
        if request.method == "POST" and url.startswith(YOUTUBE_UPLOAD_URL):
            assert request.headers["x-upload-content-type"] == "video/mp4"
            assert request.headers["x-upload-content-length"] == str(total_bytes)
            init_body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, headers={"Location": session_uri})
        if request.method == "PUT" and url == session_uri:
            cr = request.headers["content-range"]
            seen_ranges.append(cr)
            received.extend(request.content)
            if len(received) < total_bytes:
                return httpx.Response(308, headers={"Range": f"bytes=0-{len(received) - 1}"})
            return httpx.Response(200, json={"id": "yt_abc123"})
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pub = YouTubePublisher(
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            contains_synthetic_media=True,
            chunk_size=CHUNK_ALIGNMENT,
            http_client=client,
        )
        res = await pub.publish_reel(
            str(mp4),
            "Awesome dubbed reel!",
            headline="Train Mystery",
            hashtags=["#Hindi", "#Mystery"],
        )

    assert res.external_post_id == "yt_abc123"
    assert res.permalink == "https://youtube.com/shorts/yt_abc123"
    assert bytes(received) == payload_bytes
    assert seen_ranges == [
        f"bytes 0-{CHUNK_ALIGNMENT - 1}/{total_bytes}",
        f"bytes {CHUNK_ALIGNMENT}-{CHUNK_ALIGNMENT * 2 - 1}/{total_bytes}",
        f"bytes {CHUNK_ALIGNMENT * 2}-{total_bytes - 1}/{total_bytes}",
    ]
    assert init_body["status"]["containsSyntheticMedia"] is True
    assert init_body["snippet"]["title"] == "Train Mystery #Shorts"
