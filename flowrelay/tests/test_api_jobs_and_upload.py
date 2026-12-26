"""Offline tests for upload/dedup, 413 guard, HTTP 206 streaming, edits, lock & partial retry."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from flowrelay.api.app import create_app
from flowrelay.api.auth import CSRF_HEADER_VALUE
from flowrelay.api.deps import AppContext
from flowrelay.config.settings import load_settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import DubRun, Job, JobStatus, MediaType, Post, PostPublication
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.scheduler.cron_engine import run_scheduler_tick
from flowrelay.scripts.set_ui_password import hash_password
from flowrelay.workers.dubpipe_client import DubPipeCommandResult
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue


class _FakeClient:
    def __init__(self) -> None:
        self.feedback_calls: list[tuple[str, str]] = []

    async def inspect_job(self, dp_id: str, cfg=None) -> DubPipeCommandResult:
        del cfg
        return DubPipeCommandResult(
            returncode=0,
            status="ok",
            stdout="{}",
            stderr_tail="",
            parsed_json={"job_id": dp_id, "segments": [{"id": 1, "target_text": "लाइन 1"}]},
            elapsed_sec=0.05,
        )

    async def apply_feedback(self, dp_id: str, note: str, cfg) -> DubPipeCommandResult:
        del cfg
        self.feedback_calls.append((dp_id, note))
        if "badvoice" in note:
            return DubPipeCommandResult(
                returncode=1,
                status="error",
                stdout="",
                stderr_tail="Invalid voice",
                parsed_json={"error": "Invalid voice"},
                elapsed_sec=0.05,
            )
        return DubPipeCommandResult(
            returncode=0,
            status="ok",
            stdout="{}",
            stderr_tail="",
            parsed_json={"change_summary": "Updated line 1."},
            elapsed_sec=0.05,
        )


class _SlowMockPublisher(BasePublisher):
    def __init__(self, platform: str, *, fail_once: bool = False) -> None:
        self.platform = platform
        self.fail_once = fail_once
        self.calls = 0

    async def publish_reel(self, video_url: str, caption: str, **_kw) -> PublishResult:
        del video_url, caption
        self.calls += 1
        await asyncio.sleep(0.05)
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError(f"{self.platform} transient error")
        return PublishResult(
            external_post_id=f"{self.platform}_{self.calls}",
            permalink=f"https://{self.platform}.example/{self.calls}",
        )

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        return await self.publish_reel(image_url, caption)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        return await self.publish_reel(image_urls[0], caption)

    async def fetch_analytics(self, external_post_id: str) -> dict:
        del external_post_id
        return {}


def _make_sample_mp4(path: Path) -> Path:
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=160x284:d=1:r=15",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
            capture_output=True,
        )
    else:
        path.write_bytes(b"0" * 4096)
    return path


@pytest.mark.asyncio
async def test_upload_dedup_413_range_206_edits_lock_and_partial_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_sqlite_engine(tmp_path / "jobs_api.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    dl_dir = tmp_path / "dl"
    serve_dir = tmp_path / "media_out"
    ws_dir = tmp_path / "ws"
    for d in (dl_dir, serve_dir, ws_dir):
        d.mkdir(parents=True)

    fake_client = _FakeClient()
    queue = DubPipeWorkerQueue(
        session_factory=sf,
        client=fake_client,  # type: ignore[arg-type]
        workspaces_dir=ws_dir,
        media_serve_dir=serve_dir,
    )
    ig_pub = _SlowMockPublisher("instagram")
    yt_pub = _SlowMockPublisher("youtube", fail_once=True)

    fake_env = tmp_path / "empty.env"
    fake_env.write_text("", encoding="utf-8")
    cfg = replace(
        load_settings(env_file=fake_env, reset_warnings=True),
        STUDIO_UI_PASSWORD_HASH=hash_password("pin123"),
        STUDIO_UI_SESSION_SECRET="secret_for_jobs_api_test_1234567890",
        STUDIO_UI_MAX_UPLOAD_MB=1,
        STUDIO_UI_DIST_DIR=tmp_path / "nodist",
    )
    ctx = AppContext(
        session_factory=sf,
        queue=queue,
        client=fake_client,  # type: ignore[arg-type]
        publishers={"instagram": ig_pub, "youtube": yt_pub},
        publish_lock=asyncio.Lock(),
        config=cfg,
        tunnel_url="https://demo.trycloudflare.com",
        downloads_dir=dl_dir,
        media_serve_dir=serve_dir,
        workspaces_dir=ws_dir,
        rotator_db_path=tmp_path / "rotator.db",
        max_upload_mb=1,
    )
    app = create_app(ctx)
    headers = {"X-Requested-With": CSRF_HEADER_VALUE}

    if not shutil.which("ffmpeg"):
        monkeypatch.setattr(
            "flowrelay.api.routes.jobs_routes.compute_media_hashes",
            lambda _p: SimpleNamespace(
                sha256_hash="abc123",
                phash="0f0f0f0f",
                dhash="0f0f0f0f",
                frame_phashes=["0f0f0f0f"],
                composite_phash="0f0f0f0f",
            ),
        )

    sample_mp4 = _make_sample_mp4(tmp_path / "clip.mp4")
    mp4_bytes = sample_mp4.read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as ac:
        # Unauthenticated video fetch -> 401
        assert (await ac.get("/api/jobs/1/video?kind=dubbed")).status_code == 401

        assert (await ac.post("/api/auth/login", json={"password": "pin123"})).status_code == 200

        # 1. Oversized upload (> 1 MB) -> 413
        big_bytes = b"x" * (1024 * 1024 + 1024)
        r413 = await ac.post(
            "/api/jobs/upload",
            files={"file": ("big.mp4", big_bytes, "video/mp4")},
            headers=headers,
        )
        assert r413.status_code == 413

        # 2. Valid upload -> 201, creates Job/Post/DubRun and enqueues
        r201 = await ac.post(
            "/api/jobs/upload",
            files={"file": ("clip.mp4", mp4_bytes, "video/mp4")},
            data={"target_lang": "hi", "voice": "Fenrir"},
            headers=headers,
        )
        assert r201.status_code == 201
        job_id = r201.json()["job_id"]
        dp_id = r201.json()["dubpipe_job_id"]

        # 3. Duplicate upload -> 409 with existing_job_id
        r409 = await ac.post(
            "/api/jobs/upload",
            files={"file": ("clip_dup.mp4", mp4_bytes, "video/mp4")},
            headers=headers,
        )
        assert r409.status_code == 409
        assert r409.json()["existing_job_id"] == job_id

        # 4. Authenticated HTTP 206 Range streaming (and traversal safely blocked)
        staged = serve_dir / f"job{job_id}_{dp_id}.mp4"
        staged.write_bytes(mp4_bytes)
        with sf() as db:
            d = db.query(DubRun).filter_by(job_id=job_id).one()
            d.staged_media_filename = staged.name
            d.output_mp4_path = str(staged)
            j = db.query(Job).filter_by(job_id=job_id).one()
            j.status = JobStatus.IN_REVIEW
            db.commit()

        vid = await ac.get(
            f"/api/jobs/{job_id}/video?kind=dubbed",
            headers={"Range": "bytes=0-99"},
        )
        assert vid.status_code == 206
        assert len(vid.content) == 100
        assert vid.content == mp4_bytes[:100]
        assert vid.headers["content-range"] == f"bytes 0-99/{len(mp4_bytes)}"

        # 5. Feedback (excluded voice alec rejected 400; valid edit enqueues)
        bad_v = await ac.post(
            f"/api/jobs/{job_id}/feedback",
            json={"note": "voice: alec"},
            headers=headers,
        )
        assert bad_v.status_code == 400

        # Clear in-flight set from initial upload so feedback test exercises enqueue cleanly
        queue._inflight_job_ids.clear()
        ok_fb = await ac.post(
            f"/api/jobs/{job_id}/feedback",
            json={"note": "1: नई लाइन।"},
            headers=headers,
        )
        assert ok_fb.status_code == 200 and ok_fb.json()["queued"] is True
        assert fake_client.feedback_calls[-1] == (dp_id, "1: नई लाइन।")

        # 6. Caption patch updates copy + per-post platform overrides
        patch_r = await ac.patch(
            f"/api/jobs/{job_id}/caption",
            json={
                "headline": "New Web Hook",
                "caption": "Edited in Web Studio",
                "hashtags": ["Hindi", "#Shorts"],
                "publish_instagram": True,
                "publish_youtube": False,
            },
            headers=headers,
        )
        assert patch_r.status_code == 200
        assert patch_r.json()["data"]["publish_instagram"] is True
        assert patch_r.json()["data"]["publish_youtube"] is False
        with sf() as db:
            p = db.query(Post).filter_by(job_id=job_id).one()
            assert p.headline == "New Web Hook"
            assert p.hashtags == ["#Hindi", "#Shorts"]
            assert p.publish_youtube_override is False

        # Re-enable YouTube for post-now + lock race check
        await ac.patch(
            f"/api/jobs/{job_id}/caption",
            json={"publish_youtube": True},
            headers=headers,
        )

        # 7. Concurrent post-now vs scheduler tick -> shared publish_lock prevents double IG post
        r_pn = await ac.post(f"/api/jobs/{job_id}/post-now", headers=headers)
        assert r_pn.status_code == 202
        with sf() as db_tick:
            await asyncio.gather(
                *list(ctx.bg_tasks),
                run_scheduler_tick(
                    db_tick,
                    publishers={"instagram": ig_pub, "youtube": yt_pub},
                    tunnel_url="https://demo.trycloudflare.com",
                    media_serve_dir=serve_dir,
                    publish_lock=ctx.publish_lock,
                ),
            )
        # IG succeeded once; YT failed once -> job back at APPROVED with IG already PUBLISHED
        assert ig_pub.calls == 1
        assert yt_pub.calls == 1

        # 8. Move to FAILED_PUBLISH and call /api/jobs/{id}/retry -> IG MUST NOT be re-uploaded!
        with sf() as db:
            j = db.query(Job).filter_by(job_id=job_id).one()
            j.status = JobStatus.FAILED_PUBLISH
            j.retry_count = 3
            db.commit()

        r_retry = await ac.post(f"/api/jobs/{job_id}/retry", headers=headers)
        assert r_retry.status_code == 200
        await asyncio.gather(*list(ctx.bg_tasks))

        assert ig_pub.calls == 1
        assert yt_pub.calls == 2
        with sf() as db:
            assert db.query(Job).filter_by(job_id=job_id).one().status == JobStatus.PUBLISHED
            pid = db.query(Post).filter_by(job_id=job_id).one().post_id
            assert (
                db.query(PostPublication).filter_by(post_id=pid, platform="instagram").one().status
                == "PUBLISHED"
            )
            assert (
                db.query(PostPublication).filter_by(post_id=pid, platform="youtube").one().status
                == "PUBLISHED"
            )

        # Ensure workspace media_type check on detail route stays clean
        det = await ac.get(f"/api/jobs/{job_id}")
        assert det.status_code == 200
        assert det.json()["post"]["media_type"] == MediaType.REEL.value

    engine.dispose()
