"""Async YouTube Data API v3 Shorts publisher using httpx resumable uploads."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx

from flowrelay.config.settings import settings
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("YouTubePublisher")

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"

CHUNK_ALIGNMENT = 262144  # 256 KiB required by YouTube resumable uploads
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB (16 * 256 KiB)
MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_BYTES = 5000
MAX_TAGS_TOTAL_CHARS = 500
MAX_SHORTS_DURATION_SEC = 180.0

_RANGE_END_RE = re.compile(r"bytes=0-(\d+)", re.IGNORECASE)
_AUTH_EXPIRED_MSG = (
    "YouTube OAuth refresh token expired or revoked. Ensure OAuth app is 'In Production' "
    "and run: flowrelay/venv/Scripts/python.exe -m flowrelay.scripts.youtube_auth"
)


class YouTubeAuthExpiredError(RuntimeError):
    """Raised when YouTube OAuth returns `invalid_grant` (expired or revoked refresh token)."""


def _strip_angle_brackets(text: str) -> str:
    return text.replace("<", "").replace(">", "")


def _truncate_chars(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    clipped = text[:max_chars]
    last_space = clipped.rfind(" ")
    if last_space >= int(max_chars * 0.6):
        return clipped[:last_space].rstrip()
    return clipped.rstrip()


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    out_chars: list[str] = []
    used = 0
    for ch in text:
        ch_len = len(ch.encode("utf-8"))
        if used + ch_len > max_bytes:
            break
        out_chars.append(ch)
        used += ch_len
    return "".join(out_chars).rstrip()


def build_shorts_metadata(
    *,
    headline: str | None = None,
    caption: str = "",
    hashtags: Iterable[str] | None = None,
    privacy_status: str = "public",
    category_id: str = "22",
    made_for_kids: bool = False,
    contains_synthetic_media: bool = True,
    default_language: str = "hi",
) -> dict[str, Any]:
    """Build sanitized YouTube Shorts snippet + status payload respecting all API limits."""
    clean_headline = " ".join(_strip_angle_brackets((headline or "").strip()).split())
    clean_caption = _strip_angle_brackets((caption or "").strip())

    if clean_headline:
        base_title = clean_headline
    else:
        first_line = next((ln.strip() for ln in clean_caption.splitlines() if ln.strip()), "")
        base_title = " ".join(first_line.split()) or "Shorts"

    if "#shorts" not in base_title.lower():
        if len(base_title) + len(" #Shorts") <= MAX_TITLE_CHARS:
            title = f"{base_title} #Shorts"
        else:
            title = _truncate_chars(base_title, MAX_TITLE_CHARS)
    else:
        title = _truncate_chars(base_title, MAX_TITLE_CHARS)

    raw_tags = [str(t).strip() for t in (hashtags or []) if str(t).strip()]
    normalized_hash_tokens: list[str] = []
    seen_hashes: set[str] = set()
    for tok in raw_tags:
        stripped = _strip_angle_brackets(tok).strip()
        if not stripped:
            continue
        hashed = stripped if stripped.startswith("#") else f"#{stripped}"
        key = hashed.lower()
        if key not in seen_hashes and key not in clean_caption.lower():
            seen_hashes.add(key)
            normalized_hash_tokens.append(hashed)

    desc_parts = [p for p in (clean_caption, " ".join(normalized_hash_tokens)) if p]
    description = "\n\n".join(desc_parts)
    if "#shorts" not in description.lower():
        suffix = "\n\n#Shorts" if description else "#Shorts"
        budget = MAX_DESCRIPTION_BYTES - len(suffix.encode("utf-8"))
        trimmed = _truncate_utf8_bytes(description, max(0, budget))
        description = f"{trimmed}\n\n#Shorts" if trimmed else "#Shorts"
    else:
        description = _truncate_utf8_bytes(description, MAX_DESCRIPTION_BYTES)

    tags: list[str] = []
    seen_tags: set[str] = set()
    running_len = 0
    for tok in raw_tags:
        tag = _strip_angle_brackets(tok).lstrip("#").strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen_tags:
            continue
        added_len = len(tag) if not tags else (1 + len(tag))
        if running_len + added_len > MAX_TAGS_TOTAL_CHARS:
            continue
        seen_tags.add(key)
        tags.append(tag)
        running_len += added_len

    safe_privacy = privacy_status.strip().lower()
    if safe_privacy not in {"public", "unlisted", "private"}:
        safe_privacy = "public"

    snippet: dict[str, Any] = {
        "title": title,
        "description": description,
        "tags": tags,
        "categoryId": str(category_id or "22"),
        "defaultLanguage": str(default_language or "hi"),
        "defaultAudioLanguage": str(default_language or "hi"),
    }
    status: dict[str, Any] = {
        "privacyStatus": safe_privacy,
        "selfDeclaredMadeForKids": bool(made_for_kids),
        "containsSyntheticMedia": bool(contains_synthetic_media),
        "embeddable": True,
    }
    return {"snippet": snippet, "status": status}


def _probe_video_info(video_path: Path) -> dict[str, float]:
    """Best-effort ffprobe check returning `width`, `height`, and `duration` (never blocks)."""
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,duration:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        data = json.loads(proc.stdout)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return {}

    streams = data.get("streams") or []
    stream = streams[0] if streams and isinstance(streams[0], dict) else {}
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    info: dict[str, float] = {}
    for key in ("width", "height"):
        val = stream.get(key)
        if isinstance(val, (int, float)) and val > 0:
            info[key] = float(val)
    raw_dur = stream.get("duration") or fmt.get("duration")
    if raw_dur is not None:
        try:
            dur = float(raw_dur)
            if dur > 0:
                info["duration"] = dur
        except (ValueError, TypeError):
            pass
    return info


class YouTubePublisher(BasePublisher):
    """YouTube Shorts driver with OAuth token caching and 256 KiB-aligned resumable uploads."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        *,
        privacy_status: str | None = None,
        category_id: str | None = None,
        made_for_kids: bool | None = None,
        contains_synthetic_media: bool | None = None,
        default_language: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if chunk_size <= 0 or chunk_size % CHUNK_ALIGNMENT != 0:
            raise ValueError(
                f"chunk_size must be a positive multiple of {CHUNK_ALIGNMENT} bytes; got {chunk_size}."
            )
        self.client_id = (client_id if client_id is not None else settings.YOUTUBE_CLIENT_ID).strip()
        self.client_secret = (
            client_secret if client_secret is not None else settings.YOUTUBE_CLIENT_SECRET
        ).strip()
        self.refresh_token = (
            refresh_token if refresh_token is not None else settings.YOUTUBE_REFRESH_TOKEN
        ).strip()
        self.privacy_status = (
            privacy_status if privacy_status is not None else settings.YOUTUBE_PRIVACY_STATUS
        ).strip().lower() or "public"
        self.category_id = (
            category_id if category_id is not None else settings.YOUTUBE_CATEGORY_ID
        ).strip() or "22"
        self.made_for_kids = (
            bool(made_for_kids) if made_for_kids is not None else settings.YOUTUBE_MADE_FOR_KIDS
        )
        self.contains_synthetic_media = (
            bool(contains_synthetic_media)
            if contains_synthetic_media is not None
            else settings.YOUTUBE_CONTAINS_SYNTHETIC_MEDIA
        )
        self.default_language = (
            default_language if default_language is not None else settings.YOUTUBE_DEFAULT_LANGUAGE
        ).strip() or "hi"
        self.chunk_size = int(chunk_size)
        self._http_client = http_client
        self._cached_access_token: str | None = None
        self._token_expires_at: float = 0.0

    def _redact(self, text: str) -> str:
        out = text
        for secret in (self.client_secret, self.refresh_token, self._cached_access_token):
            if secret:
                out = out.replace(secret, "<REDACTED>")
        return out

    def _require_credentials(self) -> None:
        if not self.client_id or not self.client_secret or not self.refresh_token:
            raise ValueError(
                "Missing YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, or YOUTUBE_REFRESH_TOKEN."
            )

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        self._require_credentials()
        now = time.monotonic()
        if self._cached_access_token and now < self._token_expires_at:
            return self._cached_access_token

        res = await client.post(
            OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
            },
            timeout=30.0,
        )
        payload: dict[str, Any] = {}
        try:
            payload = res.json() if res.content else {}
        except ValueError:
            payload = {}

        if res.status_code != 200 or "access_token" not in payload:
            err_code = str(payload.get("error") or "").lower()
            if err_code == "invalid_grant" or "invalid_grant" in res.text.lower():
                raise YouTubeAuthExpiredError(_AUTH_EXPIRED_MSG)
            raise RuntimeError(
                f"YouTube OAuth token refresh failed (HTTP {res.status_code}): "
                f"{self._redact(res.text[:400])}"
            )

        token = str(payload["access_token"])
        try:
            expires_in = float(payload.get("expires_in", 3600))
        except (ValueError, TypeError):
            expires_in = 3600.0
        self._cached_access_token = token
        self._token_expires_at = now + max(0.0, expires_in - 60.0)
        return token

    async def _upload_with_client(
        self,
        client: httpx.AsyncClient,
        video_path: Path,
        metadata: dict[str, Any],
    ) -> PublishResult:
        token = await self._get_access_token(client)
        total_size = video_path.stat().st_size
        if total_size <= 0:
            raise ValueError(f"Video file is empty: {video_path}")

        init_res = await client.post(
            YOUTUBE_UPLOAD_URL,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(total_size),
            },
            json=metadata,
            timeout=30.0,
        )
        if init_res.status_code not in {200, 201}:
            raise RuntimeError(
                f"YouTube resumable upload init failed (HTTP {init_res.status_code}): "
                f"{self._redact(init_res.text[:400])}"
            )
        session_uri = init_res.headers.get("location")
        if not session_uri:
            raise RuntimeError("YouTube resumable upload init returned no Location header.")

        with open(video_path, "rb") as f:
            offset = 0
            while offset < total_size:
                f.seek(offset)
                chunk = f.read(self.chunk_size)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                put_res = await client.put(
                    session_uri,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{total_size}",
                    },
                    content=chunk,
                    timeout=180.0,
                )
                if put_res.status_code in {200, 201}:
                    data = put_res.json() if put_res.content else {}
                    video_id = str(data.get("id") or "").strip()
                    if not video_id:
                        raise RuntimeError(
                            f"YouTube upload completed without video id: "
                            f"{self._redact(put_res.text[:400])}"
                        )
                    permalink = f"https://youtube.com/shorts/{video_id}"
                    logger.info("Published YouTube Short id=%s permalink=%s", video_id, permalink)
                    return PublishResult(
                        external_post_id=video_id,
                        permalink=permalink,
                        raw_response=data,
                    )
                if put_res.status_code == 308:
                    range_hdr = put_res.headers.get("range", "")
                    match = _RANGE_END_RE.match(range_hdr.strip())
                    next_offset = int(match.group(1)) + 1 if match else end + 1
                    if next_offset <= offset or next_offset >= total_size:
                        raise RuntimeError(
                            f"YouTube resumable upload returned unexpected 308 range "
                            f"'{range_hdr}' at offset {offset}/{total_size}."
                        )
                    offset = next_offset
                    continue
                raise RuntimeError(
                    f"YouTube resumable chunk upload failed (HTTP {put_res.status_code}): "
                    f"{self._redact(put_res.text[:400])}"
                )

        raise RuntimeError(
            f"YouTube resumable upload ended without completion response ({total_size} bytes)."
        )

    async def publish_reel(
        self,
        video_url: str,
        caption: str,
        share_to_feed: bool = True,
        cover_url: str | None = None,
        *,
        headline: str | None = None,
        hashtags: Iterable[str] | None = None,
    ) -> PublishResult:
        """Upload a local lossless MP4 directly as a YouTube Short (ignores tunnel URLs)."""
        del share_to_feed, cover_url
        video_path = Path(video_url)
        if not video_path.is_file():
            raise FileNotFoundError(f"Local MP4 not found for YouTube Shorts upload: {video_path}")

        probe = await asyncio.to_thread(_probe_video_info, video_path)
        dur = probe.get("duration")
        if dur is not None and dur > MAX_SHORTS_DURATION_SEC:
            logger.warning(
                "Video '%s' duration %.1fs exceeds 180s YouTube Shorts limit; uploading anyway.",
                video_path.name,
                dur,
            )
        width, height = probe.get("width"), probe.get("height")
        if width is not None and height is not None and width > height:
            logger.warning(
                "Video '%s' is landscape (%dx%d); YouTube may classify it as standard video.",
                video_path.name,
                int(width),
                int(height),
            )

        metadata = build_shorts_metadata(
            headline=headline,
            caption=caption,
            hashtags=hashtags,
            privacy_status=self.privacy_status,
            category_id=self.category_id,
            made_for_kids=self.made_for_kids,
            contains_synthetic_media=self.contains_synthetic_media,
            default_language=self.default_language,
        )

        if self._http_client is not None:
            return await self._upload_with_client(self._http_client, video_path, metadata)
        async with httpx.AsyncClient() as client:
            return await self._upload_with_client(client, video_path, metadata)

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        del image_url, caption
        raise NotImplementedError("YouTube Shorts publisher supports video reels only.")

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        del image_urls, caption
        raise NotImplementedError("YouTube Shorts publisher supports video reels only.")

    async def fetch_analytics(self, external_post_id: str) -> dict[str, Any]:
        """Fetch YouTube video statistics normalized to FlowRelay's Analytics schema."""
        if not external_post_id:
            return {}
        if self._http_client is not None:
            token = await self._get_access_token(self._http_client)
            res = await self._http_client.get(
                YOUTUBE_VIDEOS_URL,
                params={"part": "statistics", "id": external_post_id},
                headers={"Authorization": f"Bearer {token}"},
                timeout=20.0,
            )
        else:
            async with httpx.AsyncClient() as client:
                token = await self._get_access_token(client)
                res = await client.get(
                    YOUTUBE_VIDEOS_URL,
                    params={"part": "statistics", "id": external_post_id},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=20.0,
                )

        if res.status_code != 200:
            raise RuntimeError(
                f"YouTube analytics fetch failed (HTTP {res.status_code}): "
                f"{self._redact(res.text[:400])}"
            )
        data = res.json() if res.content else {}
        items = data.get("items") or []
        if not items:
            return {}
        stats = items[0].get("statistics") or {}
        views = int(stats.get("viewCount") or 0)
        likes = int(stats.get("likeCount") or 0)
        comments = int(stats.get("commentCount") or 0)
        return {
            "impressions": views,
            "reach": views,
            "views": views,
            "video_views": views,
            "likes": likes,
            "comments": comments,
            "shares": 0,
            "saved": 0,
        }
