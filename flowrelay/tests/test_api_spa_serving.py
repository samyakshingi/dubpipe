"""Offline backend test verifying FastAPI SPA fallback and JSON 404 on unknown /api/* routes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from flowrelay.api.app import create_app
from flowrelay.api.deps import AppContext
from flowrelay.config.settings import load_settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue


@pytest.mark.asyncio
async def test_spa_fallback_serves_index_and_unknown_api_returns_404_json(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    sentinel_html = "<!doctype html><html><body><div id='root'>SPA_OK</div></body></html>"
    (dist_dir / "index.html").write_text(sentinel_html, encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    engine = create_sqlite_engine(tmp_path / "spa.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    fake_env = tmp_path / "dummy.env"
    fake_env.write_text("CLOUDFLARE_TUNNEL_URL=https://demo.trycloudflare.com\n", encoding="utf-8")
    cfg = replace(load_settings(env_file=fake_env, reset_warnings=True), STUDIO_UI_DIST_DIR=dist_dir)

    client = DubPipeClient(["python"], cwd=tmp_path)
    queue = DubPipeWorkerQueue(session_factory=sf, client=client, workspaces_dir=tmp_path / "ws")
    ctx = AppContext(
        session_factory=sf,
        queue=queue,
        client=client,
        config=cfg,
        downloads_dir=tmp_path / "dl",
        media_serve_dir=tmp_path / "media_out",
        workspaces_dir=tmp_path / "ws",
        rotator_db_path=tmp_path / "rotator.db",
        dist_dir=dist_dir,
    )
    app = create_app(ctx)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as ac:
        root_res = await ac.get("/")
        assert root_res.status_code == 200
        assert "SPA_OK" in root_res.text

        deep_res = await ac.get("/jobs/123")
        assert deep_res.status_code == 200
        assert "SPA_OK" in deep_res.text

        asset_res = await ac.get("/assets/app.js")
        assert asset_res.status_code == 200
        assert "console.log('ok');" in asset_res.text

        api_404 = await ac.get("/api/nonexistent")
        assert api_404.status_code == 404
        assert api_404.headers["content-type"].startswith("application/json")
        assert "detail" in api_404.json()

    engine.dispose()
