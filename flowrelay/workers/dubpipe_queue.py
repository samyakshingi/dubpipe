"""Single-slot GPU queue orchestrating DubPipe runs, quota auto-resume, recovery, and edits."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session, sessionmaker

from flowrelay.config.settings import IST_TIMEZONE, REPO_ROOT, settings
from flowrelay.database.models import Brand, DubRun, Job, JobStatus, Post, ReviewStatus
from flowrelay.publishers.cloudflare_bridge import stage_media_file
from flowrelay.utils.logging_setup import setup_logger
from flowrelay.workers.dubpipe_client import DubPipeClient

logger = setup_logger("DubPipeQueue")

QueueAction = Literal["run", "resume", "caption_only", "feedback", "redub"]

_CAPTION_FALLBACK = "[Caption generation failed — tap Edit Caption]"


@dataclass(frozen=True)
class QueueTask:
    """Work item dispatched through the Semaphore-guarded DubPipe worker queue."""

    job_id: int
    action: QueueAction = "run"
    note: str | None = None
    voice: str | None = None
    config_path: Path | None = None
    force_stage: str | None = None


def _parse_iso_utc(raw: str | None, fallback: datetime) -> datetime:
    if not raw or not str(raw).strip():
        return fallback
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_config_path(raw: str | None) -> Path:
    if not raw:
        return settings.DUBPIPE_CONFIG_DEFAULT
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    return (REPO_ROOT / p).resolve()


def _format_ist_time(dt_utc: datetime) -> str:
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(IST_TIMEZONE).strftime("%d-%b %H:%M IST")


def _to_pct_score(raw: object, *, scale_from_ten: bool = False) -> int | None:
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if scale_from_ten and val <= 10.0:
        return max(0, min(100, int(round(val * 10.0))))
    if not scale_from_ten and val <= 1.0:
        return max(0, min(100, int(round(val * 100.0))))
    return max(0, min(100, int(round(val))))


class DubPipeWorkerQueue:
    """Async background queue keeping DubPipe execution strictly GPU-serialized."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        client: DubPipeClient | None = None,
        *,
        on_review_ready: Callable[[int], Awaitable[None]] | None = None,
        on_status_notify: Callable[[str], Awaitable[None]] | None = None,
        on_state_change: Callable[[str, dict[str, object]], Awaitable[None]] | None = None,
        max_concurrent_jobs: int | None = None,
        workspaces_dir: Path | None = None,
        media_serve_dir: Path | None = None,
        fallback_retry_minutes: int | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.client = client or DubPipeClient()
        self.on_review_ready = on_review_ready
        self.on_status_notify = on_status_notify
        self.on_state_change = on_state_change
        self.max_concurrent_jobs = max(
            1,
            int(max_concurrent_jobs)
            if max_concurrent_jobs is not None
            else settings.DUBPIPE_MAX_CONCURRENT_JOBS,
        )
        self.workspaces_dir = (workspaces_dir or (REPO_ROOT / "workspaces")).resolve()
        self.media_serve_dir = (media_serve_dir or settings.MEDIA_SERVE_DIR).resolve()
        self.fallback_retry_minutes = max(
            1,
            int(fallback_retry_minutes)
            if fallback_retry_minutes is not None
            else settings.DUB_PAUSE_FALLBACK_RETRY_MINUTES,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._gpu_semaphore = asyncio.Semaphore(self.max_concurrent_jobs)
        self._queue: asyncio.Queue[QueueTask] = asyncio.Queue()
        self._inflight_job_ids: set[int] = set()
        self._worker_tasks: list[asyncio.Task[None]] = []

    def _now(self) -> datetime:
        now = self._clock()
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    async def _notify(self, message: str) -> None:
        if self.on_status_notify is None:
            return
        try:
            await self.on_status_notify(message)
        except Exception as exc:
            logger.warning("Status notification callback failed: %s", exc)

    async def _emit_state(self, event_type: str, payload: dict[str, object]) -> None:
        if self.on_state_change is None:
            return
        try:
            await self.on_state_change(event_type, payload)
        except Exception as exc:
            logger.warning("State-change callback failed (%s): %s", event_type, exc)

    def get_queue_snapshot(self) -> dict[str, object]:
        """Return live in-flight IDs, queued count, and concurrency slot cap."""
        return {
            "inflight_job_ids": sorted(self._inflight_job_ids),
            "queued_count": self._queue.qsize(),
            "max_concurrent": self.max_concurrent_jobs,
        }

    def start(self, num_workers: int | None = None) -> None:
        """Spawn background worker coroutine(s) consuming the asyncio queue."""
        if self._worker_tasks:
            return
        count = max(1, int(num_workers or self.max_concurrent_jobs))
        for idx in range(count):
            self._worker_tasks.append(
                asyncio.create_task(self._worker_loop(), name=f"dubpipe-worker-{idx}")
            )

    async def stop(self) -> None:
        """Gracefully cancel worker coroutine(s)."""
        tasks = list(self._worker_tasks)
        self._worker_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def join(self) -> None:
        """Wait until all currently queued tasks finish executing."""
        await self._queue.join()

    async def enqueue_job(
        self,
        job_id: int,
        *,
        action: QueueAction = "run",
        voice: str | None = None,
        config_path: Path | None = None,
        force_stage: str | None = None,
        note: str | None = None,
    ) -> bool:
        """Enqueue `job_id` if not already in-flight; returns False if deduplicated."""
        if job_id in self._inflight_job_ids:
            logger.info("Job #%d already in-flight; skipping duplicate enqueue.", job_id)
            return False
        self._inflight_job_ids.add(job_id)
        await self._queue.put(
            QueueTask(
                job_id=job_id,
                action=action,
                voice=voice,
                config_path=config_path,
                force_stage=force_stage,
                note=note,
            )
        )
        await self._emit_state(
            "queue_changed",
            {"job_id": job_id, "action": action, "event": "enqueued", **self.get_queue_snapshot()},
        )
        return True

    async def _worker_loop(self) -> None:
        while True:
            task = await self._queue.get()
            try:
                await self._process_task(task)
            except Exception as exc:
                logger.exception("Unhandled worker error for Job #%d: %s", task.job_id, exc)
            finally:
                self._inflight_job_ids.discard(task.job_id)
                self._queue.task_done()
                await self._emit_state(
                    "queue_changed",
                    {"job_id": task.job_id, "event": "finished", **self.get_queue_snapshot()},
                )

    def _fallback_retry_dt(self) -> datetime:
        return self._now() + timedelta(minutes=self.fallback_retry_minutes)

    def _mark_paused(
        self,
        job_id: int,
        *,
        pause_stage: Literal["dub", "caption"],
        retry_at: datetime,
        detail: str,
    ) -> None:
        with self.session_factory() as db:
            job = db.query(Job).filter_by(job_id=job_id).first()
            dub_run = (
                db.query(DubRun)
                .filter_by(job_id=job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            if job is not None:
                job.status = JobStatus.DUB_PAUSED_NO_KEYS
                job.error_log = detail[:1000]
                job.updated_at = self._now()
            if dub_run is not None:
                dub_run.pause_stage = pause_stage
                dub_run.pause_retry_at = retry_at
                dub_run.error_log = detail[:1000]
                dub_run.updated_at = self._now()
            db.commit()

    def _mark_failed(self, job_id: int, error_text: str) -> None:
        with self.session_factory() as db:
            job = db.query(Job).filter_by(job_id=job_id).first()
            dub_run = (
                db.query(DubRun)
                .filter_by(job_id=job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            if job is not None:
                job.status = JobStatus.FAILED_DUB
                job.error_log = error_text[:2000]
                job.updated_at = self._now()
            if dub_run is not None:
                dub_run.error_log = error_text[:2000]
                dub_run.updated_at = self._now()
            db.commit()

    async def _process_task(self, task: QueueTask) -> None:
        async with self._gpu_semaphore:
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=task.job_id).first()
                if job is None or not job.posts:
                    logger.error("Job #%d missing Job/Post record; dropping task.", task.job_id)
                    return
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=task.job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                if dub_run is None:
                    logger.error("Job #%d missing DubRun record; dropping task.", task.job_id)
                    return
                post = job.posts[0]
                brand = db.query(Brand).filter_by(brand_id=job.brand_id).first()

                dubpipe_job_id = dub_run.dubpipe_job_id
                target_lang = dub_run.target_lang
                cfg_path = task.config_path or _resolve_config_path(dub_run.dub_config)
                directives = (
                    (job.raw_content or {}).get("directives", {})
                    if isinstance(job.raw_content, dict)
                    else {}
                )
                dub_style = str(
                    directives.get("style")
                    or (brand.dub_style if brand else None)
                    or settings.DUBPIPE_DEFAULT_STYLE
                )
                run_voice = (
                    task.voice
                    or directives.get("voice")
                    or (brand.dub_voice if brand else None)
                    or "auto"
                )
                brand_tone = brand.tone_prompt if brand else None
                asset_list = list(post.asset_paths or [])
                raw_video_path = (
                    Path(asset_list[-1]) if len(asset_list) >= 2 else Path(asset_list[0])
                ) if asset_list else None
                existing_caption = (post.cjp_caption or "").strip()

                if task.action != "caption_only":
                    job.status = JobStatus.DUBBING
                    job.updated_at = self._now()
                    dub_run.dub_config = str(cfg_path)
                    db.commit()
                    await self._emit_state(
                        "job_updated",
                        {"job_id": task.job_id, "status": JobStatus.DUBBING.value},
                    )

            # Stage A: Dubbing subprocess (run / resume / redub / feedback)
            if task.action != "caption_only":
                manifest_path = self.workspaces_dir / dubpipe_job_id / "manifest.json"
                if task.action == "run" and not manifest_path.is_file():
                    if raw_video_path is None:
                        self._mark_failed(task.job_id, "Missing raw input video path.")
                        return
                    res = await self.client.run_dub(
                        input_video=raw_video_path,
                        dubpipe_job_id=dubpipe_job_id,
                        config_path=cfg_path,
                        target_lang=target_lang,
                        style=dub_style,
                        voice=run_voice,
                    )
                else:
                    res = await self.client.resume_dub(
                        dubpipe_job_id=dubpipe_job_id,
                        config_path=cfg_path,
                        voice=task.voice,
                        force_stage=task.force_stage,
                    )

                if res.status == "paused_no_keys":
                    insp_pause = await self.client.inspect_job(dubpipe_job_id, cfg_path)
                    pause_state = (
                        (insp_pause.parsed_json or {}).get("pause_state")
                        if insp_pause.parsed_json
                        else None
                    )
                    next_iso = (
                        pause_state.get("next_retry_at") if isinstance(pause_state, dict) else None
                    )
                    retry_dt = _parse_iso_utc(next_iso, self._fallback_retry_dt())
                    self._mark_paused(
                        task.job_id,
                        pause_stage="dub",
                        retry_at=retry_dt,
                        detail=res.stderr_tail or "Paused on API quota (exit 75).",
                    )
                    await self._emit_state(
                        "job_updated",
                        {"job_id": task.job_id, "status": JobStatus.DUB_PAUSED_NO_KEYS.value, "pause_stage": "dub"},
                    )
                    await self._emit_state("keys_changed", {"job_id": task.job_id, "reason": "paused_dub"})
                    await self._notify(
                        f"⏸️ Job #{task.job_id} paused (API quota reached). "
                        f"Auto-resuming at {_format_ist_time(retry_dt)}."
                    )
                    return

                if res.status == "error":
                    self._mark_failed(
                        task.job_id,
                        res.stderr_tail or f"dubpipe exited {res.returncode}",
                    )
                    await self._emit_state(
                        "job_updated",
                        {"job_id": task.job_id, "status": JobStatus.FAILED_DUB.value},
                    )
                    await self._notify(
                        f"❌ Job #{task.job_id} dubbing failed. "
                        f"Check logs / inspect {dubpipe_job_id}."
                    )
                    return

            # Stage B: Inspect & Stage Lossless Output MP4
            insp = await self.client.inspect_job(dubpipe_job_id, cfg_path)
            if insp.status != "ok" or not insp.parsed_json:
                self._mark_failed(
                    task.job_id,
                    insp.stderr_tail or f"dubpipe inspect failed (exit {insp.returncode})",
                )
                await self._notify(f"❌ Job #{task.job_id} inspect failed ({dubpipe_job_id}).")
                return

            meta = insp.parsed_json
            out_video_raw = str(meta.get("output_video") or "").strip()
            out_video_path = Path(out_video_raw)
            if not out_video_raw or not out_video_path.is_file():
                self._mark_failed(
                    task.job_id,
                    f"Output MP4 missing after dubbing: {out_video_raw!r}",
                )
                await self._notify(f"❌ Job #{task.job_id} output MP4 not found.")
                return

            staged_name = f"job{task.job_id}_{dubpipe_job_id}.mp4"
            staged_path = stage_media_file(
                out_video_path,
                staged_name,
                media_serve_dir=self.media_serve_dir,
            )

            models_map = meta.get("models_used") or {}
            models_summary = (
                ", ".join(f"{k}={v}" for k, v in models_map.items())
                if isinstance(models_map, dict)
                else str(models_map)
            )[:255]
            qc_summary = {
                "qc_passed": meta.get("qc_passed"),
                "qc_warning_count": meta.get("qc_warning_count", 0),
                "qc_warnings": list(meta.get("qc_warnings") or []),
            }

            with self.session_factory() as db:
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=task.job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                post = db.query(Post).filter_by(job_id=task.job_id).first()
                if dub_run is not None:
                    dub_run.output_mp4_path = str(out_video_path)
                    dub_run.staged_media_filename = staged_name
                    dub_run.voice_used = meta.get("voice_used")
                    dub_run.genre_archetype = meta.get("genre_archetype")
                    dub_run.qc_passed = meta.get("qc_passed")
                    dub_run.qc_summary_json = qc_summary
                    dub_run.models_used = models_summary or None
                    dub_run.pause_retry_at = None
                    dub_run.pause_stage = None
                    dub_run.error_log = None
                    dub_run.updated_at = self._now()
                if post is not None:
                    new_assets = [str(staged_path)]
                    if raw_video_path is not None and str(raw_video_path) != str(staged_path):
                        new_assets.append(str(raw_video_path))
                    post.asset_paths = new_assets
                db.commit()

            # Stage C: Shared-rotator Hinglish IG caption
            skip_caption = (
                task.action == "feedback"
                and bool(existing_caption)
                and not existing_caption.startswith("[Caption generation failed")
            )
            if not skip_caption:
                cap = await self.client.generate_caption(dubpipe_job_id, brand_tone, cfg_path)
                if cap.status == "paused_no_keys":
                    next_iso = (
                        (cap.parsed_json or {}).get("next_retry_at")
                        if isinstance(cap.parsed_json, dict)
                        else None
                    )
                    retry_dt = _parse_iso_utc(next_iso, self._fallback_retry_dt())
                    self._mark_paused(
                        task.job_id,
                        pause_stage="caption",
                        retry_at=retry_dt,
                        detail=str((cap.parsed_json or {}).get("reason") or cap.stderr_tail),
                    )
                    await self._emit_state(
                        "job_updated",
                        {"job_id": task.job_id, "status": JobStatus.DUB_PAUSED_NO_KEYS.value, "pause_stage": "caption"},
                    )
                    await self._emit_state("keys_changed", {"job_id": task.job_id, "reason": "paused_caption"})
                    await self._notify(
                        f"⏸️ Job #{task.job_id} dubbing finished, caption paused on API quota — "
                        f"auto-resuming at {_format_ist_time(retry_dt)}."
                    )
                    return

                with self.session_factory() as db:
                    job = db.query(Job).filter_by(job_id=task.job_id).first()
                    post = db.query(Post).filter_by(job_id=task.job_id).first()
                    dub_run = (
                        db.query(DubRun)
                        .filter_by(job_id=task.job_id)
                        .order_by(DubRun.dub_run_id.desc())
                        .first()
                    )
                    if cap.status == "ok" and cap.parsed_json and post is not None:
                        post.headline = str(cap.parsed_json.get("headline") or "").strip() or None
                        post.cjp_caption = str(cap.parsed_json.get("caption") or "").strip()
                        post.hashtags = list(cap.parsed_json.get("hashtags") or [])
                        if job is not None:
                            job.ai_virality_score = _to_pct_score(
                                cap.parsed_json.get("virality_score"), scale_from_ten=True
                            )
                            job.ai_confidence_score = _to_pct_score(
                                cap.parsed_json.get("confidence_score"), scale_from_ten=False
                            )
                    else:
                        if post is not None and not (post.cjp_caption or "").strip():
                            post.cjp_caption = _CAPTION_FALLBACK
                        if dub_run is not None:
                            dub_run.error_log = (
                                cap.stderr_tail or f"caption exited {cap.returncode}"
                            )[:1000]
                    db.commit()

            # Stage D: Transition to IN_REVIEW & hand off
            with self.session_factory() as db:
                job = db.query(Job).filter_by(job_id=task.job_id).first()
                post = db.query(Post).filter_by(job_id=task.job_id).first()
                if job is not None:
                    job.status = JobStatus.IN_REVIEW
                    job.updated_at = self._now()
                if post is not None:
                    post.review_status = ReviewStatus.PENDING
                db.commit()

            await self._emit_state(
                "job_updated",
                {"job_id": task.job_id, "status": JobStatus.IN_REVIEW.value},
            )
            if self.on_review_ready is not None:
                await self.on_review_ready(task.job_id)
            else:
                await self._notify(
                    f"✅ Job #{task.job_id} ({dubpipe_job_id}) is ready for review! "
                    f"Staged: {staged_name}"
                )

    async def enqueue_feedback_edit(self, job_id: int, note: str) -> tuple[bool, str]:
        """Apply direct/NL feedback via DubPipe CLI and enqueue a fast incremental resume."""
        with self.session_factory() as db:
            dub_run = (
                db.query(DubRun)
                .filter_by(job_id=job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            if dub_run is None:
                return False, f"No DubRun found for Job #{job_id}."
            dubpipe_job_id = dub_run.dubpipe_job_id
            cfg_path = _resolve_config_path(dub_run.dub_config)

        fb = await self.client.apply_feedback(dubpipe_job_id, note, cfg_path)
        if fb.status == "paused_no_keys":
            msg = f"⏸️ Feedback for Job #{job_id} paused on API quota; retry shortly."
            await self._notify(msg)
            return False, msg
        if fb.status == "error":
            err = (
                str((fb.parsed_json or {}).get("error") or "")
                or fb.stderr_tail
                or f"apply-feedback exited {fb.returncode}"
            )
            return False, err

        parsed = fb.parsed_json or {}
        summary = str(parsed.get("change_summary") or "Applied edits.")
        voice_override = parsed.get("voice_override")
        if voice_override:
            with self.session_factory() as db:
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                if dub_run is not None:
                    dub_run.voice_used = str(voice_override)
                    dub_run.updated_at = self._now()
                    db.commit()

        await self.enqueue_job(job_id, action="feedback", config_path=cfg_path)
        return True, summary

    async def enqueue_redub(
        self,
        job_id: int,
        *,
        config_path: Path | None = None,
        voice: str | None = None,
        force_stage: str = "synthesize",
    ) -> bool:
        """Queue a targeted re-dub (e.g., new voice or config) under the single GPU lock."""
        return await self.enqueue_job(
            job_id,
            action="redub",
            config_path=config_path,
            voice=voice,
            force_stage=force_stage,
        )

    async def poll_paused_dub_jobs(self) -> int:
        """Re-enqueue quota-paused jobs whose retry window has arrived."""
        now = self._now()
        to_resume: list[tuple[int, QueueAction]] = []
        with self.session_factory() as db:
            rows = (
                db.query(Job, DubRun)
                .join(DubRun, DubRun.job_id == Job.job_id)
                .filter(Job.status == JobStatus.DUB_PAUSED_NO_KEYS)
                .all()
            )
            for job, dub_run in rows:
                if job.job_id in self._inflight_job_ids:
                    continue
                retry_at = dub_run.pause_retry_at
                if retry_at is not None:
                    cmp_dt = (
                        retry_at.replace(tzinfo=timezone.utc)
                        if retry_at.tzinfo is None
                        else retry_at.astimezone(timezone.utc)
                    )
                    if cmp_dt > now:
                        continue
                action: QueueAction = "caption_only" if dub_run.pause_stage == "caption" else "resume"
                to_resume.append((job.job_id, action))

        enqueued = 0
        for job_id, action in to_resume:
            if await self.enqueue_job(job_id, action=action):
                enqueued += 1
        return enqueued

    async def recover_pending_jobs(self) -> int:
        """Recover interrupted DUBBING/QUEUED jobs and any due paused jobs on startup."""
        recovered = 0
        with self.session_factory() as db:
            jobs = (
                db.query(Job)
                .filter(Job.status.in_([JobStatus.QUEUED, JobStatus.DUBBING]))
                .order_by(Job.created_at.asc())
                .all()
            )
            pending_pairs: list[tuple[int, str]] = []
            for job in jobs:
                dub_run = (
                    db.query(DubRun)
                    .filter_by(job_id=job.job_id)
                    .order_by(DubRun.dub_run_id.desc())
                    .first()
                )
                if dub_run is not None:
                    pending_pairs.append((job.job_id, dub_run.dubpipe_job_id))

        for job_id, dp_id in pending_pairs:
            manifest_exists = (self.workspaces_dir / dp_id / "manifest.json").is_file()
            action: QueueAction = "resume" if manifest_exists else "run"
            if await self.enqueue_job(job_id, action=action):
                recovered += 1

        recovered += await self.poll_paused_dub_jobs()
        return recovered
