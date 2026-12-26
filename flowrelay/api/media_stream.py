"""Authenticated HTTP 206 Byte Range MP4 streaming helper with traversal protection."""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK_SIZE = 256 * 1024

mimetypes.add_type("video/mp4", ".mp4")


def validate_contained_file(target: Path, allowed_roots: tuple[Path, ...]) -> Path:
    """Resolve `target` and verify it sits strictly inside one of `allowed_roots`."""
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Video file not found.") from exc
    for root in allowed_roots:
        try:
            resolved.relative_to(root.resolve())
            if resolved.is_file():
                return resolved
        except ValueError:
            continue
    raise HTTPException(status_code=404, detail="Video file not found.")


def _iter_file_range(path: Path, start: int, end: int) -> Iterator[bytes]:
    remaining = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            chunk = f.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def build_video_range_response(
    file_path: Path,
    request: Request,
    *,
    allowed_roots: tuple[Path, ...],
) -> StreamingResponse:
    """Return HTTP 206 Partial Content or HTTP 200 full video stream safely."""
    safe_path = validate_contained_file(file_path, allowed_roots)
    total_size = safe_path.stat().st_size
    content_type, _ = mimetypes.guess_type(str(safe_path))
    media_type = content_type or "video/mp4"

    range_header = (request.headers.get("range") or "").strip()
    if range_header:
        match = _RANGE_RE.match(range_header)
        if not match:
            raise HTTPException(
                status_code=416,
                detail="Invalid Range header.",
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        start_s, end_s = match.group(1), match.group(2)
        if not start_s and not end_s:
            raise HTTPException(
                status_code=416,
                detail="Empty Range header.",
                headers={"Content-Range": f"bytes */{total_size}"},
            )
        if start_s:
            start = int(start_s)
            end = int(end_s) if end_s else total_size - 1
        else:
            suffix_len = int(end_s)
            if suffix_len <= 0:
                raise HTTPException(
                    status_code=416,
                    detail="Invalid suffix range.",
                    headers={"Content-Range": f"bytes */{total_size}"},
                )
            start = max(0, total_size - suffix_len)
            end = total_size - 1

        end = min(end, total_size - 1)
        if start >= total_size or start > end:
            raise HTTPException(
                status_code=416,
                detail="Requested Range Not Satisfiable.",
                headers={"Content-Range": f"bytes */{total_size}"},
            )

        length = end - start + 1
        headers = {
            "Content-Range": f"bytes {start}-{end}/{total_size}",
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
        }
        return StreamingResponse(
            _iter_file_range(safe_path, start, end),
            status_code=206,
            media_type=media_type,
            headers=headers,
        )

    headers = {
        "Content-Length": str(total_size),
        "Accept-Ranges": "bytes",
    }
    return StreamingResponse(
        _iter_file_range(safe_path, 0, max(0, total_size - 1)) if total_size > 0 else iter(()),
        status_code=200,
        media_type=media_type,
        headers=headers,
    )
