"""Multi-frame perceptual video hashing and chunked SHA-256 deduplication utilities."""

from __future__ import annotations

import hashlib
import io
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import imagehash
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"})
_BLACK_STD_THRESHOLD = 2.0


@dataclass(frozen=True)
class MediaHashes:
    """Computed binary and perceptual hashes for an image or video asset."""

    sha256_hash: str
    phash: str
    dhash: str
    frame_phashes: list[str]

    @property
    def composite_phash(self) -> str:
        return ":".join(self.frame_phashes)


def get_ffmpeg_binary() -> str:
    """Return system `ffmpeg` binary path."""
    ffmpeg_cmd = shutil.which("ffmpeg")
    if ffmpeg_cmd:
        return ffmpeg_cmd
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def get_ffprobe_binary() -> str:
    """Return system `ffprobe` binary path."""
    return shutil.which("ffprobe") or "ffprobe"


def compute_file_sha256(path: Path | str) -> str:
    """Compute SHA-256 hex digest using chunked 1 MB reads."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_video_duration_sec(video_path: Path) -> float:
    """Probe exact video duration in seconds via ffprobe (no shell=True)."""
    cmd = [
        get_ffprobe_binary(),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed on '{video_path}': {proc.stderr.strip()}")
    raw = proc.stdout.strip()
    try:
        dur = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid duration from ffprobe for '{video_path}': {raw!r}") from exc
    return max(0.0, dur)


def extract_video_frame(video_path: Path, timestamp_sec: float) -> Image.Image:
    """Extract one PNG frame at `timestamp_sec` directly into memory via ffmpeg."""
    cmd = [
        get_ffmpeg_binary(),
        "-ss",
        f"{max(0.0, timestamp_sec):.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False, timeout=20)
    if proc.returncode != 0 or not proc.stdout:
        stderr = proc.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"ffmpeg frame extract failed at {timestamp_sec:.3f}s: {stderr}")
    img = Image.open(io.BytesIO(proc.stdout))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    return img


def _frame_visual_score(img: Image.Image) -> float:
    """Return pixel luminance std-dev to detect solid black/blank frames."""
    arr = np.asarray(img.convert("L"), dtype=np.float32)
    return float(arr.std()) if arr.size else 0.0


def _sample_timestamps(duration_sec: float) -> list[float]:
    if duration_sec < 1.5:
        return [max(0.0, duration_sec * 0.5)]
    return [duration_sec * 0.10, duration_sec * 0.50, duration_sec * 0.90]


def compute_media_hashes(path: Path | str) -> MediaHashes:
    """Compute SHA-256 plus single-image or 3-frame (10%, 50%, 90%) video perceptual hashes."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    sha256_hex = compute_file_sha256(file_path)
    ext = file_path.suffix.lower()

    if ext in VIDEO_EXTENSIONS:
        dur = probe_video_duration_sec(file_path)
        timestamps = _sample_timestamps(dur)
        frames: list[tuple[Image.Image, float]] = []
        for ts in timestamps:
            frame = extract_video_frame(file_path, ts)
            frames.append((frame, _frame_visual_score(frame)))

        frame_phashes = [str(imagehash.phash(img)) for img, _ in frames]
        # Prefer 50%-midpoint frame unless it is solid black; else choose highest-entropy frame.
        mid_idx = len(frames) // 2
        best_idx = mid_idx
        if frames[mid_idx][1] < _BLACK_STD_THRESHOLD:
            best_idx = max(range(len(frames)), key=lambda i: frames[i][1])
        primary_img = frames[best_idx][0]
        return MediaHashes(
            sha256_hash=sha256_hex,
            phash=str(imagehash.phash(primary_img)),
            dhash=str(imagehash.dhash(primary_img)),
            frame_phashes=frame_phashes,
        )

    img = Image.open(file_path)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    phash_str = str(imagehash.phash(img))
    dhash_str = str(imagehash.dhash(img))
    return MediaHashes(
        sha256_hash=sha256_hex,
        phash=phash_str,
        dhash=dhash_str,
        frame_phashes=[phash_str],
    )


def compute_hashes(file_path: str | Path) -> dict[str, str]:
    """Backward-compatible wrapper returning dict keys `sha256`, `phash`, `dhash`."""
    res = compute_media_hashes(file_path)
    return {
        "sha256": res.sha256_hash,
        "phash": res.composite_phash if len(res.frame_phashes) > 1 else res.phash,
        "dhash": res.dhash,
    }


def hamming_distance(hash1_str: str, hash2_str: str) -> int:
    """Calculate Hamming distance between two hex perceptual hash strings."""
    try:
        h1 = imagehash.hex_to_hash(hash1_str)
        h2 = imagehash.hex_to_hash(hash2_str)
        return int(h1 - h2)
    except Exception:
        val1 = int(hash1_str, 16)
        val2 = int(hash2_str, 16)
        return bin(val1 ^ val2).count("1")


def _extract_hash_list(value: MediaHashes | str | list[str]) -> list[str]:
    if isinstance(value, MediaHashes):
        return [h.strip() for h in value.frame_phashes if h.strip()]
    if isinstance(value, list):
        return [str(h).strip() for h in value if str(h).strip()]
    return [part.strip() for part in str(value).split(":") if part.strip()]


def are_video_hashes_duplicate(
    h1: MediaHashes | str | list[str],
    h2: MediaHashes | str | list[str],
    threshold: int = 5,
) -> bool:
    """Return True only when all aligned sampled frames match within `threshold` Hamming bits."""
    list1 = _extract_hash_list(h1)
    list2 = _extract_hash_list(h2)
    if not list1 or not list2:
        return False
    if len(list1) == len(list2):
        return all(hamming_distance(a, b) <= threshold for a, b in zip(list1, list2, strict=True))
    # Fallback when comparing single-frame legacy hash to a multi-frame composite hash.
    mid1 = list1[len(list1) // 2]
    mid2 = list2[len(list2) // 2]
    return hamming_distance(mid1, mid2) <= threshold


def check_is_duplicate(new_phash: str, db_session, threshold: int = 5) -> bool:
    """Check `posts.phash` in SQLite for duplicate perceptual hashes."""
    from flowrelay.database.models import Post

    if not new_phash:
        return False
    existing_posts = db_session.query(Post.phash).filter(Post.phash.isnot(None)).all()
    for (existing_phash,) in existing_posts:
        if not existing_phash:
            continue
        if are_video_hashes_duplicate(new_phash, existing_phash, threshold=threshold):
            logger.info("Duplicate detected against existing hash (threshold=%d).", threshold)
            return True
    return False
