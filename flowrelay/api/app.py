"""FastAPI application factory (`create_app`) with CORS, security headers, SSE, and SPA host."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from flowrelay.api.auth import require_auth
from flowrelay.api.deps import AppContext
from flowrelay.api.events import format_sse
from flowrelay.api.routes import (
    analytics_routes,
    auth_routes,
    jobs_routes,
    keys_routes,
    presets_routes,
)

_KEEPALIVE_SECONDS = 20.0


def create_app(ctx: AppContext) -> FastAPI:
    """Create the FlowRelay + DubPipe Web Studio FastAPI application bound to `ctx`."""
    app = FastAPI(
        title="FlowRelay Studio API",
        version="2.2.0",
        docs_url=None,
        redoc_url=None,
    )
    app.state.ctx = ctx

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ctx.config.STUDIO_UI_ALLOWED_ORIGINS),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Requested-With", "Range", "Authorization"],
        expose_headers=["Content-Range", "Accept-Ranges", "Content-Length", "Retry-After"],
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/events", dependencies=[Depends(require_auth)])
    async def sse_events(request: Request) -> StreamingResponse:
        q = ctx.event_bus.subscribe()

        async def _stream():
            try:
                yield format_sse("connected", {"ok": True})
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt_type, payload = await asyncio.wait_for(
                            q.get(), timeout=_KEEPALIVE_SECONDS
                        )
                        yield format_sse(evt_type, payload)
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                ctx.event_bus.unsubscribe(q)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    app.include_router(auth_routes.router)
    app.include_router(jobs_routes.router)
    app.include_router(keys_routes.router)
    app.include_router(presets_routes.router)
    app.include_router(analytics_routes.router)

    dist_dir = Path(ctx.dist_dir).resolve()  # type: ignore[arg-type]
    index_html = dist_dir / "index.html"
    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found.")
        if not index_html.is_file():
            return HTMLResponse(
                content=(
                    "<!doctype html><html><head><title>FlowRelay Studio API</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem'>"
                    "<h1>FlowRelay Studio API running</h1>"
                    "<p>Frontend not built yet (PRD-14).</p>"
                    "</body></html>"
                ),
                status_code=200,
            )
        if full_path:
            candidate = (dist_dir / full_path).resolve()
            try:
                candidate.relative_to(dist_dir)
                if candidate.is_file():
                    return FileResponse(str(candidate))
            except ValueError:
                raise HTTPException(status_code=403, detail="Forbidden path.")
        return FileResponse(str(index_html))

    return app
