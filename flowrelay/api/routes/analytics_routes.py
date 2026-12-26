"""Analytics overview, per-post comparison, and rate-limited refresh trigger routes."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from flowrelay.api.auth import require_auth, require_csrf
from flowrelay.api.deps import AppContext, get_ctx
from flowrelay.api.schemas import GenericActionResponse
from flowrelay.database.models import Analytics, DubRun, Job, Post, PostPublication
from flowrelay.scheduler.analytics_scraper import run_analytics_scraper_async

router = APIRouter(
    prefix="/api/analytics",
    tags=["analytics"],
    dependencies=[Depends(require_auth)],
)

_REFRESH_COOLDOWN_SEC = 300.0


def _collect_posts_analytics(ctx: AppContext, limit: int = 30) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    totals: dict[str, dict[str, int]] = {
        "instagram": {"posts": 0, "views": 0, "reach": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0},
        "youtube": {"posts": 0, "views": 0, "reach": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0},
    }
    posts_out: list[dict[str, Any]] = []
    with ctx.session_factory() as db:
        analytics_rows = db.query(Analytics).all()
        by_post_plat: dict[tuple[int, str], Analytics] = {
            (int(a.post_id), str(a.platform or "").lower()): a for a in analytics_rows
        }
        for a in analytics_rows:
            plat = str(a.platform or "").lower()
            if plat not in totals:
                continue
            totals[plat]["posts"] += 1
            totals[plat]["views"] += int(a.impressions or a.watch_time_seconds or 0)
            totals[plat]["reach"] += int(a.reach or 0)
            totals[plat]["likes"] += int(a.likes or 0)
            totals[plat]["comments"] += int(a.comments or 0)
            totals[plat]["shares"] += int(a.shares or 0)
            totals[plat]["saves"] += int(a.saves or 0)

        recent_posts = (
            db.query(Post, Job)
            .join(Job, Job.job_id == Post.job_id)
            .order_by(Post.post_id.desc())
            .limit(max(1, min(100, int(limit))))
            .all()
        )
        for post, job in recent_posts:
            pid = int(post.post_id)
            dub = (
                db.query(DubRun)
                .filter_by(job_id=job.job_id)
                .order_by(DubRun.dub_run_id.desc())
                .first()
            )
            pubs = db.query(PostPublication).filter_by(post_id=pid).all()
            pub_by_plat = {str(p.platform).lower(): p for p in pubs}
            platforms: dict[str, Any] = {}
            for plat in ("instagram", "youtube"):
                pub_r = pub_by_plat.get(plat)
                an_r = by_post_plat.get((pid, plat))
                ext_id = (
                    pub_r.external_post_id
                    if pub_r is not None
                    else (post.external_post_id if plat == "instagram" else None)
                )
                permalink = (
                    pub_r.external_permalink
                    if pub_r is not None
                    else (post.external_permalink if plat == "instagram" else None)
                )
                if pub_r is None and an_r is None and not ext_id:
                    continue
                platforms[plat] = {
                    "status": pub_r.status if pub_r is not None else ("PUBLISHED" if ext_id else "NONE"),
                    "external_post_id": ext_id,
                    "permalink": permalink,
                    "published_at": pub_r.published_at.isoformat() if (pub_r and pub_r.published_at) else None,
                    "views": int(an_r.impressions or an_r.watch_time_seconds or 0) if an_r else 0,
                    "reach": int(an_r.reach or 0) if an_r else 0,
                    "likes": int(an_r.likes or 0) if an_r else 0,
                    "comments": int(an_r.comments or 0) if an_r else 0,
                    "shares": int(an_r.shares or 0) if an_r else 0,
                    "saves": int(an_r.saves or 0) if an_r else 0,
                }
            if not platforms and not analytics_rows:
                pass
            posts_out.append(
                {
                    "post_id": pid,
                    "job_id": int(job.job_id),
                    "headline": post.headline,
                    "status": job.status.value,
                    "voice_used": dub.voice_used if dub else None,
                    "genre_archetype": dub.genre_archetype if dub else None,
                    "platforms": platforms,
                }
            )
    return totals, posts_out


@router.get("/overview")
async def analytics_overview(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    totals, recent = _collect_posts_analytics(ctx, limit=30)
    combined = {
        k: totals["instagram"][k] + totals["youtube"][k]
        for k in ("posts", "views", "reach", "likes", "comments", "shares", "saves")
    }
    return {"totals": totals, "combined": combined, "recent_posts": recent}


@router.get("/posts")
async def analytics_posts(
    limit: int = Query(default=30, ge=1, le=100),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    _, recent = _collect_posts_analytics(ctx, limit=limit)
    return {"items": recent}


@router.post("/refresh", response_model=GenericActionResponse, dependencies=[Depends(require_csrf)])
async def refresh_analytics(ctx: AppContext = Depends(get_ctx)) -> GenericActionResponse:
    now_mono = time.monotonic()
    elapsed = now_mono - ctx.last_analytics_refresh_monotonic
    if ctx.last_analytics_refresh_monotonic > 0 and elapsed < _REFRESH_COOLDOWN_SEC:
        retry_after = max(1, int(round(_REFRESH_COOLDOWN_SEC - elapsed)))
        raise HTTPException(
            status_code=429,
            detail="Analytics refresh rate-limited to once every 5 minutes.",
            headers={"Retry-After": str(retry_after)},
        )
    ctx.last_analytics_refresh_monotonic = now_mono

    async def _run() -> None:
        with ctx.session_factory() as db:
            updated = await run_analytics_scraper_async(db, publishers=ctx.publishers)
        await ctx.emit("analytics_updated", {"updated": updated})

    ctx.spawn_bg(_run())
    return GenericActionResponse(ok=True, message="Analytics refresh queued.")
