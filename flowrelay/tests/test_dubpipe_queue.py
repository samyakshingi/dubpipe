"""Offline integration tests for Semaphore(1) GPU queue, auto-resume, recovery, and feedback."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import Brand, DubRun, Job, JobStatus, MediaType, Post
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue

FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_dubpipe_cli.py"


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, sleep_sec: str = "0"):
    ws_dir = tmp_path / "ws"
    out_dir = tmp_path / "out"
    serve_dir = tmp_path / "media_out"
    log_file = tmp_path / "calls.jsonl"
    state_file = tmp_path / "state.json"
    monkeypatch.setenv("FAKE_DUBPIPE_WS_DIR", str(ws_dir))
    monkeypatch.setenv("FAKE_DUBPIPE_OUT_DIR", str(out_dir))
    monkeypatch.setenv("FAKE_DUBPIPE_LOG_FILE", str(log_file))
    monkeypatch.setenv("FAKE_DUBPIPE_STATE_FILE", str(state_file))
    monkeypatch.setenv("FAKE_DUBPIPE_MODE", mode)
    monkeypatch.setenv("FAKE_DUBPIPE_SLEEP_SEC", sleep_sec)
    engine = create_sqlite_engine(tmp_path / "queue.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    client = DubPipeClient([sys.executable, str(FAKE_CLI)], cwd=tmp_path, timeout_sec=15)
    return engine, sf, client, ws_dir, out_dir, serve_dir, log_file


def _seed_job(sf, raw_path: Path, *, status: JobStatus = JobStatus.QUEUED, dp_id: str) -> int:
    with sf() as db:
        brand = db.query(Brand).filter_by(brand_name="default_hinglish").one()
        job = Job(brand_id=brand.brand_id, source_platform="telegram_channel", status=status)
        db.add(job)
        db.flush()
        db.add(
            Post(
                job_id=job.job_id,
                brand_id=brand.brand_id,
                media_type=MediaType.REEL,
                asset_paths=[str(raw_path)],
            )
        )
        db.add(
            DubRun(
                job_id=job.job_id,
                dubpipe_job_id=dp_id,
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
            )
        )
        db.commit()
        return int(job.job_id)


def _read_logs(log_file: Path) -> list[dict]:
    if not log_file.is_file():
        return []
    return [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln]


@pytest.mark.asyncio
async def test_gpu_semaphore_serializes_jobs_and_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, sf, client, ws_dir, _out_dir, serve_dir, log_file = _setup_env(
        tmp_path, monkeypatch, mode="ok", sleep_sec="0.25"
    )
    raw1 = tmp_path / "r1.mp4"
    raw2 = tmp_path / "r2.mp4"
    raw1.write_bytes(b"raw1")
    raw2.write_bytes(b"raw2")
    j1 = _seed_job(sf, raw1, dp_id="fr_1_hi")
    j2 = _seed_job(sf, raw2, dp_id="fr_2_hi")

    ready: list[int] = []

    async def _on_ready(jid: int) -> None:
        ready.append(jid)

    q = DubPipeWorkerQueue(
        sf,
        client,
        on_review_ready=_on_ready,
        max_concurrent_jobs=1,
        workspaces_dir=ws_dir,
        media_serve_dir=serve_dir,
    )
    q.start()
    try:
        assert await q.enqueue_job(j1) is True
        assert await q.enqueue_job(j1) is False  # dedup in-flight
        assert await q.enqueue_job(j2) is True
        await q.join()
    finally:
        await q.stop()

    assert ready == [j1, j2]
    logs = [r for r in _read_logs(log_file) if r["cmd"] == "run"]
    assert len(logs) == 2
    assert logs[1]["start_ts"] >= logs[0]["end_ts"] - 0.02

    with sf() as db:
        job1 = db.query(Job).filter_by(job_id=j1).one()
        post1 = db.query(Post).filter_by(job_id=j1).one()
        dub1 = db.query(DubRun).filter_by(job_id=j1).one()
        assert job1.status == JobStatus.IN_REVIEW
        assert job1.ai_virality_score == 87
        assert job1.ai_confidence_score == 94
        assert post1.headline == "Fake Viral Hook"
        assert post1.hashtags == ["#HinglishReels", "#StoryTime"]
        assert dub1.qc_passed is True
        assert (serve_dir / dub1.staged_media_filename).is_file()

    engine.dispose()


@pytest.mark.asyncio
async def test_pause_dub_and_pause_caption_auto_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case 1: Paused during dubbing -> poller calls resume -> IN_REVIEW
    t0 = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    now_ref = [t0]
    retry_iso = (t0 + timedelta(minutes=10)).isoformat()
    monkeypatch.setenv("FAKE_RETRY_AT", retry_iso)

    engine, sf, client, ws_dir, _out_dir, serve_dir, log_file = _setup_env(
        tmp_path, monkeypatch, mode="pause_dub_once"
    )
    raw = tmp_path / "p1.mp4"
    raw.write_bytes(b"p1")
    j1 = _seed_job(sf, raw, dp_id="fr_p1_hi")
    notified: list[str] = []

    async def _notify(msg: str) -> None:
        notified.append(msg)

    q = DubPipeWorkerQueue(
        sf,
        client,
        on_status_notify=_notify,
        workspaces_dir=ws_dir,
        media_serve_dir=serve_dir,
        clock=lambda: now_ref[0],
    )
    q.start()
    try:
        await q.enqueue_job(j1)
        await q.join()
        with sf() as db:
            job = db.query(Job).filter_by(job_id=j1).one()
            dub = db.query(DubRun).filter_by(job_id=j1).one()
            assert job.status == JobStatus.DUB_PAUSED_NO_KEYS
            assert dub.pause_stage == "dub"
        assert any("paused" in m.lower() for m in notified)

        # Not due yet -> 0 re-enqueued
        assert await q.poll_paused_dub_jobs() == 0

        # Advance past retry time -> resumes cleanly
        now_ref[0] = t0 + timedelta(minutes=15)
        assert await q.poll_paused_dub_jobs() == 1
        await q.join()
        with sf() as db:
            assert db.query(Job).filter_by(job_id=j1).one().status == JobStatus.IN_REVIEW

        # Case 2: Paused during caption -> poller calls ONLY caption (0 extra resume calls!)
        monkeypatch.setenv("FAKE_DUBPIPE_MODE", "pause_caption_once")
        raw2 = tmp_path / "p2.mp4"
        raw2.write_bytes(b"p2")
        j2 = _seed_job(sf, raw2, dp_id="fr_p2_hi")
        await q.enqueue_job(j2)
        await q.join()

        with sf() as db:
            assert db.query(Job).filter_by(job_id=j2).one().status == JobStatus.DUB_PAUSED_NO_KEYS
            assert db.query(DubRun).filter_by(job_id=j2).one().pause_stage == "caption"

        resumes_before = len([r for r in _read_logs(log_file) if r["cmd"] == "resume"])
        now_ref[0] = t0 + timedelta(minutes=30)
        assert await q.poll_paused_dub_jobs() == 1
        await q.join()
        resumes_after = len([r for r in _read_logs(log_file) if r["cmd"] == "resume"])
        assert resumes_after == resumes_before
        with sf() as db:
            assert db.query(Job).filter_by(job_id=j2).one().status == JobStatus.IN_REVIEW
    finally:
        await q.stop()

    engine.dispose()


@pytest.mark.asyncio
async def test_startup_recovery_and_feedback_edit_preserves_caption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, sf, client, ws_dir, _out_dir, serve_dir, log_file = _setup_env(
        tmp_path, monkeypatch, mode="ok"
    )
    raw_dub = tmp_path / "dub.mp4"
    raw_q = tmp_path / "q.mp4"
    raw_dub.write_bytes(b"dub")
    raw_q.write_bytes(b"q")

    # Seed interrupted DUBBING job (with existing manifest -> resume) and QUEUED job (no manifest -> run)
    (ws_dir / "fr_rec1_hi").mkdir(parents=True)
    (ws_dir / "fr_rec1_hi" / "manifest.json").write_text("{}", encoding="utf-8")
    j_dub = _seed_job(sf, raw_dub, status=JobStatus.DUBBING, dp_id="fr_rec1_hi")
    j_q = _seed_job(sf, raw_q, status=JobStatus.QUEUED, dp_id="fr_rec2_hi")

    ready: list[int] = []

    async def _on_ready(jid: int) -> None:
        ready.append(jid)

    q = DubPipeWorkerQueue(
        sf,
        client,
        on_review_ready=_on_ready,
        workspaces_dir=ws_dir,
        media_serve_dir=serve_dir,
    )
    q.start()
    try:
        recovered = await q.recover_pending_jobs()
        assert recovered == 2
        await q.join()
        assert set(ready) == {j_dub, j_q}
        cmds = {(r["job_id"], r["cmd"]) for r in _read_logs(log_file)}
        assert ("fr_rec1_hi", "resume") in cmds
        assert ("fr_rec2_hi", "run") in cmds

        # Lock a custom user caption, then run enqueue_feedback_edit -> caption MUST stay intact
        with sf() as db:
            post = db.query(Post).filter_by(job_id=j_q).one()
            post.cjp_caption = "My manually edited caption!"
            db.commit()

        ok, summary = await q.enqueue_feedback_edit(j_q, "switch to Orus and shorten line 2")
        assert ok is True
        assert "Orus" in summary
        await q.join()
        with sf() as db:
            post = db.query(Post).filter_by(job_id=j_q).one()
            dub = db.query(DubRun).filter_by(job_id=j_q).one()
            assert post.cjp_caption == "My manually edited caption!"
            assert dub.voice_used == "gemini_preset_fenrir"  # refreshed from inspect JSON
    finally:
        await q.stop()

    engine.dispose()
