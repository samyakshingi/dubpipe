"""API key rotator health, CLI reset delegation, and paused-job resume routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from flowrelay.api.auth import require_auth, require_csrf
from flowrelay.api.deps import AppContext, get_ctx
from flowrelay.api.rotator_reader import read_rotator_snapshot
from flowrelay.api.schemas import GenericActionResponse, KeyResetRequest
from flowrelay.database.models import DubRun, Job, JobStatus

router = APIRouter(prefix="/api/keys", tags=["keys"], dependencies=[Depends(require_auth)])


@router.get("/status")
async def keys_status(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    snap = read_rotator_snapshot(ctx.rotator_db_path)  # type: ignore[arg-type]
    paused_jobs: list[dict[str, Any]] = []
    with ctx.session_factory() as db:
        rows = (
            db.query(Job, DubRun)
            .join(DubRun, DubRun.job_id == Job.job_id)
            .filter(Job.status == JobStatus.DUB_PAUSED_NO_KEYS)
            .order_by(Job.updated_at.desc())
            .all()
        )
        for job, dub in rows:
            paused_jobs.append(
                {
                    "job_id": int(job.job_id),
                    "dubpipe_job_id": dub.dubpipe_job_id,
                    "pause_stage": dub.pause_stage,
                    "pause_retry_at": dub.pause_retry_at.isoformat() if dub.pause_retry_at else None,
                    "error_log": dub.error_log or job.error_log,
                }
            )
    return {**snap, "paused_jobs": paused_jobs}


@router.post("/reset", response_model=GenericActionResponse, dependencies=[Depends(require_csrf)])
async def reset_keys(
    body: KeyResetRequest,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    targets: list[str] = []
    if body.alias_or_id and body.alias_or_id.strip():
        targets = [body.alias_or_id.strip()]
    else:
        snap = read_rotator_snapshot(ctx.rotator_db_path)  # type: ignore[arg-type]
        prov_filter = (body.provider or "").strip().lower() or None
        for k in snap.get("keys") or []:
            if prov_filter and str(k.get("provider", "")).lower() != prov_filter:
                continue
            alias = str(k.get("key_alias") or "").strip()
            if alias:
                targets.append(alias)

    if not targets:
        raise HTTPException(
            status_code=404,
            detail="No matching API key aliases found to reset.",
        )

    reset_ok: list[str] = []
    errors: list[dict[str, Any]] = []
    for alias in targets:
        res = await ctx.client.reset_keys(
            alias,
            model=body.model,
            config_path=ctx.config.DUBPIPE_CONFIG_DEFAULT,
        )
        if res.status == "ok":
            reset_ok.append(alias)
        else:
            errors.append(
                {
                    "alias": alias,
                    "returncode": res.returncode,
                    "error": (res.stderr_tail or "reset failed")[:300],
                }
            )

    await ctx.emit(
        "keys_changed",
        {"reset": reset_ok, "model": body.model, "provider": body.provider},
    )
    if not reset_ok and errors:
        raise HTTPException(status_code=502, detail=f"Key reset failed: {errors[0]['error']}")
    return GenericActionResponse(
        ok=len(errors) == 0,
        message=f"Reset {len(reset_ok)} key(s).",
        data={"reset": reset_ok, "errors": errors},
    )


@router.post(
    "/resume/{job_id}",
    response_model=GenericActionResponse,
    dependencies=[Depends(require_csrf)],
)
async def resume_paused_job(
    job_id: int,
    ctx: AppContext = Depends(get_ctx),
) -> GenericActionResponse:
    now = datetime.now(timezone.utc)
    with ctx.session_factory() as db:
        job = db.query(Job).filter_by(job_id=job_id).first()
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
        if job.status != JobStatus.DUB_PAUSED_NO_KEYS:
            raise HTTPException(
                status_code=409,
                detail=f"Job #{job_id} is '{job.status.value}', not DUB_PAUSED_NO_KEYS.",
            )
        dub = (
            db.query(DubRun)
            .filter_by(job_id=job_id)
            .order_by(DubRun.dub_run_id.desc())
            .first()
        )
        if dub is None:
            raise HTTPException(status_code=404, detail=f"No DubRun found for Job #{job_id}.")
        dub.pause_retry_at = now
        dub.updated_at = now
        action = "caption_only" if dub.pause_stage == "caption" else "resume"
        job_status_val = job.status.value
        db.commit()

    enqueued = await ctx.queue.enqueue_job(job_id, action=action)  # type: ignore[arg-type]
    await ctx.emit("job_updated", {"job_id": job_id, "status": job_status_val, "action": action})
    await ctx.emit("keys_changed", {"job_id": job_id, "reason": "manual_resume"})
    return GenericActionResponse(
        ok=True,
        message=f"Resumed Job #{job_id} ({action})." if enqueued else f"Job #{job_id} already in-flight.",
        data={"job_id": job_id, "action": action, "enqueued": enqueued},
    )
