"""Offline tests for RO rotator reader, key reset, brand CRUD, voice catalog, analytics & SSE."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from flowrelay.api.app import create_app
from flowrelay.api.auth import CSRF_HEADER_VALUE
from flowrelay.api.deps import AppContext
from flowrelay.api.events import format_sse
from flowrelay.config.settings import load_settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import Analytics, DubRun, Job, JobStatus, MediaType, Post, PostPublication
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.scripts.set_ui_password import hash_password
from flowrelay.workers.dubpipe_client import DubPipeCommandResult
from flowrelay.workers.dubpipe_queue import DubPipeWorkerQueue


def _seed_rotator_db(db_path: Path) -> None:
    """Create temp SQLite rotator DB matching the real inspected schema."""
    now = datetime.now(timezone.utc)
    future_cd = (now + timedelta(minutes=5)).isoformat()
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            key_alias TEXT NOT NULL UNIQUE,
            key_fingerprint TEXT NOT NULL UNIQUE,
            quota_group TEXT,
            status TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK(status IN ('ACTIVE', 'INVALID', 'BILLING_EXHAUSTED', 'DISABLED')),
            last_error_code TEXT,
            last_error_msg TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE api_key_quotas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
            model_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK(status IN ('ACTIVE', 'COOLDOWN', 'EXHAUSTED')),
            requests_today INTEGER NOT NULL DEFAULT 0,
            tokens_today INTEGER NOT NULL DEFAULT 0,
            consecutive_errors INTEGER NOT NULL DEFAULT 0,
            last_used_at TEXT,
            cooldown_until TEXT,
            daily_reset_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(key_id, model_name)
        );
        CREATE TABLE api_key_leases (
            lease_id TEXT PRIMARY KEY,
            key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
            worker_id TEXT NOT NULL,
            model_name TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE key_usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id INTEGER REFERENCES api_keys(id) ON DELETE SET NULL,
            job_id TEXT,
            worker_id TEXT,
            provider TEXT NOT NULL,
            model_name TEXT NOT NULL,
            outcome TEXT NOT NULL,
            http_status INTEGER,
            latency_ms INTEGER,
            tokens_used INTEGER NOT NULL DEFAULT 0,
            error_detail TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    con.execute(
        "INSERT INTO api_keys (provider, key_alias, key_fingerprint, status, last_error_msg, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "gemini",
            "GEMINI_API_KEY_1",
            "abcdef1234567890fedcba",
            "ACTIVE",
            "error with AIzaSyFAKE_KEY_9999999999",
            now.isoformat(),
            now.isoformat(),
        ),
    )
    con.execute(
        "INSERT INTO api_key_quotas (key_id, model_name, status, requests_today, tokens_today, consecutive_errors, cooldown_until, updated_at) "
        "VALUES (1, 'gemini-3.8-flash', 'COOLDOWN', 4, 1200, 3, ?, ?)",
        (future_cd, now.isoformat()),
    )
    con.execute(
        "INSERT INTO key_usage_logs (key_id, job_id, provider, model_name, outcome, http_status, latency_ms, tokens_used, error_detail, created_at) "
        "VALUES (1, 'fr_1_hi', 'gemini', 'gemini-3.8-flash', 'TRANSIENT_ERROR', 503, 900, 0, 'Bearer secret_tok_abc', ?)",
        (now.isoformat(),),
    )
    con.commit()
    con.close()


class _FakeResetClient:
    def __init__(self) -> None:
        self.reset_calls: list[tuple[str, str | None]] = []

    async def reset_keys(self, alias_or_id: str, *, model=None, config_path=None) -> DubPipeCommandResult:
        del config_path
        self.reset_calls.append((alias_or_id, model))
        return DubPipeCommandResult(
            returncode=0,
            status="ok",
            stdout="Reset OK",
            stderr_tail="",
            parsed_json=None,
            elapsed_sec=0.05,
        )


@pytest.mark.asyncio
async def test_keys_ro_reset_resume_brands_voices_analytics_and_sse(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "kpa.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    rot_db = tmp_path / "api_key_rotator.db"
    _seed_rotator_db(rot_db)

    with sf() as db:
        # Paused job for /api/keys/resume/{job_id}
        j_paused = Job(source_platform="telegram_channel", status=JobStatus.DUB_PAUSED_NO_KEYS)
        db.add(j_paused)
        db.flush()
        db.add(Post(job_id=j_paused.job_id, media_type=MediaType.REEL, asset_paths=["a.mp4"]))
        db.add(
            DubRun(
                job_id=j_paused.job_id,
                dubpipe_job_id="fr_99_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                pause_stage="caption",
                pause_retry_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )

        # Published post with IG + YT analytics
        j_pub = Job(source_platform="web_studio", status=JobStatus.PUBLISHED)
        db.add(j_pub)
        db.flush()
        p_pub = Post(
            job_id=j_pub.job_id,
            media_type=MediaType.REEL,
            headline="Dual Analytics",
            asset_paths=["b.mp4"],
        )
        db.add(p_pub)
        db.flush()
        db.add(
            DubRun(
                job_id=j_pub.job_id,
                dubpipe_job_id="fr_100_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                voice_used="gemini_preset_fenrir",
                genre_archetype="what_if_explainer",
            )
        )
        db.add_all(
            [
                PostPublication(
                    post_id=p_pub.post_id,
                    platform="instagram",
                    status="PUBLISHED",
                    external_post_id="ig_1",
                    external_permalink="https://instagram.com/reel/1",
                ),
                PostPublication(
                    post_id=p_pub.post_id,
                    platform="youtube",
                    status="PUBLISHED",
                    external_post_id="yt_1",
                    external_permalink="https://youtube.com/shorts/1",
                ),
                Analytics(
                    post_id=p_pub.post_id,
                    platform="INSTAGRAM",
                    external_post_id="ig_1",
                    impressions=1200,
                    reach=950,
                    likes=110,
                    comments=12,
                    shares=8,
                    saves=25,
                ),
                Analytics(
                    post_id=p_pub.post_id,
                    platform="YOUTUBE",
                    external_post_id="yt_1",
                    impressions=3400,
                    reach=3400,
                    likes=240,
                    comments=18,
                ),
            ]
        )
        db.commit()
        paused_id = int(j_paused.job_id)

    fake_client = _FakeResetClient()
    queue = DubPipeWorkerQueue(session_factory=sf, client=fake_client, workspaces_dir=tmp_path / "ws")  # type: ignore[arg-type]
    fake_env = tmp_path / "empty.env"
    fake_env.write_text("", encoding="utf-8")
    cfg = replace(
        load_settings(env_file=fake_env, reset_warnings=True),
        STUDIO_UI_PASSWORD_HASH=hash_password("pin999"),
        STUDIO_UI_SESSION_SECRET="secret_for_kpa_tests_1234567890",
        STUDIO_UI_DIST_DIR=tmp_path / "nodist",
    )
    ctx = AppContext(
        session_factory=sf,
        queue=queue,
        client=fake_client,  # type: ignore[arg-type]
        config=cfg,
        rotator_db_path=rot_db,
        downloads_dir=tmp_path / "dl",
        media_serve_dir=tmp_path / "media_out",
        workspaces_dir=tmp_path / "ws",
    )
    app = create_app(ctx)
    headers = {"X-Requested-With": CSRF_HEADER_VALUE}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as ac:
        assert (await ac.post("/api/auth/login", json={"password": "pin999"})).status_code == 200

        # 1. Read-only rotator status exposes zero raw secrets & detects circuit breaker
        st = await ac.get("/api/keys/status")
        assert st.status_code == 200
        body = st.json()
        assert body["available"] is True
        assert body["keys"][0]["fingerprint_masked"] == "abcdef1234..."
        assert "AIzaSyFAKE_KEY_9999999999" not in st.text
        assert "secret_tok_abc" not in st.text
        assert body["cooldowns"][0]["circuit_breaker_open"] is True
        assert body["cooldowns"][0]["remaining_sec"] > 0
        assert body["paused_jobs"][0]["job_id"] == paused_id

        # 2. Reset delegates to DubPipeClient (never writes rotator DB directly)
        rst = await ac.post(
            "/api/keys/reset",
            json={"provider": "gemini", "model": "gemini-3.8-flash"},
            headers=headers,
        )
        assert rst.status_code == 200
        assert fake_client.reset_calls == [("GEMINI_API_KEY_1", "gemini-3.8-flash")]
        # Verify rotator DB row remained untouched (COOLDOWN) since reset is delegated
        con = sqlite3.connect(f"file:{rot_db.as_posix()}?mode=ro", uri=True)
        still_cd = con.execute("SELECT status FROM api_key_quotas WHERE id=1").fetchone()[0]
        con.close()
        assert still_cd == "COOLDOWN"

        # 3. Resume paused job enqueues caption_only
        res_p = await ac.post(f"/api/keys/resume/{paused_id}", headers=headers)
        assert res_p.status_code == 200
        assert res_p.json()["data"]["action"] == "caption_only"
        assert res_p.json()["data"]["enqueued"] is True

        # 4. Brand CRUD rejects `..` traversal in dub_config_path
        bad_b = await ac.post(
            "/api/brands",
            json={"brand_name": "evil", "dub_config_path": "../secret.yaml"},
            headers=headers,
        )
        assert bad_b.status_code == 400
        good_b = await ac.post(
            "/api/brands",
            json={
                "brand_name": "horror_channel",
                "dub_config_path": "configs/expressive_gemini.yaml",
                "publish_youtube": False,
            },
            headers=headers,
        )
        assert good_b.status_code == 201
        bid = good_b.json()["brand_id"]
        upd_b = await ac.patch(
            f"/api/brands/{bid}",
            json={"dub_voice": "Zubenelgenubi"},
            headers=headers,
        )
        assert upd_b.status_code == 200 and upd_b.json()["dub_voice"] == "Zubenelgenubi"

        # 5. Voices catalog filters out excluded voice `alec`
        voices = await ac.get("/api/presets/voices")
        assert voices.status_code == 200
        sp_names = [v["name"].lower() for v in voices.json()["voices"]["speechify"]]
        gem_names = [v["name"] for v in voices.json()["voices"]["gemini"]]
        assert "alec" not in sp_names
        assert "Fenrir" in gem_names

        # 6. Analytics overview aggregates IG + YT accurately
        ov = await ac.get("/api/analytics/overview")
        assert ov.status_code == 200
        ov_j = ov.json()
        assert ov_j["totals"]["instagram"]["likes"] == 110
        assert ov_j["totals"]["youtube"]["likes"] == 240
        assert ov_j["combined"]["views"] == 4600
        assert ov_j["combined"]["likes"] == 350

    # 7. EventBus SSE framing & fan-out + disconnect cleanup
    q = ctx.event_bus.subscribe()
    assert ctx.event_bus.subscriber_count == 1
    await ctx.event_bus.publish("job_updated", {"job_id": 42, "status": "APPROVED"})
    evt_type, payload = await asyncio.wait_for(q.get(), timeout=1.0)
    frame = format_sse(evt_type, payload)
    assert frame.startswith("event: job_updated\ndata: ")
    decoded = json.loads(frame.split("data: ", 1)[1].strip())
    assert decoded["job_id"] == 42 and decoded["status"] == "APPROVED"
    ctx.event_bus.unsubscribe(q)
    assert ctx.event_bus.subscriber_count == 0

    engine.dispose()
