"""Cloudflare Tunnel URL mapping and health verification utility."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import httpx

from flowrelay.config.settings import settings
from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("TunnelUtility")

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})


def validate_public_https_url(url: str) -> str:
    """Validate that `url` is a public HTTPS URL (rejects HTTP and loopback hosts)."""
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or host in _LOCAL_HOSTS or host.endswith(".local"):
        raise ValueError(
            "CLOUDFLARE_TUNNEL_URL must be a public HTTPS URL; refusing to upload "
            "unpublished media to third-party hosts."
        )
    return cleaned


def build_public_media_url(unique_filename: str, tunnel_url: str | None = None) -> str:
    """Construct and validate a public HTTPS URL pointing at `/media/<unique_filename>`."""
    name = Path(unique_filename).name
    if not name or name != unique_filename or any(ch in unique_filename for ch in ("/", "\\", "\0")):
        raise ValueError(f"Invalid staged media filename: {unique_filename!r}")
    base = validate_public_https_url(tunnel_url or settings.CLOUDFLARE_TUNNEL_URL)
    return f"{base}/media/{name}"


def get_public_media_url(local_file_path: str | Path) -> str | None:
    """Map a local media file path to a public Cloudflare HTTPS URL if configured."""
    raw_base = settings.CLOUDFLARE_TUNNEL_URL.strip()
    if not raw_base:
        logger.warning("CLOUDFLARE_TUNNEL_URL is not configured.")
        return None
    try:
        return build_public_media_url(Path(local_file_path).name, raw_base)
    except ValueError as exc:
        logger.warning("Invalid CLOUDFLARE_TUNNEL_URL: %s", exc)
        return None


def get_public_url(local_file_path: str | Path) -> str | None:
    """Alias for `get_public_media_url`."""
    return get_public_media_url(local_file_path)


def verify_tunnel_health(timeout_seconds: float = 5.0, tunnel_url: str | None = None) -> bool:
    """Verify tunnel `/health` endpoint returns HTTP 200 OK."""
    raw_base = (tunnel_url or settings.CLOUDFLARE_TUNNEL_URL).strip().rstrip("/")
    if not raw_base:
        return False
    health_url = f"{raw_base}/health"
    try:
        res = httpx.get(health_url, timeout=timeout_seconds)
        return res.status_code == 200
    except httpx.HTTPError as exc:
        logger.warning("Tunnel health verification failed for '%s': %s", health_url, exc)
        return False
