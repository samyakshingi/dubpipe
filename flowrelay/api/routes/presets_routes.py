"""Brands CRUD, read-only approved voice catalog, and non-secret settings summary routes."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func

from flowrelay.api.auth import require_auth, require_csrf
from flowrelay.api.deps import AppContext, get_ctx
from flowrelay.api.schemas import BrandCreateRequest, BrandUpdateRequest
from flowrelay.config.settings import IST_TIMEZONE, REPO_ROOT
from flowrelay.database.models import Brand, Job

router = APIRouter(prefix="/api", tags=["presets"], dependencies=[Depends(require_auth)])


def validate_dub_config_relpath(raw_path: str) -> str:
    """Restrict brand dub config paths strictly to `configs/*.yaml` with no traversal."""
    cleaned = (raw_path or "").strip().replace("\\", "/")
    if not cleaned or ".." in cleaned.split("/"):
        raise HTTPException(status_code=400, detail="dub_config_path must stay inside configs/.")
    if cleaned.startswith("/") or ":" in cleaned:
        raise HTTPException(status_code=400, detail="dub_config_path must be a relative path.")
    if not cleaned.startswith("configs/") or not cleaned.endswith((".yaml", ".yml")):
        raise HTTPException(
            status_code=400,
            detail="dub_config_path must match configs/*.yaml.",
        )
    configs_root = (REPO_ROOT / "configs").resolve()
    resolved = (REPO_ROOT / cleaned).resolve()
    try:
        resolved.relative_to(configs_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="dub_config_path escapes configs/ directory."
        ) from exc
    return cleaned


def load_approved_voices(catalog_path: Path) -> dict[str, Any]:
    """Read approved voices and genres from `voice_catalog.yaml`, omitting excluded entries."""
    if not catalog_path.is_file():
        return {"version": None, "voices": {"gemini": [], "speechify": []}, "genre_defaults": {}}
    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    excluded_map = raw.get("excluded_voices") or {}
    voices_map = raw.get("voices") or {}
    out_voices: dict[str, list[dict[str, Any]]] = {}
    for provider, entries in voices_map.items():
        if not isinstance(entries, dict):
            continue
        excluded = {str(v).strip().lower() for v in (excluded_map.get(provider) or [])}
        items: list[dict[str, Any]] = []
        for voice_name, meta in entries.items():
            if str(voice_name).strip().lower() in excluded:
                continue
            info = meta if isinstance(meta, dict) else {}
            items.append(
                {
                    "name": str(voice_name),
                    "provider": str(provider),
                    **info,
                }
            )
        out_voices[str(provider)] = items
    return {
        "version": raw.get("version"),
        "voices": out_voices,
        "genre_defaults": raw.get("genre_defaults") or {},
    }


def _brand_to_dict(brand: Brand, job_count: int = 0) -> dict[str, Any]:
    return {
        "brand_id": int(brand.brand_id),
        "brand_name": brand.brand_name,
        "tone_prompt": brand.tone_prompt,
        "is_active": bool(brand.is_active),
        "dub_enabled": bool(brand.dub_enabled),
        "dub_config_path": brand.dub_config_path,
        "dub_target_lang": brand.dub_target_lang,
        "dub_style": brand.dub_style,
        "dub_voice": brand.dub_voice,
        "publish_instagram": bool(brand.publish_instagram),
        "publish_youtube": bool(brand.publish_youtube),
        "job_count": int(job_count),
    }


@router.get("/brands")
async def list_brands(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    with ctx.session_factory() as db:
        brands = db.query(Brand).order_by(Brand.brand_id.asc()).all()
        counts = dict(
            db.query(Job.brand_id, func.count(Job.job_id)).group_by(Job.brand_id).all()
        )
        return {"items": [_brand_to_dict(b, counts.get(b.brand_id, 0)) for b in brands]}


@router.post("/brands", status_code=201, dependencies=[Depends(require_csrf)])
async def create_brand(
    body: BrandCreateRequest,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    safe_cfg = validate_dub_config_relpath(body.dub_config_path)
    with ctx.session_factory() as db:
        existing = db.query(Brand).filter_by(brand_name=body.brand_name.strip()).first()
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Brand '{body.brand_name.strip()}' already exists.",
            )
        brand = Brand(
            brand_name=body.brand_name.strip(),
            tone_prompt=body.tone_prompt,
            is_active=body.is_active,
            dub_enabled=body.dub_enabled,
            dub_config_path=safe_cfg,
            dub_target_lang=body.dub_target_lang.strip().lower(),
            dub_style=body.dub_style.strip().lower(),
            dub_voice=body.dub_voice.strip(),
            publish_instagram=body.publish_instagram,
            publish_youtube=body.publish_youtube,
        )
        db.add(brand)
        db.commit()
        db.refresh(brand)
        return _brand_to_dict(brand, 0)


@router.patch("/brands/{brand_id}", dependencies=[Depends(require_csrf)])
async def update_brand(
    brand_id: int,
    body: BrandUpdateRequest,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    updates = body.model_dump(exclude_unset=True)
    if "dub_config_path" in updates and updates["dub_config_path"] is not None:
        updates["dub_config_path"] = validate_dub_config_relpath(updates["dub_config_path"])

    with ctx.session_factory() as db:
        brand = db.query(Brand).filter_by(brand_id=brand_id).first()
        if brand is None:
            raise HTTPException(status_code=404, detail=f"Brand #{brand_id} not found.")
        if "brand_name" in updates and updates["brand_name"]:
            new_name = str(updates["brand_name"]).strip()
            conflict = (
                db.query(Brand)
                .filter(Brand.brand_name == new_name, Brand.brand_id != brand_id)
                .first()
            )
            if conflict is not None:
                raise HTTPException(status_code=409, detail=f"Brand '{new_name}' already exists.")
            updates["brand_name"] = new_name
        for field_name, val in updates.items():
            setattr(brand, field_name, val)
        db.commit()
        db.refresh(brand)
        job_count = db.query(Job).filter_by(brand_id=brand_id).count()
        return _brand_to_dict(brand, job_count)


@router.get("/presets/voices")
async def get_voices_catalog(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return load_approved_voices(ctx.voice_catalog_path)  # type: ignore[arg-type]


async def _check_tunnel_reachable(tunnel_url: str) -> bool | None:
    base = (tunnel_url or "").strip().rstrip("/")
    if not base:
        return None
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            res = await client.get(f"{base}/health")
            return res.status_code == 200
    except Exception:
        return False


@router.get("/settings/summary")
async def settings_summary(
    check_tunnel: bool = False,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Return strictly non-secret runtime flags and operational defaults."""
    cfg = ctx.config
    tunnel_url = (ctx.tunnel_url or "").strip()
    tunnel_reachable = await _check_tunnel_reachable(tunnel_url) if check_tunnel else None
    return {
        "ist_now": datetime.now(timezone.utc).astimezone(IST_TIMEZONE).isoformat(),
        "ig_configured": bool(cfg.INSTAGRAM_ACCOUNT_ID and cfg.META_ACCESS_TOKEN),
        "yt_enabled": bool(cfg.YOUTUBE_ENABLED),
        "yt_configured": bool(
            cfg.YOUTUBE_CLIENT_ID and cfg.YOUTUBE_CLIENT_SECRET and cfg.YOUTUBE_REFRESH_TOKEN
        ),
        "active_publishers": sorted(ctx.publishers.keys()),
        "tunnel_configured": bool(tunnel_url),
        "tunnel_reachable": tunnel_reachable,
        "meta_graph_api_version": cfg.META_GRAPH_API_VERSION,
        "dubpipe_default_lang": cfg.DUBPIPE_DEFAULT_LANG,
        "dubpipe_default_style": cfg.DUBPIPE_DEFAULT_STYLE,
        "dubpipe_max_concurrent_jobs": cfg.DUBPIPE_MAX_CONCURRENT_JOBS,
        "cooldown_minutes": cfg.MIN_PUBLISH_COOLDOWN_MINUTES,
        "studio_ui_port": cfg.STUDIO_UI_PORT,
        "studio_ui_max_upload_mb": int(ctx.max_upload_mb or cfg.STUDIO_UI_MAX_UPLOAD_MB),
        "auth_configured": bool(ctx.auth_manager and ctx.auth_manager.is_configured),
    }
