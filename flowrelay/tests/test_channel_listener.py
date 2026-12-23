"""Offline tests for Telethon drop-channel listener, directives, dedup, and watchdog protection."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import DubRun, Job, JobStatus, MediaType, Post
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.ingestion.channel_listener import (
    extract_video_attachment,
    ingest_channel_message,
    parse_chat_id,
    parse_drop_directives,
)
from flowrelay.scheduler.watchdog import PROTECTED_STATUSES, run_auto_expirer, run_garbage_collector
from flowrelay.utils.hashing import get_ffmpeg_binary


class _FakeQueue:
    def __init__(self) -> None:
        self.enqueued: list[int] = []

    async def enqueue_job(self, job_id: int, **_kwargs) -> bool:
        self.enqueued.append(job_id)
        return True


def _make_sample_mp4(out_mp4: Path, *, color: str = "blue") -> None:
    cmd = [
        get_ffmpeg_binary(),
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=128x128:d=2.0:r=10",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=128x128:d=0.5:r=10",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_parse_chat_id_and_drop_directives() -> None:
    assert parse_chat_id("-1001234567890") == -1001234567890
    assert parse_chat_id("@my_private_drop") == "my_private_drop"
    with pytest.raises(ValueError):
        parse_chat_id("   ")

    d = parse_drop_directives(
        "lang: mr\nvoice: Orus\nstyle: conversational\nconfig: ../../secret.yaml"
    )
    assert d.lang == "mr"
    assert d.voice == "Orus"
    assert d.style == "conversational"
    assert d.config_path is None  # path traversal rejected!

    d_ok = parse_drop_directives("config: compare_speechify.yaml")
    assert d_ok.config_path == "configs/compare_speechify.yaml"


def test_extract_video_attachment_accepts_video_and_document_only() -> None:
    msg_vid = SimpleNamespace(video=SimpleNamespace(), document=None)
    assert extract_video_attachment(msg_vid) == (True, ".mp4")

    msg_doc_mp4 = SimpleNamespace(
        video=None,
        document=SimpleNamespace(
            mime_type="application/octet-stream",
            attributes=[SimpleNamespace(file_name="LosslessReel.MOV")],
        ),
    )
    assert extract_video_attachment(msg_doc_mp4) == (True, ".mov")

    msg_photo = SimpleNamespace(video=None, document=None, photo=object())
    assert extract_video_attachment(msg_photo) == (False, "")

    msg_pdf = SimpleNamespace(
        video=None,
        document=SimpleNamespace(
            mime_type="application/pdf",
            attributes=[SimpleNamespace(file_name="notes.pdf")],
        ),
    )
    assert extract_video_attachment(msg_pdf) == (False, "")


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg CLI required")
async def test_ingest_channel_message_and_duplicate_skip(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "ingest.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    dl_dir = tmp_path / "downloads"
    src_mp4 = tmp_path / "sample.mp4"
    _make_sample_mp4(src_mp4)

    async def _fake_download(file: str) -> str:
        shutil.copy2(src_mp4, file)
        return file

    msg1 = SimpleNamespace(
        id=101,
        chat_id=-100999888,
        video=None,
        document=SimpleNamespace(
            mime_type="video/mp4",
            attributes=[SimpleNamespace(file_name="reel.mp4")],
        ),
        message="lang: mr\nvoice: Orus",
        download_media=_fake_download,
    )
    q = _FakeQueue()
    notes: list[str] = []

    async def _notify(txt: str) -> None:
        notes.append(txt)

    jid1 = await ingest_channel_message(msg1, sf, q, notify_cb=_notify, downloads_dir=dl_dir)
    assert jid1 is not None
    assert q.enqueued == [jid1]
    assert len(list(dl_dir.glob("*.mp4"))) == 1

    with sf() as db:
        dub = db.query(DubRun).filter_by(job_id=jid1).one()
        job = db.query(Job).filter_by(job_id=jid1).one()
        assert job.status == JobStatus.QUEUED
        assert dub.target_lang == "mr"
        assert job.raw_content["directives"]["voice"] == "Orus"

    # Re-drop exact same video -> duplicate deleted, 0 extra queue items
    msg2 = SimpleNamespace(
        id=102,
        chat_id=-100999888,
        video=SimpleNamespace(),
        document=None,
        message="",
        download_media=_fake_download,
    )
    jid2 = await ingest_channel_message(msg2, sf, q, notify_cb=_notify, downloads_dir=dl_dir)
    assert jid2 is None
    assert q.enqueued == [jid1]
    assert len(list(dl_dir.glob("*.mp4"))) == 1
    assert any("Duplicate" in n for n in notes)

    engine.dispose()


def test_watchdog_protects_queued_dubbing_and_paused(tmp_path: Path) -> None:
    assert {JobStatus.QUEUED, JobStatus.DUBBING, JobStatus.DUB_PAUSED_NO_KEYS} <= PROTECTED_STATUSES

    dl_dir = tmp_path / "dl"
    serve_dir = tmp_path / "serve"
    dl_dir.mkdir()
    serve_dir.mkdir()
    engine = create_sqlite_engine(tmp_path / "wd.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    old_ts = datetime.now(timezone.utc) - timedelta(hours=48)

    with sf() as db:
        f = dl_dir / "queued.mp4"
        f.write_bytes(b"keep")
        j = Job(source_platform="telegram_channel", status=JobStatus.QUEUED, created_at=old_ts, updated_at=old_ts)
        db.add(j)
        db.flush()
        db.add(Post(job_id=j.job_id, media_type=MediaType.REEL, asset_paths=[str(f)]))
        db.commit()

        assert run_auto_expirer(db, downloads_dir=dl_dir, media_serve_dir=serve_dir) == 0
        assert run_garbage_collector(db, downloads_dir=dl_dir, media_serve_dir=serve_dir) == 0
        assert f.is_file()

    engine.dispose()
