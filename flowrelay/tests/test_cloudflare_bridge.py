"""Offline tests for HTTP 206 media server, file staging, and path-traversal blocking."""

from __future__ import annotations

import http.client
import threading
from pathlib import Path

import httpx
import pytest

from flowrelay.publishers.cloudflare_bridge import (
    build_public_media_url,
    create_media_server,
    stage_media_file,
)


def test_media_server_health_range_206_and_traversal_blocked(tmp_path: Path) -> None:
    serve_dir = tmp_path / "media_out"
    dl_dir = tmp_path / "downloads"
    src_file = tmp_path / "source_reel.mp4"
    payload = bytes(range(256)) * 4  # 1024 bytes deterministic binary
    src_file.write_bytes(payload)

    staged = stage_media_file(src_file, "job1_hi.mp4", media_serve_dir=serve_dir)
    assert staged.is_file()
    assert staged.read_bytes() == payload

    assert (
        build_public_media_url("job1_hi.mp4", "https://example.trycloudflare.com")
        == "https://example.trycloudflare.com/media/job1_hi.mp4"
    )
    with pytest.raises(ValueError):
        build_public_media_url("job1_hi.mp4", "http://localhost:8000")

    server = create_media_server(port=0, media_serve_dir=serve_dir, downloads_dir=dl_dir)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        health = httpx.get(f"{base}/health", timeout=5.0)
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        partial = httpx.get(
            f"{base}/media/job1_hi.mp4",
            headers={"Range": "bytes=0-99"},
            timeout=5.0,
        )
        assert partial.status_code == 206
        assert partial.headers["content-range"] == "bytes 0-99/1024"
        assert partial.headers["accept-ranges"] == "bytes"
        assert partial.headers["content-type"] == "video/mp4"
        assert partial.content == payload[:100]

        # Literal un-normalized traversal path via raw http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/media/../../.env")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status in (400, 403, 404)

        enc_traversal = httpx.get(f"{base}/media/%2e%2e%2f%2e%2e%2f.env", timeout=5.0)
        assert enc_traversal.status_code in (400, 403, 404)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
