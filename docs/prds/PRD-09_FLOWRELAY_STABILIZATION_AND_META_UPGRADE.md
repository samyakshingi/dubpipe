# PRD-09: FlowRelay Stabilization, Single-`.env` Unification & Meta Graph API Upgrade

## 1. Objective
Stabilize and modernize `flowrelay/` inside its own isolated virtual environment (`flowrelay/venv`) so it becomes a clean, importable, Windows-safe, Meta-compliant publishing engine ready for DubPipe subprocess wiring (`PRD-10`) and Telegram DM review/edits (`PRD-11`):

1. **Immediate Security Fix & Single Root `.env` Unification:**
   - Scrub all populated secret values from `flowrelay/.env.example` into blank placeholders.
   - Consolidate configuration onto **ONE single root `.env`** (`<repo_root>/.env`) via canonical `flowrelay/config/settings.py` (with logged fallback aliases for legacy names like `TUNNEL_URL`, `IG_USER_ID`, `IG_ACCESS_TOKEN`, `TG_ADMIN_CHAT_ID`) and eliminate every CWD-relative path.
2. **Clean Package Boundaries & Legacy Archival:**
   - Non-destructively move overlapping/broken legacy snapshots (`flowrelay/app/`, `flowrelay/telegram/`, `flowrelay/run_listener.py`, `flowrelay/feed_ingestor.py`, `flowrelay/scheduler.py`) into `flowrelay/_legacy_archive/` so only ONE clean v2 codebase remains active.
   - Make `flowrelay` a clean editable package inside `flowrelay/venv` (`flowrelay/pyproject.toml`), remove missing `shared.*` / `storage.*` imports, and uninstall deprecated `google-generativeai`.
3. **Hardened SQLite Schema & DubPipe-Ready Data Model:**
   - Honor `DATABASE_PATH` in `database/session.py` with `WAL`, `busy_timeout=30000`, `foreign_keys=ON`, and idempotent schema migration (`ensure_schema()`).
   - Add DubPipe-ready lifecycle states (`DUBBING`, `DUB_PAUSED_NO_KEYS`, `FAILED_DUB`, `PUBLISHING_NOW`), `brands` dubbing preset columns, `dub_runs` link table, `editing_sessions` table (survives restarts), and DB indexes (`posts.phash`, `posts.sha256_hash`, `jobs.status`).
4. **Multi-Frame Video Hashing (`utils/hashing.py`):**
   - Replace hardcoded `ss=1.0` single-frame hashing with 3-frame sampling (`10%`, `50%`, `90%` of video duration) + full-file SHA-256 so black intro frames or `<1s` clips never cause false duplicate collisions.
5. **Cloudflare Media Bridge & Real Meta Graph API `v26.0`+ Instagram Reels Publisher:**
   - Fix `publishers/cloudflare_bridge.py` (remove `shared.*` imports, honor `PORT_LOCAL_SERVER` and absolute `MEDIA_SERVE_DIR`, keep HTTP 206 Byte Range support, add safe unique-filename `stage_media_file()`).
   - Upgrade `publishers/instagram.py` from sunset `v20.0` (removed Sep 24, 2026) to configurable `META_GRAPH_API_VERSION` (default `v26.0`), **delete the `catbox.moe` public upload fallback completely**, implement full `publish_reel()` (container -> status poll -> publish -> permalink) and `fetch_analytics()` (fixing `analytics_scraper.py`'s `AttributeError`), with injectable `httpx.AsyncClient` for 100% offline unit tests.
6. **Real Scheduler Publish Wiring, IST Timezone & Safe GC (`scheduler/`):**
   - Fix `cron_engine.py` so `APPROVED` (within IST windows + 60m cooldown) and `PUBLISHING_NOW` (instant override bypassing IST window) actually call `InstagramPublisher.publish_reel()` with retry/DLQ (`FAILED_PUBLISH` after 3 tries).
   - Configure `AsyncIOScheduler(timezone=ZoneInfo("Asia/Kolkata"))`.
   - Protect `DUBBING`, `DUB_PAUSED_NO_KEYS`, and `PUBLISHING_NOW` jobs from `run_auto_expirer()` (6h) and `run_garbage_collector()` (24h).

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** modify ANY files inside DubPipe (`src/dubpipe/`, `src/dubpipe_workers/`, `configs/`, `tests/`, `.venv/`, `.venvs/`). DubPipe's `pytest` suite MUST remain untouched and 100% passing.
- **DO NOT** install FlowRelay dependencies into DubPipe's `.venv`, and do NOT install PyTorch into `flowrelay/venv`.
- **DO NOT** wire the Telethon channel listener to DubPipe (`PRD-10`) or rebuild the Telegram DM approval/edit UI (`PRD-11`) in this PRD. Keep this PRD strictly focused on stabilizing FlowRelay's config, DB, hashing, media server, Instagram publisher, and scheduler.
- **DO NOT** print, log, commit, or copy any real secret values from `.env` or `flowrelay/.env`.
- **DO NOT** make live Meta Graph API publish calls, open Cloudflare Tunnels, or start Telegram bots during unit tests. All tests MUST run 100% offline using `httpx.MockTransport` and temp SQLite DBs.
- **DO NOT** set `WindowsSelectorEventLoopPolicy` anywhere in active FlowRelay code (must keep Windows' default `ProactorEventLoop` so `PRD-10` can run `asyncio.create_subprocess_exec`).
- **DO NOT** keep any `catbox.moe` or third-party anonymous file hosting fallback anywhere in active code.

---

## 3. Inspection-First Step (Mandatory Before Editing)
Before editing or archiving files, inspect exact contents of:
1. `flowrelay/.env.example` (verify keys only—never print values—so we preserve exact key list as blank placeholders)
2. `flowrelay/config/settings.py`
3. `flowrelay/database/models.py` and `flowrelay/database/session.py`
4. `flowrelay/utils/hashing.py` and `flowrelay/utils/tunnel.py`
5. `flowrelay/publishers/base.py`, `flowrelay/publishers/cloudflare_bridge.py`, and `flowrelay/publishers/instagram.py`
6. `flowrelay/scheduler/cron_engine.py`, `flowrelay/scheduler/watchdog.py`, and `flowrelay/scheduler/analytics_scraper.py`

---

## 4. Files to Archive, Create & Modify (Exact Manifest)

### Archive (Move Non-Destructively via `git mv` / `shutil.move` into `flowrelay/_legacy_archive/`)
```text
flowrelay/app/                         -> flowrelay/_legacy_archive/app/
flowrelay/telegram/                    -> flowrelay/_legacy_archive/telegram/
flowrelay/run_listener.py              -> flowrelay/_legacy_archive/run_listener.py
flowrelay/feed_ingestor.py             -> flowrelay/_legacy_archive/feed_ingestor.py
flowrelay/scheduler.py                 -> flowrelay/_legacy_archive/scheduler.py
flowrelay/init.py                      -> flowrelay/_legacy_archive/init.py
flowrelay/init_db.py                   -> flowrelay/_legacy_archive/init_db.py
flowrelay/init_db_v2.py                -> flowrelay/_legacy_archive/init_db_v2.py

```

*(Do NOT delete `flowrelay/downloads/`, `flowrelay/sessions/`, `flowrelay/database/app.db`, `flowrelay/cloudflared.exe`, or `flowrelay/docs/`.)*

### Create

```text
flowrelay/__init__.py                          # Package marker
flowrelay/pyproject.toml                       # Clean editable package config for flowrelay/venv (no google-generativeai)
flowrelay/utils/logging_setup.py               # Replaces missing shared.logger with rotating file + console logger
flowrelay/database/migrations.py               # Idempotent ensure_schema() + ALTER TABLE migrations + default brand seed
flowrelay/tests/test_settings_and_env.py       # Tests canonical root .env resolution, alias fallback, path absoluteness
flowrelay/tests/test_db_migrations.py          # Tests WAL, busy_timeout, dub_runs, editing_sessions, brand seeding
flowrelay/tests/test_video_hashing.py          # Tests 3-frame video hashing (black intro safe!) + <1s fallback
flowrelay/tests/test_cloudflare_bridge.py      # Tests HTTP 206 Byte Range serving, staging & path-traversal protection
flowrelay/tests/test_instagram_publisher.py    # Offline MockTransport tests for v26.0 Reels container/poll/publish/analytics
flowrelay/tests/test_scheduler_and_gc.py       # Tests real publish callback, PUBLISHING_NOW, IST window, GC protection

```

### Modify (Scoped Updates Only)

* `flowrelay/.env.example`: Replace EVERY value with empty placeholder (`KEY=`) and align to canonical root `.env` names.
* `flowrelay/requirements.txt`: Remove deprecated `google-generativeai`; ensure `pytest`, `pytest-asyncio`, `httpx`, `pydantic`, `python-dotenv`, `sqlalchemy`, `apscheduler`, `python-telegram-bot`, `telethon`, `pillow`, `imagehash`, `tzdata` are cleanly listed.
* `flowrelay/config/settings.py`: Unified root `.env` loader + absolute paths + Meta/DubPipe settings.
* `flowrelay/database/models.py`: Remove broken `storage.db.db_manager` DeprecationWarning; widen `JobStatus` column to `String(32)`; add `DUBBING`, `DUB_PAUSED_NO_KEYS`, `FAILED_DUB`, `PUBLISHING_NOW`; add brand dubbing preset columns; add `DubRun` (`dub_runs`) and `EditingSession` (`editing_sessions`) ORM models + indexes.
* `flowrelay/database/session.py`: Use `settings.DATABASE_PATH` (overridable in tests), add `PRAGMA busy_timeout = 30000`, `WAL`, `foreign_keys = ON`, `synchronous = NORMAL`.
* `flowrelay/utils/hashing.py`: Multi-frame (10%, 50%, 90%) video perceptual hashing + SHA-256.
* `flowrelay/utils/tunnel.py`: Remove broken `shared.*` imports; read `settings.CLOUDFLARE_TUNNEL_URL` and `settings.PORT_LOCAL_SERVER`.
* `flowrelay/publishers/base.py`: Add `async def fetch_analytics(self, external_post_id: str) -> dict[str, Any]` and `PublishResult` dataclass (`external_post_id`, `permalink`, `raw_response`).
* `flowrelay/publishers/cloudflare_bridge.py`: Remove `shared.*` imports; serve strictly from `settings.MEDIA_SERVE_DIR` (plus read-only fallback to `settings.DOWNLOADS_DIR`), keep HTTP 206 Byte Range support, block `..` path traversal, add `stage_media_file(src_path, unique_filename)`.
* `flowrelay/publishers/instagram.py`: Remove `shared.*` imports and `catbox.moe` fallback; upgrade `v20.0` -> `settings.META_GRAPH_API_VERSION` (`v26.0`); implement `publish_reel()`, `publish_single_image()`, `publish_carousel()`, and `fetch_analytics()` using injectable `httpx.AsyncClient`.
* `flowrelay/scheduler/cron_engine.py`: Wire real `publish_callback` / `InstagramPublisher`, handle `PUBLISHING_NOW` (immediate bypass of IST window) vs `APPROVED` (IST window + 60m cooldown), increment `retry_count` and move to `FAILED_PUBLISH` on `>= 3` failures, use `ZoneInfo("Asia/Kolkata")`.
* `flowrelay/scheduler/watchdog.py`: Protect `DUBBING`, `DUB_PAUSED_NO_KEYS`, and `PUBLISHING_NOW` from auto-expiry (6h) and GC (24h); use absolute paths only.
* `flowrelay/scheduler/analytics_scraper.py`: Ensure clean compatibility with `InstagramPublisher.fetch_analytics()` and IST timezone.

---

## 5. Detailed Module & Contract Specifications

### 5.1 Unified Root `.env` & `flowrelay/config/settings.py`

Resolve paths strictly from `FLOWRELAY_ROOT = Path(__file__).resolve().parent.parent` and `REPO_ROOT = FLOWRELAY_ROOT.parent` (never `os.path.abspath("...")` against CWD!):

* Load `REPO_ROOT / ".env"` via `dotenv.load_dotenv(..., override=False)` (never auto-load `flowrelay/.env` unless explicitly opted in via `FLOWRELAY_ENV_FILE`).
* Helper `_env_with_alias(primary: str, legacy: str | None = None, default: str = "") -> str`: reads `primary` first; if unset and `legacy` is set, logs a one-time deprecation warning (`"Using legacy env var {legacy}; please standardize on {primary} in root .env"`) and returns it.
* Canonical settings fields:
* `TG_BOT_TOKEN`
* `TG_API_ID` (`int | None`), `TG_API_HASH` (`str`)
* `TG_ADMIN_CHAT_ID` (alias: `TG_ADMIN_USER_ID`)
* `FLOWRELAY_INGESTION_CHAT_ID` (our single private drop channel ID)
* `CLOUDFLARE_TUNNEL_URL` (alias: `TUNNEL_URL`)
* `INSTAGRAM_ACCOUNT_ID` (alias: `IG_USER_ID`)
* `META_ACCESS_TOKEN` (alias: `IG_ACCESS_TOKEN`)
* `META_GRAPH_API_VERSION` (default `"v26.0"`)
* `DATABASE_PATH` (default `FLOWRELAY_ROOT / "database" / "app.db"`; if env var is relative, resolve against `FLOWRELAY_ROOT`)
* `PORT_LOCAL_SERVER` (int, default `8000`)
* `DOWNLOADS_DIR` (default `FLOWRELAY_ROOT / "downloads"`)
* `MEDIA_SERVE_DIR` (default `FLOWRELAY_ROOT / "media_out"`)
* `SESSIONS_DIR` (default `FLOWRELAY_ROOT / "sessions"`)
* `LOGS_DIR` (default `FLOWRELAY_ROOT / "logs"`)
* `DUBPIPE_EXE` (default `REPO_ROOT / ".venv" / "Scripts" / "dubpipe.exe"` on Windows, `bin/dubpipe` on POSIX)
* `DUBPIPE_CONFIG_DEFAULT` (default `REPO_ROOT / "configs" / "expressive_gemini.yaml"`)
* `DUBPIPE_DEFAULT_LANG` (default `"hi"`)
* `DUBPIPE_DEFAULT_STYLE` (default `"light_hinglish"`)
* `DUBPIPE_MAX_CONCURRENT_JOBS` (int, default `1`)
* `IST_TIMEZONE = ZoneInfo("Asia/Kolkata")`
* `IST_MORNING_WINDOW = (8, 10)`, `IST_EVENING_WINDOW = (19, 22)`, `MIN_PUBLISH_COOLDOWN_MINUTES = 60`, `AUTO_EXPIRE_HOURS = 6`, `GC_RETENTION_HOURS = 24`.



### 5.2 Database Schema & Idempotent Migrations (`database/models.py`, `migrations.py`)

Preserve all existing v2 tables (`brands`, `jobs`, `posts`, `analytics`) and extend cleanly:

* **`JobStatus` (stored as `String(32)`):**
* `QUEUED`, `DUBBING`, `DUB_PAUSED_NO_KEYS`, `FAILED_DUB`, `IN_REVIEW`, `REGENERATE_REQUESTED`, `APPROVED`, `PUBLISHING_NOW`, `PUBLISHED`, `FAILED_PUBLISH`, `EXPIRED`, `DECLINED`.


* **`Brand` new columns (with safe SQLite `ALTER TABLE` defaults):**
* `dub_enabled: bool = True`
* `dub_config_path: str = "configs/expressive_gemini.yaml"`
* `dub_target_lang: str = "hi"`
* `dub_style: str = "light_hinglish"`
* `dub_voice: str = "auto"`


* **New `Post` column:**
* `external_permalink: str | None = None`


* **New `DubRun` table (`dub_runs`):**
* `dub_run_id` (PK autoinc), `job_id` (FK -> `jobs.job_id`, CASCADE, indexed), `dubpipe_job_id` (String(128), indexed), `dub_config` (String(255)), `target_lang` (String(16)), `voice_used` (String(64), nullable), `genre_archetype` (String(64), nullable), `output_mp4_path` (String(512), nullable), `staged_media_filename` (String(255), nullable), `qc_passed` (Boolean, nullable), `qc_summary_json` (JSON, nullable), `models_used` (String(255), nullable), `fallback_used` (Boolean, default False), `pause_retry_at` (DateTime, nullable), `error_log` (Text, nullable), `created_at`, `updated_at`.


* **New `EditingSession` table (`editing_sessions`):**
* `chat_id` (String(64) PK), `job_id` (FK -> `jobs.job_id`, CASCADE), `mode` (`String(32)`: `"caption"` | `"dub_feedback"`), `created_at` (DateTime).


* **`ensure_schema(engine)` (`migrations.py`):**
1. Calls `Base.metadata.create_all(engine)`.
2. Inspects existing SQLite columns via `PRAGMA table_info(...)` and runs safe `ALTER TABLE ... ADD COLUMN ...` for any missing columns on existing `brands` / `posts` tables.
3. Creates indexes `IF NOT EXISTS` on `posts(phash)`, `posts(sha256_hash)`, `jobs(status)`.
4. Seeds one default brand (`brand_name="default_hinglish"`, `tone_prompt="Engaging, punchy Hinglish storytelling reel"`, `dub_enabled=True`, `dub_target_lang="hi"`, `dub_style="light_hinglish"`, `dub_voice="auto"`, `is_active=True`) if `brands` table is empty.



### 5.3 Multi-Frame Video Hashing (`flowrelay/utils/hashing.py`)

* `compute_file_sha256(path: Path) -> str` (chunked 1 MB reads).
* `compute_media_hashes(path: Path) -> MediaHashes` (`sha256_hash`, `phash`, `dhash`, `frame_phashes: list[str]`):
* For images: standard `imagehash.phash` + `imagehash.dhash`.
* For videos (`.mp4`, `.mov`, `.avi`, `.mkv`, `.webm`, `.m4v`):
1. Probe exact duration via `ffprobe` (subprocess list args, never `shell=True`).
2. Compute 3 sample timestamps: `[0.10 * dur, 0.50 * dur, 0.90 * dur]` (if `dur < 1.5s`, fall back to `[max(0.0, dur * 0.5)]`).
3. Extract each frame cleanly via `ffmpeg -ss <ts> -i <path> -frames:v 1 -f image2pipe -vcodec png -` directly into memory (`PIL.Image.open(BytesIO(...))` — zero temp JPG clutter!).
4. Compute `phash` and `dhash` on the 50%-midpoint frame (primary `posts.phash` / `posts.dhash`) AND store a compact composite string `"h10:h50:h90"` (or fallback cleanly if a frame is completely solid black by preferring the highest-entropy non-black frame!).


* `are_video_hashes_duplicate(h1, h2, threshold: int = 5) -> bool`: compares multi-frame hashes cleanly so two different reels with identical black fade-in intros do NOT collide as duplicates.



### 5.4 Cloudflare Media Server (`flowrelay/publishers/cloudflare_bridge.py`)

* Pure local HTTP server serving `GET /media/<filename>` and `HEAD /media/<filename>` on `127.0.0.1:{settings.PORT_LOCAL_SERVER}`:
* Strict filename sanitization (`Path(filename).name == filename`, rejects `..`, `/`, `\`, null bytes with HTTP `400`/`403`).
* Resolves `<MEDIA_SERVE_DIR>/<filename>` first, then `<DOWNLOADS_DIR>/<filename>` read-only.
* Full **HTTP 206 Partial Content (`Range: bytes=start-end`)** support + `Accept-Ranges: bytes` + `Content-Type: video/mp4` (mandatory for Meta's cURL ingestion servers!).
* `GET /health` returning `200 {"status": "ok"}`.


* `stage_media_file(src_path: Path, unique_filename: str, media_serve_dir: Path | None = None) -> Path`:
* Creates `MEDIA_SERVE_DIR` if missing.
* Hardlinks `src_path` to `MEDIA_SERVE_DIR / unique_filename` (instant, zero disk bloat); falls back cleanly to `shutil.copy2` if across drives or Windows hardlink fails.
* Returns the staged `Path` and helper `build_public_media_url(unique_filename: str, tunnel_url: str) -> str` (validating `tunnel_url.startswith("https://")` and rejecting `localhost` / `127.0.0.1`!).



### 5.5 Upgraded `InstagramPublisher` (`flowrelay/publishers/instagram.py`)

* **Zero `catbox.moe`:** If `tunnel_url` is missing or not public `https://`, raise `ValueError("CLOUDFLARE_TUNNEL_URL must be a public HTTPS URL; refusing to upload unpublished media to third-party hosts.")`.
* **Host & Version Routing:**
* `api_version = settings.META_GRAPH_API_VERSION` (default `"v26.0"`).
* If `access_token.startswith("IGA")`: base host `f"https://graph.instagram.com/{api_version}"`, else `f"https://graph.facebook.com/{api_version}"`.


* **3-Step Reels Publish Flow (`publish_reel(video_url, caption, share_to_feed=True, cover_url=None)`):**
1. `POST /{ig_user_id}/media` with `media_type="REELS"`, `video_url`, `caption`, `share_to_feed`, `access_token` -> extracts `creation_id`.
2. Poll `GET /{creation_id}?fields=status_code,status` (configurable interval default 5s, max wait 300s):
* `FINISHED` -> break and publish.
* `IN_PROGRESS` -> continue polling.
* `ERROR` or `EXPIRED` -> raise `RuntimeError` with exact Meta error payload.


3. `POST /{ig_user_id}/media_publish` with `creation_id`, `access_token` -> extracts `media_id`.
4. Best-effort `GET /{media_id}?fields=permalink` -> returns `PublishResult(external_post_id=media_id, permalink=permalink, raw_response=...)`.


* **Implemented `fetch_analytics(external_post_id: str)`:**
* Calls `GET /{external_post_id}?fields=like_count,comments_count,media_product_type` + `GET /{external_post_id}/insights?metric=reach,saved,shares,views` (gracefully handling Meta permission/metric differences without crashing `analytics_scraper.py`) and returns a normalized dict matching the `analytics` table columns.


* Accepts optional `http_client: httpx.AsyncClient | None = None` for deterministic offline unit testing.

### 5.6 Real Publish Tick, Instant Override & Safe GC (`scheduler/cron_engine.py`, `watchdog.py`)

* **`cron_engine.py`:**
* `async def publish_job_now(session, job_id: int, publisher: BasePublisher, tunnel_url: str) -> PublishResult`:
* Loads `Job` + `Post` (+ latest `DubRun` if present).
* Resolves media URL from `dub_run.staged_media_filename` (if dubbed) or staged `post.asset_paths[0]`.
* Calls `await publisher.publish_reel(...)` (or `publish_single_image` / `publish_carousel` per `post.media_type`).
* On success: sets `job.status = JobStatus.PUBLISHED`, stores `post.external_post_id` and `post.external_permalink`, commits atomically.
* On failure: increments `job.retry_count`, records `job.error_log` (redacting any `access_token`!), sets `JobStatus.FAILED_PUBLISH` if `retry_count >= 3` else returns to `APPROVED` for retry.


* `async def run_scheduler_tick(session, publisher, tunnel_url, now_ist: datetime | None = None)`:
1. **Priority 1 (`PUBLISHING_NOW`):** Immediately publishes any job marked `PUBLISHING_NOW` (bypasses IST engagement window and cooldown — powers your Telegram `⚡ Post Now` button!).
2. **Priority 2 (`APPROVED`):** Checks `now_ist` is inside `08:00–10:00` or `19:00–22:00 IST` (unless `post.target_publish_time <= now_ist`), enforces `MIN_PUBLISH_COOLDOWN_MINUTES = 60` since last `PUBLISHED` job, and publishes at most **1** scheduled job per tick via `publish_job_now(...)`.




* **`watchdog.py`:**
* `PROTECTED_STATUSES = {JobStatus.DUBBING, JobStatus.DUB_PAUSED_NO_KEYS, JobStatus.PUBLISHING_NOW, JobStatus.APPROVED}` — NEVER expired by `run_auto_expirer()` and NEVER deleted by `run_garbage_collector()`!
* `run_auto_expirer()` only expires `IN_REVIEW` jobs older than `AUTO_EXPIRE_HOURS = 6`.
* `run_garbage_collector()` only cleans `PUBLISHED`, `DECLINED`, `EXPIRED` jobs older than `GC_RETENTION_HOURS = 24` (removing FlowRelay downloads + staged `MEDIA_SERVE_DIR` file, leaving DubPipe workspaces intact until PRD-10/11 explicitly opts into workspace cleanup).



---

## 6. Unit & Integration Test Requirements (`flowrelay/tests/`)

All tests MUST run inside **`flowrelay/venv`** (`flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests`) completely offline in `< 10 seconds`:

1. `test_settings_and_env.py`:
* Verifies root `.env` loading, alias fallback (`TUNNEL_URL` -> `CLOUDFLARE_TUNNEL_URL`, `IG_USER_ID` -> `INSTAGRAM_ACCOUNT_ID`, `TG_ADMIN_USER_ID` -> `TG_ADMIN_CHAT_ID`), absolute path resolution regardless of `os.chdir(tmp_path)`, and asserts `flowrelay/.env.example` contains **zero populated values**.


2. `test_db_migrations.py`:
* Runs `ensure_schema()` twice (proving idempotency) on a temp SQLite DB, verifies `PRAGMA journal_mode == "wal"`, `PRAGMA busy_timeout == 30000`, `PRAGMA foreign_keys == 1`, default brand seed (`default_hinglish`), `DubRun` + `EditingSession` CRUD, and all new `JobStatus` enum values.


3. `test_video_hashing.py`:
* Uses real `ffmpeg` CLI to generate two distinct 3-second synthetic MP4s that share an identical 1.2-second solid black intro followed by different colored/patterned middles -> asserts `compute_media_hashes()` produces **different** multi-frame hashes (`are_video_hashes_duplicate == False`) while identical videos match (`True`).


4. `test_cloudflare_bridge.py`:
* Starts local media server on an ephemeral port (`port=0`), stages a dummy MP4 via `stage_media_file()`, verifies `GET /health` -> `200`, `GET /media/<name>` with `Range: bytes=0-99` -> **`206 Partial Content`** with exact 100 bytes and `Content-Range` header, and `GET /media/../../.env` -> `400`/`403`/`404` (path traversal blocked).


5. `test_instagram_publisher.py`:
* Uses `httpx.MockTransport`:
* Verifies URLs hit `/v26.0/` (NEVER `v20.0`), routes `IGA*` tokens to `graph.instagram.com` and `EA*` tokens to `graph.facebook.com`.
* Verifies full 3-step Reels flow (`POST /media` -> `IN_PROGRESS` -> `FINISHED` -> `POST /media_publish` -> `GET /permalink`).
* Verifies `ERROR` status raises cleanly.
* Verifies `http://localhost:8000/...` raises `ValueError` (proving `catbox.moe` fallback is gone!).
* Verifies `fetch_analytics()` returns normalized metrics dict without raising `AttributeError`.




6. `test_scheduler_and_gc.py`:
* Verifies `run_scheduler_tick()` actually invokes mock `InstagramPublisher.publish_reel()` (no more fake `PUBLISHED` flip!), respects IST windows (`09:00 IST` publishes, `14:00 IST` holds), enforces 60m cooldown, lets `PUBLISHING_NOW` bypass IST window immediately, and sends 3x failed jobs to `FAILED_PUBLISH`.
* Verifies `watchdog.py` NEVER expires or deletes files for `DUBBING`, `DUB_PAUSED_NO_KEYS`, or `PUBLISHING_NOW` jobs even when timestamps are 48 hours old.



---

## 7. Verification Gate (Definition of Done)

PRD-09 is complete ONLY when ALL of the following pass:

1. `flowrelay/.env.example` has zero populated secret values (verified by test).
2. `flowrelay/venv` has editable `flowrelay` installed and `google-generativeai` removed (`flowrelay/venv/Scripts/python.exe -c "import flowrelay.config.settings, flowrelay.publishers.instagram, flowrelay.publishers.cloudflare_bridge, flowrelay.scheduler.cron_engine, flowrelay.scheduler.watchdog; print('imports ok')"` passes from repo root!).
3. `flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests` passes **100%** of all new PRD-09 tests offline.
4. **Zero DubPipe regressions:** `.venv/Scripts/pytest.exe -v` passes 100% of DubPipe's tests (`108+`) and `.venv/Scripts/ruff.exe check src tests` is clean, with `.venv` still strictly PyTorch-free.
5. `SYSTEM_STATE.md` is updated: `PRD-09` marked `[x] COMPLETED` with exact FlowRelay + DubPipe test counts, and `Next PRD to Execute` set to `docs/prds/PRD-10_TELETHON_TO_DUBPIPE_WORKER.md`.