"""Offline tests for scrypt auth, cookie flags, CSRF, IP rate limit 429, and secret redaction."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from flowrelay.api.app import create_app
from flowrelay.api.auth import CSRF_HEADER_VALUE, SESSION_COOKIE_NAME
from flowrelay.api.deps import AppContext
from flowrelay.config.settings import load_settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.scripts.set_ui_password import hash_password
from flowrelay.workers.dubpipe_client import DubPipeClient
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue


def _make_ctx(
    tmp_path: Path,
    *,
    password_hash: str = "",
    session_secret: str = "test_hmac_secret_value_32_bytes_min!",
    allowed_origins: tuple[str, ...] = ("http://127.0.0.1:8080",),
) -> tuple[AppContext, object]:
    engine = create_sqlite_engine(tmp_path / "auth.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    fake_env = tmp_path / "dummy.env"
    fake_env.write_text(
        "\n".join(
            [
                "META_ACCESS_TOKEN=IGA_SUPER_SECRET_META_TOKEN",
                "INSTAGRAM_ACCOUNT_ID=17840000999",
                "YOUTUBE_ENABLED=true",
                "YOUTUBE_CLIENT_ID=yt_secret_cid",
                "YOUTUBE_CLIENT_SECRET=GOCSPX-SUPER_SECRET_YT",
                "YOUTUBE_REFRESH_TOKEN=1//SUPER_SECRET_REFRESH",
                "TG_BOT_TOKEN=123456:SECRET_TG_BOT_TOKEN",
                "CLOUDFLARE_TUNNEL_URL=https://demo.trycloudflare.com",
            ]
        ),
        encoding="utf-8",
    )
    base_cfg = load_settings(env_file=fake_env, reset_warnings=True)
    cfg = replace(
        base_cfg,
        STUDIO_UI_PASSWORD_HASH=password_hash,
        STUDIO_UI_PASSWORD="",
        STUDIO_UI_SESSION_SECRET=session_secret,
        STUDIO_UI_ALLOWED_ORIGINS=allowed_origins,
        STUDIO_UI_DIST_DIR=tmp_path / "no_dist_yet",
    )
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
    )
    return ctx, engine


@pytest.mark.asyncio
async def test_auth_fail_closed_rate_limit_cookie_csrf_and_no_secret_leak(tmp_path: Path) -> None:
    # 1. Missing password config fails closed with 503
    unconf_ctx, unconf_eng = _make_ctx(tmp_path / "u", password_hash="")
    unconf_app = create_app(unconf_ctx)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unconf_app), base_url="http://127.0.0.1:8080"
    ) as ac:
        h = await ac.get("/api/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}
        assert h.headers["x-content-type-options"] == "nosniff"
        assert h.headers["x-frame-options"] == "DENY"
        assert h.headers["cache-control"] == "no-store"

        spa = await ac.get("/")
        assert spa.status_code == 200
        assert "PRD-14" in spa.text

        r503 = await ac.post("/api/auth/login", json={"password": "any"})
        assert r503.status_code == 503
        r401 = await ac.get("/api/auth/me")
        assert r401.status_code == 401
    unconf_eng.dispose()

    # 2. Configured scrypt hash -> 5 wrong logins -> 6th returns 429 with Retry-After
    pw_hash = hash_password("correct-horse-pin")
    ctx, eng = _make_ctx(tmp_path / "c", password_hash=pw_hash)
    app = create_app(ctx)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as ac:
        for _ in range(5):
            bad = await ac.post(
                "/api/auth/login",
                json={"password": "wrong"},
                headers={"CF-Connecting-IP": "203.0.113.7"},
            )
            assert bad.status_code == 401
        blocked = await ac.post(
            "/api/auth/login",
            json={"password": "correct-horse-pin"},
            headers={"CF-Connecting-IP": "203.0.113.7"},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

        # Different IP logs in cleanly, receives HttpOnly SameSite=Lax cookie
        ok = await ac.post(
            "/api/auth/login",
            json={"password": "correct-horse-pin"},
            headers={"CF-Connecting-IP": "203.0.113.8"},
        )
        assert ok.status_code == 200
        # Also verify X-Forwarded-For behind local reverse proxies (e.g. Tailscale Funnel)
        ok_xff = await ac.post(
            "/api/auth/login",
            json={"password": "correct-horse-pin"},
            headers={"X-Forwarded-For": "198.51.100.42, 127.0.0.1"},
        )
        assert ok_xff.status_code == 200
        set_cookie = ok.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie
        assert ok.json()["authenticated"] is True

        me = await ac.get("/api/auth/me")
        assert me.status_code == 200 and me.json()["authenticated"] is True

        # Tampered cookie rejected with 401
        orig_cookie = ac.cookies.get(SESSION_COOKIE_NAME)
        assert orig_cookie is not None
        tampered = orig_cookie[:-2] + ("AA" if not orig_cookie.endswith("AA") else "BB")
        r_tamp = await ac.get("/api/auth/me", cookies={SESSION_COOKIE_NAME: tampered})
        assert r_tamp.status_code == 401

        # Mutating POST with valid cookie but missing X-Requested-With and bad Origin -> 403 CSRF
        r_csrf = await ac.post(
            "/api/brands",
            json={"brand_name": "csrf_test"},
            headers={"Origin": "https://evil.example"},
        )
        assert r_csrf.status_code == 403

        # Allowed CSRF header passes
        r_ok = await ac.post(
            "/api/brands",
            json={"brand_name": "good_brand"},
            headers={"X-Requested-With": CSRF_HEADER_VALUE},
        )
        assert r_ok.status_code == 201

        # /api/settings/summary contains ZERO secret values
        summary = await ac.get("/api/settings/summary")
        assert summary.status_code == 200
        raw_txt = summary.text
        for secret in (
            "IGA_SUPER_SECRET_META_TOKEN",
            "GOCSPX-SUPER_SECRET_YT",
            "1//SUPER_SECRET_REFRESH",
            "123456:SECRET_TG_BOT_TOKEN",
            "test_hmac_secret_value_32_bytes_min!",
            pw_hash,
        ):
            assert secret not in raw_txt
        assert summary.json()["ig_configured"] is True
        assert summary.json()["yt_configured"] is True

    eng.dispose()
