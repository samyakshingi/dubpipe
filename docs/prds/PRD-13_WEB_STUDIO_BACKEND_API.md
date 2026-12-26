# PRD-13: FlowRelay + DubPipe Web Studio — FastAPI Backend, Auth, SSE & Remote Access

## 1. Objective
Add a secure, lightweight, single-process **FastAPI backend** inside `flowrelay/` (`flowrelay/api/`) mounted directly inside `flowrelay/main.py` on `127.0.0.1:8080` so the upcoming Vite/React Web Studio (`PRD-14`) can manage every aspect of the pipeline remotely from PC or phone—**side-by-side with the active Telegram channel & Bot DM**:

1. **Password/PIN Auth & Remote-Access Hardening:**
   - Scrypt password hash (`STUDIO_UI_PASSWORD_HASH`) verified in constant time (`hmac.compare_digest`), signed `HttpOnly` / `SameSite=Lax` session cookie (`studio_session`), per-IP login rate limiting (`5` attempts / `15` min -> HTTP `429`), CSRF origin/header guard on mutating routes, and a CLI helper (`flowrelay.scripts.set_ui_password`) to generate hashes cleanly.
2. **Full Studio REST API (`/api/*`):**
   - **Jobs & Upload:** Paginated/filtered list, detail (merged SQLite + `dubpipe inspect --json` + `quality_report.json`), manual MP4 upload (chunked streaming write + multi-frame hash dedup -> enqueue), retry, delete/decline, and authenticated **HTTP 206 Byte Range** video streaming (`dubbed` / `raw` / `preview`).
   - **Review, Hybrid Script/Voice Edit & Re-dub:** Direct line edits, natural-language feedback edits, voice override, and Re-dub triggers (`gemini`, `speechify`, `full`) routed straight through the shared `DubPipeWorkerQueue`.
   - **Caption, Platform Toggles & Publishing:** Caption/hashtag edit, per-post `publish_instagram` / `publish_youtube` overrides, `Approve (IST)`, `Delay` (preset `+2h` or custom IST timestamp), `Post Now` (behind shared `publish_lock`), `Decline`, and copy-ready formatted caption.
   - **API Key Rotator & Quota Health:** Safe read-only SQLite URI (`mode=ro`) snapshot of `state/api_key_rotator.db` (masked SHA-256 fingerprints, cooldown countdowns, circuit-breaker status — zero raw secrets), `Reset Cooldowns` (via `DubPipeClient` -> `dubpipe keys reset`), and `Resume Paused Job` for `DUB_PAUSED_NO_KEYS`.
   - **Brands, Presets & Non-Secret Settings:** CRUD for `brands` (dubbing & platform presets), approved voice catalog list (from `configs/style_guides/voice_catalog.yaml` read-only), and read-only runtime health summary (tunnel reachability, Meta/YT configured flags, IST clock).
   - **Analytics Overview:** Aggregated Instagram Reels + YouTube Shorts KPIs, recent post metrics comparison, and manual analytics refresh trigger.
3. **Real-Time Live Updates (SSE):**
   - `GET /api/events` streaming lightweight JSON events (`job_updated`, `queue_changed`, `publish_completed`, `keys_changed`, `heartbeat`) with automatic cleanup on disconnect—keeps PC, phone, and Telegram changes synchronized.
4. **SPA Static Host + Optional Cloudflare Tunnel Ingress:**
   - Serves `flowrelay/web/dist/` cleanly with SPA fallback once `PRD-14` builds it (returns a helpful minimal JSON/HTML status if `dist/` is not built yet), keeping `127.0.0.1:8000` (`cloudflare_bridge.py`) dedicated to Meta's public `/media/` fetches.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** modify ANY files inside DubPipe (`src/dubpipe/`, `src/dubpipe_workers/`, `configs/`, `tests/`, `.venv/`, `.venvs/`). Keep DubPipe's entire `pytest` suite untouched and green.
- **DO NOT** write raw frontend UI code (`flowrelay/web/` React/Vite app) in this PRD—that belongs strictly to `PRD-14`.
- **DO NOT** run FastAPI in a separate OS process that bypasses `flowrelay/main.py`'s `DubPipeWorkerQueue`, `Semaphore(1)`, or `publish_lock`. Always mount `uvicorn.Server` as an async task inside `main.py` (with an optional standalone factory `create_app(ctx)` for offline `TestClient`/`AsyncClient` tests).
- **DO NOT** disable or remove Telegram channel ingestion or `StudioBot`. Both must remain operational and synced via SQLite + optional concise Telegram mirror notices when major actions (like `approve` / `postnow` / `decline`) originate from the Web UI.
- **DO NOT** expose raw API keys, tokens, bot credentials, or `.env` values through ANY endpoint—never return secret strings in `/api/settings`, `/api/keys`, or error responses.
- **DO NOT** allow editing `.env` secrets via the web API (settings editor covers DB `brands`, per-job overrides, and non-secret runtime metadata only).
- **DO NOT** allow writes to `state/api_key_rotator.db` directly from FlowRelay—read it strictly with `?mode=ro` URI and delegate resets to `DubPipeClient` (`dubpipe keys reset`).
- **DO NOT** make live Meta, YouTube, Telegram, or Gemini calls in `pytest` unit tests.

---

## 3. Inspection-First Step (Mandatory Before Editing)
Before writing any code, inspect exact current disk symbols across:
1. `flowrelay/main.py` (current task startup, shutdown event, scheduler jobs, `publish_lock`, `StudioBot`, `DubPipeWorkerQueue`)
2. `flowrelay/config/settings.py` and `flowrelay/requirements.txt` / `flowrelay/pyproject.toml`
3. `flowrelay/database/models.py` and `flowrelay/database/migrations.py` (exact columns on `Brand`, `Job`, `Post`, `PostPublication`, `DubRun`, `Analytics`, `EditingSession`)
4. `flowrelay/workers/dubpipe_client.py` and `flowrelay/workers/dubpipe_queue.py` (exact method names, `_inflight_job_ids`, queue depth, `on_review_ready` / `on_status_notify`)
5. `flowrelay/scheduler/cron_engine.py` and `flowrelay/scheduler/analytics_scraper.py`
6. `flowrelay/bot/studio_bot.py` (`send_admin_notice`, `send_approval_card`)
7. `state/api_key_rotator.db` schema (inspect table & column names read-only via `sqlite3` `mode=ro` + `sqlite_master` — do NOT guess column names!) and `src/dubpipe/cli.py` (`keys status` / `keys reset` flags)
8. `configs/style_guides/voice_catalog.yaml` (read-only structure so `/api/presets/voices` reads real approved voices and excludes `alec`)

---

## 4. Files to Create / Modify (Exact Manifest)

### Create
```text
flowrelay/scripts/set_ui_password.py           # CLI helper: prints scrypt hash + random session secret for root .env
flowrelay/api/__init__.py
flowrelay/api/deps.py                          # AppContext dataclass holding shared queue, locks, DB, publishers, event bus
flowrelay/api/events.py                        # Lightweight in-memory asyncio pub/sub EventBus for SSE (/api/events)
flowrelay/api/auth.py                          # scrypt verifier, HMAC session cookie, IP rate limiter, CSRF check
flowrelay/api/schemas.py                       # Pydantic v2 request/response DTOs for all /api/* routes
flowrelay/api/media_stream.py                  # Authenticated HTTP 206 Byte Range MP4 streaming helper
flowrelay/api/rotator_reader.py                # Strict read-only SQLite URI reader for state/api_key_rotator.db
flowrelay/api/routes/__init__.py
flowrelay/api/routes/auth_routes.py            # /api/auth/login, /api/auth/logout, /api/auth/me
flowrelay/api/routes/jobs_routes.py            # /api/jobs, upload, detail, video, feedback, redub, caption, publish, retry
flowrelay/api/routes/keys_routes.py            # /api/keys/status, /api/keys/reset, /api/keys/resume/{job_id}
flowrelay/api/routes/presets_routes.py         # /api/brands CRUD, /api/presets/voices, /api/settings/summary
flowrelay/api/routes/analytics_routes.py       # /api/analytics/overview, /api/analytics/posts, /api/analytics/refresh
flowrelay/api/app.py                           # FastAPI factory create_app(ctx), CORS, security headers, SPA fallback
flowrelay/tests/test_api_auth.py               # Auth, cookie flags, CSRF, IP rate-limit 429, secret redaction tests
flowrelay/tests/test_api_jobs_and_upload.py    # Upload+dedup, HTTP 206 range, edits, publish lock, IG/YT toggle tests
flowrelay/tests/test_api_keys_presets_analytics.py # RO rotator snapshot, reset call, brand CRUD, analytics, SSE tests

```

### Modify (Minimal, Scoped Edits Only)

* `flowrelay/requirements.txt` & `flowrelay/pyproject.toml`: Add `fastapi>=0.115.0`, `uvicorn[standard]>=0.32.0`, `python-multipart>=0.0.12`. Install into `flowrelay/venv` only (NOT DubPipe `.venv`).
* `flowrelay/config/settings.py`: Add Studio UI settings loaded from root `.env`:
* `STUDIO_UI_ENABLED: bool = True`
* `STUDIO_UI_HOST: str = "127.0.0.1"`
* `STUDIO_UI_PORT: int = 8080`
* `STUDIO_UI_PASSWORD_HASH: str = ""` (format `scrypt$n$r$p$salt_b64$hash_b64`)
* `STUDIO_UI_PASSWORD: str = ""` (optional plaintext dev fallback; hashed in memory at startup with a clear startup warning advising `set_ui_password`)
* `STUDIO_UI_SESSION_SECRET: str = ""` (if empty at startup, generate ephemeral `secrets.token_urlsafe(32)` and warn sessions reset on restart)
* `STUDIO_UI_SESSION_DAYS: int = 7`
* `STUDIO_UI_COOKIE_SECURE: str = "auto"` (`"true"` | `"false"` | `"auto"` checking `X-Forwarded-Proto == "https"` for tunnel vs localhost)
* `STUDIO_UI_ALLOWED_ORIGINS: list[str]` (comma-separated env var, default `["http://127.0.0.1:8080", "http://localhost:8080", "http://localhost:5173"]`)
* `STUDIO_UI_DIST_DIR: Path = FLOWRELAY_ROOT / "web" / "dist"`
* `STUDIO_UI_MAX_UPLOAD_MB: int = 500`
* `DUBPIPE_ROTATOR_DB_PATH: Path = REPO_ROOT / "state" / "api_key_rotator.db"`
* `DUBPIPE_VOICE_CATALOG_PATH: Path = REPO_ROOT / "configs" / "style_guides" / "voice_catalog.yaml"`


* `flowrelay/database/models.py` & `flowrelay/database/migrations.py`: Add optional per-post platform override columns on `posts` (via idempotent `ALTER TABLE` in `ensure_schema()`, nullable so `None` inherits from `brand`):
* `publish_instagram_override: Mapped[Optional[bool]]`
* `publish_youtube_override: Mapped[Optional[bool]]`


* `flowrelay/scheduler/cron_engine.py`: Honor `post.publish_instagram_override` / `post.publish_youtube_override` when non-`None` (falling back to `brand.publish_instagram` / `brand.publish_youtube`), and invoke an optional `on_state_change(event_type, payload)` hook.
* `flowrelay/workers/dubpipe_client.py`: Add `reset_keys(provider: str | None = None, model: str | None = None)` and `keys_status()` CLI wrappers (strictly list args, inspecting actual `dubpipe keys reset` flags first).
* `flowrelay/workers/dubpipe_queue.py`: Add optional `on_state_change` async callback emitted on queue enqueue/start/pause/complete/fail + helper `get_queue_snapshot()` (`inflight_job_ids`, `queued_count`, `max_concurrent`).
* `flowrelay/main.py`: Instantiate `EventBus` + `AppContext`, wire `on_state_change`, and run `uvicorn.Server` on `127.0.0.1:STUDIO_UI_PORT` as a managed async task with graceful shutdown (skipping cleanly if `STUDIO_UI_ENABLED=false`).
* `.env.example` & `flowrelay/.env.example`: Add blank placeholders ONLY for the new `STUDIO_UI_*` vars.

---

## 5. Detailed Contract Specifications

### 5.1 Security & Authentication (`flowrelay/api/auth.py`)

1. **Password Hashing (`set_ui_password.py` & `auth.py`):**
* Uses Python stdlib `hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)`.
* Stored format: `scrypt$16384$8$1$<salt_b64>$<dk_b64>`. Verified via `hmac.compare_digest`.
* If neither `STUDIO_UI_PASSWORD_HASH` nor `STUDIO_UI_PASSWORD` is configured, **fail closed**: `/api/auth/login` returns HTTP `503` (`"Studio UI password not configured in .env. Run: python -m flowrelay.scripts.set_ui_password"`). Never allow unauthenticated admin access!


2. **Signed Session Cookie (`studio_session`):**
* Payload JSON `{"sub": "admin", "iat": ts, "exp": ts + days*86400, "nonce": hex8}` base64url-encoded + `.` + HMAC-SHA256 signature using `STUDIO_UI_SESSION_SECRET`.
* Cookie flags: `httponly=True`, `samesite="lax"`, `path="/"`, `secure=is_secure` (respecting `STUDIO_UI_COOKIE_SECURE` / `X-Forwarded-Proto`).


3. **Per-IP Rate Limiter (`LoginRateLimiter`):**
* Keyed by `CF-Connecting-IP` header (only if present and trimmed) or `request.client.host`.
* Max **5 failed attempts** per sliding **15-minute** window -> HTTP `429` with `Retry-After` header. Cleared upon successful login.


4. **CSRF Protection:**
* Every mutating request (`POST`, `PUT`, `PATCH`, `DELETE`) except `/api/auth/login` requires **either** header `X-Requested-With: FlowRelayStudio` **or** a matching `Origin` in `STUDIO_UI_ALLOWED_ORIGINS` (plus valid `studio_session` cookie).


5. **Security Response Headers Middleware:**
* Adds `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, and `Cache-Control: no-store` on `/api/*` responses.



### 5.2 Endpoint Surface Map (`/api/*`)

| Method & Path | Auth | Behavior / Key Contract |
| --- | --- | --- |
| `GET /api/health` | Public | Returns minimal `{"status": "ok"}` (no job counts, paths, or secrets) |
| `POST /api/auth/login` | Public (rate-limited) | Body `{password}` -> sets `studio_session` cookie, returns `{authenticated: true, expires_at}` |
| `POST /api/auth/logout` | Public | Clears `studio_session` cookie |
| `GET /api/auth/me` | Required | Returns `{authenticated: true, expires_at, ist_now}` |
| `GET /api/events` | Required | **SSE stream** (`text/event-stream`): emits `connected`, `job_updated`, `queue_changed`, `publish_completed`, `keys_changed`, and `: keepalive` comment every 20s |
| `GET /api/jobs` | Required | Query: `status`, `brand_id`, `search`, `limit` (default 30, max 100), `offset`. Returns `{items, total, status_counts, queue}` |
| `POST /api/jobs/upload` | Required | Multipart upload (`file`, optional `brand_id`, `target_lang`, `style`, `voice`, `config_name`). Streams to `DOWNLOADS_DIR` enforcing `STUDIO_UI_MAX_UPLOAD_MB` (returns `413` if exceeded), validates video extension, runs multi-frame hash dedup (`409` with existing `job_id` if duplicate), creates `Job`/`Post`/`DubRun`, enqueues into `DubPipeWorkerQueue`, mirrors concise DM notice, returns `201` |
| `GET /api/jobs/{job_id}` | Required | Returns full job, post (including effective `publish_instagram` & `publish_youtube`), `dub_run`, `publications` (`instagram`, `youtube`), live `dubpipe inspect --json` segments & `quality_report` summary (gracefully returns cached DB data if workspace was GC'd) |
| `GET /api/jobs/{job_id}/video` | Required | Query `kind=dubbed |
| `POST /api/jobs/{job_id}/feedback` | Required | Body `{note}`. Calls `queue.enqueue_feedback_edit(job_id, note)` -> returns `{ok, change_summary, queued: true}` (or `400` / `409` on invalid voice `alec`, bad segment ID, or paused quota) |
| `POST /api/jobs/{job_id}/redub` | Required | Body `{mode: "gemini" |
| `PATCH /api/jobs/{job_id}/caption` | Required | Body `{headline?, caption?, hashtags?, publish_instagram?, publish_youtube?}`. Saves directly to SQLite (zero video work), clears stale `EditingSession` if present, emits `job_updated` |
| `POST /api/jobs/{job_id}/approve` | Required | Sets `JobStatus.APPROVED`, `review_status=APPROVED`, `approved_at=now_utc`, optional `publish_instagram`/`publish_youtube` overrides, emits event + optional Telegram mirror notice |
| `POST /api/jobs/{job_id}/post-now` | Required | Validates `status in {IN_REVIEW, APPROVED}`, sets `PUBLISHING_NOW`, schedules immediate background task under shared `publish_lock`, returns `202` |
| `POST /api/jobs/{job_id}/delay` | Required | Body `{hours?: int = 2, target_publish_time_ist?: str}`. Validates future timestamp, sets `APPROVED` + `target_publish_time` (converted to UTC) |
| `POST /api/jobs/{job_id}/decline` | Required | Sets `DECLINED`, cleans staged MP4 + preview proxy (matching `StudioBot` behavior), clears `EditingSession`, emits event |
| `POST /api/jobs/{job_id}/retry` | Required | Re-enqueues `FAILED_DUB` / `DUB_PAUSED_NO_KEYS` or resets `FAILED_PUBLISH` failed platform rows back to `APPROVED`/`PUBLISHING_NOW` safely (never re-uploading an already `PUBLISHED` platform!) |
| `GET /api/keys/status` | Required | Reads `state/api_key_rotator.db` strictly `mode=ro` + active `DUB_PAUSED_NO_KEYS` jobs -> returns masked key fingerprints, provider, model cooldowns (`cooldown_until`, remaining sec), failure counts, circuit-breaker status, and paused jobs list |
| `POST /api/keys/reset` | Required | Body `{provider?: str, model?: str}`. Invokes `DubPipeClient.reset_keys(...)` (never writes rotator DB directly!), emits `keys_changed` |
| `POST /api/keys/resume/{job_id}` | Required | Validates job is `DUB_PAUSED_NO_KEYS`, clears `pause_retry_at` to `now_utc`, triggers immediate `queue` resume (`caption_only` if `pause_stage=="caption"` else `resume`) |
| `GET /api/brands` | Required | Lists all `Brand` rows with job counts |
| `POST /api/brands` & `PATCH /api/brands/{brand_id}` | Required | Create / update brand (`brand_name`, `tone_prompt`, `dub_enabled`, `dub_config_path` restricted to `configs/*.yaml` without `..`, `dub_target_lang`, `dub_style`, `dub_voice`, `publish_instagram`, `publish_youtube`, `is_active`) |
| `GET /api/presets/voices` | Required | Parses `configs/style_guides/voice_catalog.yaml` read-only -> returns approved Gemini & Speechify voices + genres (asserting excluded voice `alec` is filtered out!) |
| `GET /api/settings/summary` | Required | **Non-secret** runtime flags only: `ist_now`, `ig_configured: bool`, `yt_configured: bool`, `tunnel_configured: bool`, `tunnel_reachable: bool |
| `GET /api/analytics/overview` | Required | Aggregated totals + recent 30 posts comparing Instagram vs YouTube Shorts (`views`, `reach`, `likes`, `comments`, `shares`, `saves`, `published_at`, `permalink`, `voice_used`, `genre_archetype`) |
| `POST /api/analytics/refresh` | Required | Triggers background `analytics_scraper` run (rate-limited to once per 5 min so Meta/YT quotas aren't spammed) |

### 5.3 Read-Only Rotator Reader (`flowrelay/api/rotator_reader.py`)

* Opens `settings.DUBPIPE_ROTATOR_DB_PATH` strictly via `sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5.0)`.
* Gracefully returns `{available: False, keys: [], cooldowns: [], note: "Rotator DB not created yet"}` if the file does not exist yet.
* Maps exact actual columns discovered during Section 3 inspection into clean Pydantic DTOs — explicitly stripping/omitting any field not matching fingerprint/status/timestamp metadata.

### 5.4 Static SPA Fallback (`flowrelay/api/app.py`)

* When `settings.STUDIO_UI_DIST_DIR / "index.html"` exists:
* Mount `/assets` -> `StaticFiles(directory=dist_dir / "assets")`.
* Any non-`/api/*` `GET` route serves the exact file if inside `dist_dir` (strict path-traversal check!), else `index.html` (React Router SPA fallback).


* When `dist/` does not exist yet (before `PRD-14` runs):
* `GET /` returns a clean minimal `200` status page (`"FlowRelay Studio API running — frontend not built yet (PRD-14)"`).



---

## 6. Unit & Integration Test Requirements (`flowrelay/tests/`)

All tests MUST run inside `flowrelay/venv` (`flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests`) completely offline in `< 20 seconds`:

1. `test_api_auth.py`:
* Protected endpoint without cookie -> `401`.
* Wrong password 5 times -> 6th attempt returns `429` with `Retry-After`.
* Valid login sets `HttpOnly`, `SameSite=Lax` cookie -> `/api/auth/me` returns `200`.
* Mutating `POST` with valid cookie but missing `X-Requested-With` and disallowed `Origin` -> `403` (CSRF guard).
* Tampered cookie signature -> `401`.
* Missing password config -> `/api/auth/login` fails closed with `503`.
* `/api/settings/summary` contains **zero** secret values/keys even when fake secrets exist in env.


2. `test_api_jobs_and_upload.py`:
* Multipart MP4 upload succeeds (`201`), creates `Job`/`Post`/`DubRun`, enqueues into mock queue; re-uploading identical MP4 returns `409` duplicate.
* Oversized upload (> limit) returns `413`.
* `GET /api/jobs/{id}/video?kind=dubbed` without cookie -> `401`; with cookie and `Range: bytes=0-99` -> **`206 Partial Content`** with exact 100 bytes and `Content-Range`; path traversal blocked.
* `POST /api/jobs/{id}/feedback` forwards direct & NL notes to `enqueue_feedback_edit`; invalid voice rejected cleanly.
* `PATCH /api/jobs/{id}/caption` updates caption, hashtags, and per-post `publish_instagram_override` / `publish_youtube_override`.
* `POST /api/jobs/{id}/post-now` respects shared `publish_lock` (cannot double-publish with concurrent tick).
* `POST /api/jobs/{id}/retry` on partial-publish failure keeps already-`PUBLISHED` platform untouched.


3. `test_api_keys_presets_analytics.py`:
* Creates a temp SQLite rotator DB matching the real inspected schema -> verifies `/api/keys/status` reads it strictly read-only (`mode=ro`) and exposes zero raw secrets.
* Verifies `/api/keys/reset` calls `DubPipeClient.reset_keys` (does not write DB directly).
* Verifies `/api/keys/resume/{job_id}` wakes a `DUB_PAUSED_NO_KEYS` job cleanly.
* Verifies `POST`/`PATCH /api/brands` validates `dub_config_path` against `..` traversal.
* Verifies `/api/presets/voices` excludes `alec`.
* Verifies `/api/analytics/overview` aggregates IG + YT metrics accurately and `/api/events` streams SSE frames properly.



---

## 7. Verification Gate (Definition of Done)

PRD-13 is complete ONLY when ALL of the following pass:

1. `flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests` passes **100%** (all PRD-09..12 tests + all new PRD-13 API tests).
2. **Zero DubPipe regressions:** `.venv/Scripts/pytest.exe -v` and `.venv/Scripts/ruff.exe check src tests` pass completely with `.venv` still strictly PyTorch-free.
3. `flowrelay/venv/Scripts/python.exe -m flowrelay.scripts.set_ui_password --help` (and generating a test hash) works cleanly without storing secrets anywhere tracked.
4. `flowrelay/venv/Scripts/python.exe -c "import flowrelay.api.app, flowrelay.main; print('ok')"` passes from repo root.
5. `SYSTEM_STATE.md` is updated: `PRD-13` marked `[x] COMPLETED` with exact FlowRelay + DubPipe test counts, exact `state/api_key_rotator.db` schema notes found during inspection, and `Next PRD to Execute` set to `docs/prds/PRD-14_WEB_STUDIO_REACT_UI.md`.