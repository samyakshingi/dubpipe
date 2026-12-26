"""Jobs, MP4 upload/dedup, HTTP 206 streaming, edits, re-dub, caption & publish routes."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from flowrelay.api.auth import require_auth, require_csrf
from flowrelay.api.deps import AppContext, get_ctx
from flowrelay.api.media_stream import build_video_range_response
from flowrelay.api.routes.presets_routes import validate_dub_config_relpath
from flowrelay.api.schemas import (
    ApproveRequest,
    CaptionUpdateRequest,
    DelayRequest,
    FeedbackRequest,
    GenericActionResponse,
    RedubRequest,
)
from flowrelay.config.settings import IST_TIMEZONE, REPO_ROOT
from flowrelay.database.models import (
    Brand,
    DubRun,
    EditingSession,
    Job,
    JobStatus,
    MediaType,
    Post,
    PostPublication,
    ReviewStatus,
)
from flowrelay.scheduler.cron_engine import (
    get_cooldown_remaining_seconds,
    publish_job_now,
    run_scheduler_tick,
)
from flowrelay.utils.hashing import (
    VIDEO_EXTENSIONS,
    are_video_hashes_duplicate,
    compute_media_hashes,
)
from flowrelay.workers.dubpipe_client import redact_secrets

router = APIRouter(prefix="/api/jobs", tags=["jobs"], dependencies=[Depends(require_auth)])

_UPLOAD_CHUNK_BYTES = 1024 * 1024
_EXCLUDED_VOICE_RE = re.compile(r"\bvoice\s*[:=]\s*([a-z0-9_\-]+)", re.IGNORECASE)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_ist(dt_val: datetime | None) -> str:
    if dt_val is None:
        return "n/a"
    aware = dt_val.replace(tzinfo=timezone.utc) if dt_val.tzinfo is None else dt_val
    return aware.astimezone(IST_TIMEZONE).strftime("%d-%b %H:%M IST")


def _excluded_voices(catalog_path: Path) -> set[str]:
    if not catalog_path.is_file():
        return {"alec"}
    try:
        raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
        excluded_map = raw.get("excluded_voices") or {}
        out: set[str] = set()
        for names in excluded_map.values():
            for name in names or []:
                out.add(str(name).strip().lower())
        return out or {"alec"}
    except Exception:
        return {"alec"}


def _effective_targets(job: Job, post: Post | None) -> tuple[bool, bool]:
    brand = job.brand or (post.brand if post is not None else None)
    ig_ov = post.publish_instagram_override if post is not None else None
    yt_ov = post.publish_youtube_override if post is not None else None
    ig_on = (
        bool(ig_ov)
        if ig_ov is not None
        else (True if brand is None else bool(brand.publish_instagram))
    )
    yt_on = (
        bool(yt_ov)
        if yt_ov is not None
        else (True if brand is None else bool(brand.publish_youtube))
    )
    return ig_on, yt_on


def _serialize_job_summary(db: Session, job: Job) -> dict[str, Any]:
    post = job.posts[0] if job.posts else None
    dub = (
        db.query(DubRun)
        .filter_by(job_id=job.job_id)
        .order_by(DubRun.dub_run_id.desc())
        .first()
    )
    pubs = (
        db.query(PostPublication).filter_by(post_id=post.post_id).all()
        if post is not None
        else []
    )
    ig_eff, yt_eff = _effective_targets(job, post)
    return {
        "job_id": int(job.job_id),
        "brand_id": int(job.brand_id) if job.brand_id is not None else None,
        "source_platform": job.source_platform,
        "status": job.status.value,
        "retry_count": int(job.retry_count or 0),
        "error_log": redact_secrets(job.error_log)[:400] if job.error_log else None,
        "ai_virality_score": job.ai_virality_score,
        "ai_confidence_score": job.ai_confidence_score,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "headline": post.headline if post else None,
        "media_type": post.media_type.value if post else None,
        "target_publish_time": (
            post.target_publish_time.isoformat() if (post and post.target_publish_time) else None
        ),
        "publish_instagram": ig_eff,
        "publish_youtube": yt_eff,
        "dub_run": (
            {
                "dub_run_id": int(dub.dub_run_id),
                "dubpipe_job_id": dub.dubpipe_job_id,
                "target_lang": dub.target_lang,
                "voice_used": dub.voice_used,
                "genre_archetype": dub.genre_archetype,
                "qc_passed": dub.qc_passed,
                "pause_stage": dub.pause_stage,
                "pause_retry_at": dub.pause_retry_at.isoformat() if dub.pause_retry_at else None,
            }
            if dub
            else None
        ),
        "publications": [
            {
                "platform": p.platform,
                "status": p.status,
                "external_post_id": p.external_post_id,
                "external_permalink": p.external_permalink,
                "retry_count": int(p.retry_count or 0),
                "published_at": p.published_at.isoformat() if p.published_at else None,
            }
            for p in pubs
        ],
    }


def _resolve_video_path(
    ctx: AppContext,
    post: Post | None,
    dub: DubRun | None,
    kind: Literal["dubbed", "raw", "preview"],
) -> Path | None:
    serve_dir = ctx.media_serve_dir  # type: ignore[assignment]
    if kind == "preview":
        if post is not None:
            prev = serve_dir / "previews" / f"prev_{int(post.job_id)}.mp4"
            if prev.is_file():
                return prev
        kind = "dubbed"

    if kind == "dubbed":
        if dub is not None and dub.staged_media_filename:
            cand = serve_dir / Path(dub.staged_media_filename).name
            if cand.is_file():
                return cand
        if dub is not None and dub.output_mp4_path:
            cand = Path(dub.output_mp4_path)
            if cand.is_file():
                return cand
        if post is not None and post.asset_paths:
            cand = Path(str(post.asset_paths[0]))
            if cand.is_file():
                return cand
        return None

    # kind == "raw"
    if post is not None and post.asset_paths:
        raw_entry = post.asset_paths[-1] if len(post.asset_paths) >= 2 else post.asset_paths[0]
        cand = Path(str(raw_entry))
        if cand.is_file():
            return cand
    return None


async def _spawn_publish_job(ctx: AppContext, job_id: int) -> None:
    with ctx.session_factory() as db:
        try:
            await publish_job_now(
                db,
                job_id,
                None,
                ctx.tunnel_url or "",
                publishers=ctx.publishers,
                media_serve_dir=ctx.media_serve_dir,
                expected_statuses={JobStatus.PUBLISHING_NOW},
                publish_lock=ctx.publish_lock,
                on_publish_notify=ctx.notify,
                on_state_change=ctx.emit,
            )
        except Exception as exc:
            await ctx.emit(
                "job_updated",
                {"job_id": job_id, "error": redact_secrets(str(exc))[:300]},
            )


async def _spawn_queue_tick(ctx: AppContext) -> None:
    with ctx.session_factory() as db:
        try:
            await run_scheduler_tick(
                db,
                None,
                ctx.tunnel_url or "",
                publishers=ctx.publishers,
                media_serve_dir=ctx.media_serve_dir,
                publish_lock=ctx.publish_lock,
                on_publish_notify=ctx.notify,
                on_state_change=ctx.emit,
            )
        except Exception:
            pass


@router.get("")
async def list_jobs(
    status: str | None = None,
    brand_id: int | None = None,
    search: str | None = None,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    with ctx.session_factory() as db:
        status_counts = {st.value: db.query(Job).filter_by(status=st).count() for st in JobStatus}
        q = db.query(Job)
        if status and status.strip():
            norm_st = status.strip().upper()
            try:
                enum_st = JobStatus(norm_st)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid status: {status}") from exc
            q = q.filter(Job.status == enum_st)
        if brand_id is not None:
            q = q.filter(Job.brand_id == brand_id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            q = q.join(Post, Post.job_id == Job.job_id).filter(
                (Post.headline.ilike(term)) | (Post.cjp_caption.ilike(term))
            )
        total = q.count()
        jobs = q.order_by(Job.job_id.desc()).offset(offset).limit(limit).all()
        items = [_serialize_job_summary(db, j) for j in jobs]
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "status_counts": status_counts,
        "queue": ctx.queue.get_queue_snapshot(),
    }


@router.post("/upload", status_code=201, dependencies=[Depends(require_csrf)])
async def upload_job(
    file: UploadFile = File(...),
    brand_id: int | None = Form(default=None),
    target_lang: str | None = Form(default=None),
    style: str | None = Form(default=None),
    voice: str | None = Form(default=None),
    config_name: str | None = Form(default=None),
    ctx: AppContext = Depends(get_ctx),
) -> Any:
    filename = Path(file.filename or "upload.mp4").name
    ext = Path(filename).suffix.lower()
    if ext not in VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported video extension '{ext}'. Allowed: {sorted(VIDEO_EXTENSIONS)}",
        )
    if voice and voice.strip().lower() in _excluded_voices(ctx.voice_catalog_path):  # type: ignore[arg-type]
        raise HTTPException(status_code=400, detail=f"Voice '{voice}' is excluded.")

    cfg_rel = "configs/expressive_gemini.yaml"
    if config_name and config_name.strip():
        raw_cfg = config_name.strip()
        if not raw_cfg.replace("\\", "/").startswith("configs/"):
            raw_cfg = f"configs/{raw_cfg}"
        cfg_rel = validate_dub_config_relpath(raw_cfg)

    dl_dir = ctx.downloads_dir.resolve()  # type: ignore[union-attr]
    dl_dir.mkdir(parents=True, exist_ok=True)
    ts = _utc_now().strftime("%Y%m%d_%H%M%S_%f")
    target_path = dl_dir / f"web_{ts}{ext}"
    max_bytes = max(1, int(ctx.max_upload_mb or 500)) * 1024 * 1024

    bytes_written = 0
    try:
        with open(target_path, "wb") as out_f:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Upload exceeds STUDIO_UI_MAX_UPLOAD_MB ({ctx.max_upload_mb} MB).",
                    )
                out_f.write(chunk)
    except HTTPException:
        target_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Failed to save upload: {exc}") from exc
    finally:
        await file.close()

    if bytes_written == 0:
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        hashes = await asyncio.to_thread(compute_media_hashes, target_path)
    except Exception as exc:
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Invalid video file: {exc}") from exc

    stored_phash = (
        hashes.composite_phash if len(hashes.frame_phashes) > 1 else hashes.phash
    )

    with ctx.session_factory() as db:
        candidates = (
            db.query(Post, Job)
            .join(Job, Job.job_id == Post.job_id)
            .filter(Job.status.notin_([JobStatus.DECLINED, JobStatus.FAILED_DUB]))
            .all()
        )
        for existing_post, existing_job in candidates:
            same_sha = (
                bool(existing_post.sha256_hash)
                and existing_post.sha256_hash == hashes.sha256_hash
            )
            same_phash = bool(existing_post.phash) and are_video_hashes_duplicate(
                stored_phash, existing_post.phash
            )
            if same_sha or same_phash:
                target_path.unlink(missing_ok=True)
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": f"Duplicate reel matches existing Job #{existing_job.job_id}.",
                        "existing_job_id": int(existing_job.job_id),
                    },
                )

        brand = (
            db.query(Brand).filter_by(brand_id=brand_id).first()
            if brand_id is not None
            else db.query(Brand).filter_by(is_active=True).order_by(Brand.brand_id.asc()).first()
        )
        eff_lang = (
            (target_lang or "").strip().lower()
            or (brand.dub_target_lang if brand else ctx.config.DUBPIPE_DEFAULT_LANG)
        )
        eff_style = (
            (style or "").strip().lower()
            or (brand.dub_style if brand else ctx.config.DUBPIPE_DEFAULT_STYLE)
        )
        eff_voice = (voice or "").strip() or (brand.dub_voice if brand else "auto")

        now = _utc_now()
        job = Job(
            brand_id=brand.brand_id if brand else None,
            source_platform="web_studio",
            status=JobStatus.QUEUED,
            raw_content={
                "filename": filename,
                "directives": {"lang": eff_lang, "style": eff_style, "voice": eff_voice},
            },
            created_at=now,
            updated_at=now,
        )
        db.add(job)
        db.flush()
        dubpipe_job_id = f"fr_{int(job.job_id)}_{eff_lang}"
        db.add(
            Post(
                job_id=job.job_id,
                brand_id=brand.brand_id if brand else None,
                media_type=MediaType.REEL,
                asset_paths=[str(target_path)],
                sha256_hash=hashes.sha256_hash,
                phash=stored_phash,
                dhash=hashes.dhash,
                review_status=ReviewStatus.PENDING,
            )
        )
        db.add(
            DubRun(
                job_id=job.job_id,
                dubpipe_job_id=dubpipe_job_id,
                dub_config=str((REPO_ROOT / cfg_rel).resolve()),
                target_lang=eff_lang,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        jid = int(job.job_id)

    await ctx.queue.enqueue_job(jid, action="run")
    await ctx.emit("job_updated", {"job_id": jid, "status": JobStatus.QUEUED.value})
    await ctx.notify(f"🌐 Web Studio upload received (Job #{jid}) — queued for {eff_lang} dubbing.")
    return {"job_id": jid, "dubpipe_job_id": dubpipe_job_id, "status": JobStatus.QUEUED.value}


@router.get("/{job_id}")
async def job_detail(job_id: int, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        post = job.posts[0] if job.posts else None
        dub = (
            db.query(DubRun)
            .filter_by(job_id=job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        summary = _serialize_job_summary(db, job)
        ig_eff, yt_eff = _effective_targets(job, post)
        dp_id = dub.dubpipe_job_id if dub else None
        dp_cfg = Path(dub.dub_config) if (dub and dub.dub_config) else None
        post_dict = (
            {
                "post_id": int(post.post_id),
                "headline": post.headline,
                "caption": post.cjp_caption,
                "hashtags": list(post.hashtags or []),
                "media_type": post.media_type.value,
                "review_status": post.review_status.value,
                "approved_at": post.approved_at.isoformat() if post.approved_at else None,
                "target_publish_time": (
                    post.target_publish_time.isoformat() if post.target_publish_time else None
                ),
                "external_post_id": post.external_post_id,
                "external_permalink": post.external_permalink,
                "publish_instagram_override": post.publish_instagram_override,
                "publish_youtube_override": post.publish_youtube_override,
                "publish_instagram": ig_eff,
                "publish_youtube": yt_eff,
            }
            if post
            else None
        )
        dub_dict = (
            {
                "dub_run_id": int(dub.dub_run_id),
                "dubpipe_job_id": dub.dubpipe_job_id,
                "dub_config": dub.dub_config,
                "target_lang": dub.target_lang,
                "voice_used": dub.voice_used,
                "genre_archetype": dub.genre_archetype,
                "staged_media_filename": dub.staged_media_filename,
                "qc_passed": dub.qc_passed,
                "qc_summary": dub.qc_summary_json,
                "models_used": dub.models_used,
                "fallback_used": bool(dub.fallback_used),
                "pause_stage": dub.pause_stage,
                "pause_retry_at": dub.pause_retry_at.isoformat() if dub.pause_retry_at else None,
                "error_log": redact_secrets(dub.error_log)[:1000] if dub.error_log else None,
            }
            if dub
            else None
        )
        has_dubbed = _resolve_video_path(ctx, post, dub, "dubbed") is not None
        has_raw = _resolve_video_path(ctx, post, dub, "raw") is not None
        has_preview = _resolve_video_path(ctx, post, dub, "preview") is not None

    segments: list[dict[str, Any]] = []
    quality_report: dict[str, Any] | None = None
    workspace_available = False
    if dp_id:
        ws_dir = (ctx.workspaces_dir / dp_id).resolve()  # type: ignore[operator]
        if (ws_dir / "manifest.json").is_file():
            workspace_available = True
            insp = await ctx.client.inspect_job(dp_id, dp_cfg)
            if insp.status == "ok" and insp.parsed_json:
                segments = list(insp.parsed_json.get("segments") or [])
            qr_path = ws_dir / "quality_report.json"
            if qr_path.is_file():
                try:
                    quality_report = json.loads(qr_path.read_text(encoding="utf-8"))
                except Exception:
                    quality_report = None

    return {
        **summary,
        "post": post_dict,
        "dub_run": dub_dict,
        "workspace_available": workspace_available,
        "segments": segments,
        "quality_report": quality_report,
        "video_available": {"dubbed": has_dubbed, "raw": has_raw, "preview": has_preview},
    }


@router.get("/{job_id}/video")
async def stream_job_video(
    job_id: int,
    request: Request,
    kind: Literal["dubbed", "raw", "preview"] = Query(default="dubbed"),
    ctx: AppContext = Depends(get_ctx),
):
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        post = job.posts[0] if job.posts else None
        dub = (
            db.query(DubRun)
            .filter_by(job_id=job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        video_path = _resolve_video_path(ctx, post, dub, kind)
    if video_path is None:
        raise HTTPException(status_code=404, detail=f"No '{kind}' video found for Job #{job_id}.")

    allowed_roots = (
        ctx.media_serve_dir.resolve(),  # type: ignore[union-attr]
        ctx.downloads_dir.resolve(),  # type: ignore[union-attr]
        (REPO_ROOT / "outputs").resolve(),
    )
    return build_video_range_response(video_path, request, allowed_roots=allowed_roots)


@router.post("/{job_id}/feedback", dependencies=[Depends(require_csrf)])
async def submit_feedback(
    job_id: int,
    body: FeedbackRequest,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        if job.status == JobStatus.DUB_PAUSED_NO_KEYS:
            raise HTTPException(
                status_code=409,
                detail="Job is paused on API quota (DUB_PAUSED_NO_KEYS).",
            )

    excluded = _excluded_voices(ctx.voice_catalog_path)  # type: ignore[arg-type]
    match = _EXCLUDED_VOICE_RE.search(body.note)
    if match and match.group(1).lower() in excluded:
        raise HTTPException(status_code=400, detail=f"Voice '{match.group(1)}' is excluded.")

    ok, summary = await ctx.queue.enqueue_feedback_edit(job_id, body.note.strip())
    if not ok:
        code = 409 if "paused" in summary.lower() else 400
        raise HTTPException(status_code=code, detail=summary)
    await ctx.emit("job_updated", {"job_id": job_id, "event": "feedback_queued"})
    return {"ok": True, "change_summary": summary, "queued": True}


@router.post(
    "/{job_id}/redub",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def trigger_redub(
    job_id: int,
    body: RedubRequest,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    if body.voice and body.voice.strip().lower() in _excluded_voices(ctx.voice_catalog_path):  # type: ignore[arg-type]
        raise HTTPException(status_code=400, detail=f"Voice '{body.voice}' is excluded.")

    if body.mode == "speechify":
        cfg_path = ctx.config.SPEECHIFY_CONFIG_PATH
        force_stage = "synthesize"
    elif body.mode == "full":
        cfg_path = ctx.config.DUBPIPE_CONFIG_DEFAULT
        force_stage = "translate"
    else:
        cfg_path = ctx.config.DUBPIPE_CONFIG_DEFAULT
        force_stage = "synthesize"

    with ctx.session_factory() as db:
        dub = (
            db.query(DubRun)
            .filter_by(job_id=job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        if dub is None:
            raise HTTPException(status_code=404, detail=f"No DubRun found for Job #{job_id}.")
        dub.dub_config = str(cfg_path)
        dub.updated_at = _utc_now()
        db.commit()

    enqueued = await ctx.queue.enqueue_redub(
        job_id,
        config_path=cfg_path,
        voice=(body.voice.strip() if body.voice and body.voice.strip() else None),
        force_stage=force_stage,
    )
    await ctx.emit("job_updated", {"job_id": job_id, "event": "redub_queued", "mode": body.mode})
    return GenericActionResponse(
        ok=True,
        message=f"Re-dub queued ({body.mode})." if enqueued else "Job already in-flight.",
        data={"job_id": job_id, "mode": body.mode, "queued": enqueued},
    )


@router.patch(
    "/{job_id}/caption",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_caption(
    job_id: int,
    body: CaptionUpdateRequest,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    updates = body.model_dump(exclude_unset=True)
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None or not job.posts:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        post = job.posts[0]
        if "headline" in updates:
            post.headline = updates["headline"]
        if "caption" in updates:
            post.cjp_caption = updates["caption"]
        if "hashtags" in updates and updates["hashtags"] is not None:
            post.hashtags = [
                t if str(t).startswith("#") else f"#{t}"
                for t in updates["hashtags"]
                if str(t).strip()
            ]
        if "publish_instagram" in updates:
            post.publish_instagram_override = updates["publish_instagram"]
        if "publish_youtube" in updates:
            post.publish_youtube_override = updates["publish_youtube"]
        post.review_status = ReviewStatus.MODIFIED
        job.updated_at = _utc_now()
        db.query(EditingSession).filter_by(job_id=job_id).delete()
        db.commit()
        ig_eff, yt_eff = _effective_targets(job, post)

    await ctx.emit("job_updated", {"job_id": job_id, "event": "caption_updated"})
    return GenericActionResponse(
        ok=True,
        message="Caption and platform targets updated.",
        data={"job_id": job_id, "publish_instagram": ig_eff, "publish_youtube": yt_eff},
    )


@router.post(
    "/{job_id}/approve",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def approve_job(
    job_id: int,
    body: ApproveRequest | None = None,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    now = _utc_now()
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None or not job.posts:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        if job.status != JobStatus.IN_REVIEW:
            raise HTTPException(
                status_code=409,
                detail=f"Job #{job_id} is '{job.status.value}', expected IN_REVIEW.",
            )
        post = job.posts[0]
        if body is not None:
            if body.publish_instagram is not None:
                post.publish_instagram_override = body.publish_instagram
            if body.publish_youtube is not None:
                post.publish_youtube_override = body.publish_youtube
        job.status = JobStatus.APPROVED
        job.updated_at = now
        post.review_status = ReviewStatus.APPROVED
        post.approved_at = now
        rem_sec = get_cooldown_remaining_seconds(db_session=db, now_utc=now)
        db.commit()

    await ctx.emit("job_updated", {"job_id": job_id, "status": JobStatus.APPROVED.value})
    if rem_sec <= 0.0 and ctx.publishers:
        ctx.spawn_bg(_spawn_queue_tick(ctx))
        msg = f"Job #{job_id} added to queue — 2h window clear, publishing now."
    else:
        msg = f"Job #{job_id} added to queue."
    await ctx.notify(f"🌐 Web Studio: {msg}")
    return GenericActionResponse(
        ok=True,
        message=msg,
        data={"job_id": job_id, "cooldown_remaining_sec": int(round(rem_sec))},
    )


@router.post(
    "/{job_id}/post-now",
    status_code=202,
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def post_now(
    job_id: int,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    now = _utc_now()
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None or not job.posts:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        if job.status not in {JobStatus.IN_REVIEW, JobStatus.APPROVED}:
            raise HTTPException(
                status_code=409,
                detail=f"Job #{job_id} cannot post from status '{job.status.value}'.",
            )
        job.status = JobStatus.PUBLISHING_NOW
        job.updated_at = now
        job.posts[0].review_status = ReviewStatus.APPROVED
        job.posts[0].approved_at = now
        db.commit()

    await ctx.emit("job_updated", {"job_id": job_id, "status": JobStatus.PUBLISHING_NOW.value})
    await ctx.notify(f"🌐 Web Studio: Publishing Job #{job_id} now...")
    ctx.spawn_bg(_spawn_publish_job(ctx, job_id))
    return GenericActionResponse(
        ok=True,
        message=f"Publishing Job #{job_id} now.",
        data={"job_id": job_id, "status": JobStatus.PUBLISHING_NOW.value},
    )


@router.post(
    "/{job_id}/delay",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def delay_job(
    job_id: int,
    body: DelayRequest,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    now = _utc_now()
    if body.target_publish_time_ist:
        raw_ts = body.target_publish_time_ist.strip()
        if raw_ts.endswith("Z"):
            raw_ts = raw_ts[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw_ts)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid target_publish_time_ist ISO timestamp."
            ) from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST_TIMEZONE)
        target_utc = parsed.astimezone(timezone.utc)
        if target_utc <= now:
            raise HTTPException(
                status_code=400, detail="target_publish_time_ist must be in the future."
            )
    else:
        target_utc = now + timedelta(hours=int(body.hours or 2))

    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None or not job.posts:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        job.status = JobStatus.APPROVED
        job.updated_at = now
        job.posts[0].review_status = ReviewStatus.APPROVED
        job.posts[0].approved_at = now
        job.posts[0].target_publish_time = target_utc
        db.commit()

    await ctx.emit(
        "job_updated",
        {
            "job_id": job_id,
            "status": JobStatus.APPROVED.value,
            "target_publish_time": target_utc.isoformat(),
        },
    )
    return GenericActionResponse(
        ok=True,
        message=f"Job #{job_id} delayed until {_format_ist(target_utc)}.",
        data={"job_id": job_id, "target_publish_time": target_utc.isoformat()},
    )


@router.post(
    "/{job_id}/decline",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def decline_job(
    job_id: int,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    serve_dir = ctx.media_serve_dir.resolve()  # type: ignore[union-attr]
    staged_to_remove: list[Path] = [serve_dir / "previews" / f"prev_{job_id}.mp4"]
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        job.status = JobStatus.DECLINED
        job.updated_at = _utc_now()
        for post in job.posts:
            post.review_status = ReviewStatus.REJECTED
        for dub_run in db.query(DubRun).filter_by(job_id=job_id).all():
            if dub_run.staged_media_filename:
                staged_to_remove.append(serve_dir / Path(dub_run.staged_media_filename).name)
        db.query(EditingSession).filter_by(job_id=job_id).delete()
        db.commit()

    for p in staged_to_remove:
        try:
            resolved = p.resolve()
            resolved.relative_to(serve_dir)
            if resolved.is_file():
                resolved.unlink()
        except (OSError, ValueError):
            pass

    await ctx.emit("job_updated", {"job_id": job_id, "status": JobStatus.DECLINED.value})
    await ctx.notify(f"🌐 Web Studio: Declined Job #{job_id}.")
    return GenericActionResponse(ok=True, message=f"Job #{job_id} declined and archived.")


@router.post(
    "/{job_id}/retry",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def retry_job(
    job_id: int,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    now = _utc_now()
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        if job.status == JobStatus.FAILED_PUBLISH:
            job.retry_count = 0
            job.error_log = None
            job.status = JobStatus.PUBLISHING_NOW
            job.updated_at = now
            if job.posts:
                pubs = db.query(PostPublication).filter_by(post_id=job.posts[0].post_id).all()
                for pub_r in pubs:
                    # Never touch already-PUBLISHED platform rows!
                    if pub_r.status == "FAILED":
                        pub_r.retry_count = 0
                        pub_r.error_log = None
                        pub_r.updated_at = now
            db.commit()
            await ctx.emit(
                "job_updated", {"job_id": job_id, "status": JobStatus.PUBLISHING_NOW.value}
            )
            ctx.spawn_bg(_spawn_publish_job(ctx, job_id))
            return GenericActionResponse(
                ok=True,
                message=f"Retrying failed platform(s) for Job #{job_id}.",
                data={"job_id": job_id, "mode": "publish"},
            )

        if job.status in {JobStatus.FAILED_DUB, JobStatus.DUB_PAUSED_NO_KEYS}:
            dub = (
                db.query(DubRun)
                .filter_by(job_id=job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            action = "caption_only" if (dub and dub.pause_stage == "caption") else "resume"
            enqueued = await ctx.queue.enqueue_job(job_id, action=action)  # type: ignore[arg-type]
            await ctx.emit("job_updated", {"job_id": job_id, "action": action})
            return GenericActionResponse(
                ok=True,
                message=f"Re-enqueued Job #{job_id} ({action})." if enqueued else "Already in-flight.",
                data={"job_id": job_id, "action": action, "enqueued": enqueued},
            )

        raise HTTPException(
            status_code=409,
            detail=f"Job #{job_id} status '{job.status.value}' is not retryable.",
        )
