"""Local HTTP 206 media server and safe staging bridge for Cloudflare Tunnel."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from flowrelay.config.settings import settings
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.utils.tunnel import build_public_media_url

logger = setup_logger("CloudflareBridge")

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

# Ensure Windows MIME registry always identifies MP4 cleanly.
mimetypes.add_type("video/mp4", ".mp4")


def _validate_filename(raw_name: str) -> str | None:
    """Reject traversal, separators, empty names, and null bytes."""
    if not raw_name or "\x00" in raw_name:
        return None
    if "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        return None
    if Path(raw_name).name != raw_name:
        return None
    return raw_name


def _resolve_media_path(filename: str, media_serve_dir: Path, downloads_dir: Path) -> Path | None:
    safe_name = _validate_filename(filename)
    if safe_name is None:
        return None
    for root_dir in (media_serve_dir, downloads_dir):
        root_resolved = root_dir.resolve()
        candidate = (root_resolved / safe_name).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def stage_media_file(
    src_path: Path | str,
    unique_filename: str,
    media_serve_dir: Path | None = None,
) -> Path:
    """Stage `src_path` into `MEDIA_SERVE_DIR / unique_filename` via hardlink or copy fallback."""
    safe_name = _validate_filename(unique_filename)
    if safe_name is None:
        raise ValueError(f"Unsafe staged media filename: {unique_filename!r}")
    src = Path(src_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Source media file not found: {src}")

    target_dir = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    dst = target_dir / safe_name
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
    return dst


def get_public_url(local_file_path: str | Path, tunnel_url: str | None = None) -> str:
    """Build validated public HTTPS URL for a staged media file."""
    return build_public_media_url(Path(local_file_path).name, tunnel_url)


def _make_handler_class(media_serve_dir: Path, downloads_dir: Path) -> type[BaseHTTPRequestHandler]:
    class MediaBridgeHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _serve_media(self) -> None:
            parsed_path = unquote(urlparse(self.path).path)
            if parsed_path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            if not parsed_path.startswith("/media/"):
                self.send_error(404, "Not found")
                return

            raw_name = parsed_path[len("/media/") :]
            if _validate_filename(raw_name) is None:
                self.send_error(403, "Forbidden filename")
                return

            file_path = _resolve_media_path(raw_name, media_serve_dir, downloads_dir)
            if file_path is None:
                self.send_error(404, "File not found")
                return

            total_size = file_path.stat().st_size
            content_type, _ = mimetypes.guess_type(str(file_path))
            content_type = content_type or "application/octet-stream"

            range_header = self.headers.get("Range")
            if range_header:
                match = _RANGE_RE.match(range_header.strip())
                if not match:
                    self.send_error(416, "Requested Range Not Satisfiable")
                    return
                start_s, end_s = match.group(1), match.group(2)
                if not start_s and not end_s:
                    self.send_error(416, "Requested Range Not Satisfiable")
                    return
                if start_s:
                    start = int(start_s)
                    end = int(end_s) if end_s else total_size - 1
                else:
                    suffix_len = int(end_s)
                    start = max(0, total_size - suffix_len)
                    end = total_size - 1
                end = min(end, total_size - 1)
                if start > end or start >= total_size:
                    self.send_error(416, "Requested Range Not Satisfiable")
                    return

                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if self.command != "HEAD":
                    with open(file_path, "rb") as f:
                        f.seek(start)
                        self.wfile.write(f.read(length))
                return

            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(total_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if self.command != "HEAD":
                with open(file_path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)

        def do_GET(self) -> None:
            self._serve_media()

        def do_HEAD(self) -> None:
            self._serve_media()

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    return MediaBridgeHandler


def create_media_server(
    port: int | None = None,
    *,
    host: str = "127.0.0.1",
    media_serve_dir: Path | None = None,
    downloads_dir: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer serving `/health` and `/media/<filename>`."""
    bind_port = settings.PORT_LOCAL_SERVER if port is None else int(port)
    serve_dir = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
    dl_dir = (downloads_dir or settings.DOWNLOADS_DIR).resolve()
    serve_dir.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer((host, bind_port), _make_handler_class(serve_dir, dl_dir))


_httpd: ThreadingHTTPServer | None = None


def start_media_server(
    port: int | None = None,
    *,
    media_serve_dir: Path | None = None,
    downloads_dir: Path | None = None,
) -> ThreadingHTTPServer:
    """Start the local HTTP 206 media server on a daemon thread bound to `127.0.0.1`."""
    global _httpd
    if _httpd is not None:
        return _httpd
    server = create_media_server(
        port=port,
        host="127.0.0.1",
        media_serve_dir=media_serve_dir,
        downloads_dir=downloads_dir,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _httpd = server
    actual_port = server.server_address[1]
    logger.info(
        "Local media HTTP server listening on http://127.0.0.1:%d (serve=%s)",
        actual_port,
        media_serve_dir or settings.MEDIA_SERVE_DIR,
    )
    return server


def stop_media_server() -> None:
    """Stop the singleton local media server if running."""
    global _httpd
    if _httpd is not None:
        _httpd.shutdown()
        _httpd.server_close()
        _httpd = None
