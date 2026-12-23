# PRD-10: Telethon Drop-Channel Ingestion -> Async DubPipe Subprocess Queue & Quota Auto-Resume

## 1. Objective
Connect FlowRelay's private Telegram drop channel (`FLOWRELAY_INGESTION_CHAT_ID`) end-to-end to DubPipe's CLI engine inside `flowrelay/venv` on Windows' default **`ProactorEventLoop`**, creating a resilient, GPU-safe, zero-OOM background processing pipeline:

1. **Private Channel Video Ingestion (`flowrelay/ingestion/channel_listener.py`):**
   - Run **Telethon MTProto** watching ONLY `settings.FLOWRELAY_INGESTION_CHAT_ID` (supports both compressed Telegram videos AND uncompressed "Send as File" `.mp4`/`.mov`/`.mkv` documents up to **2 GB**, eliminating the Bot API's 20 MB download cap).
   - Download into absolute `settings.DOWNLOADS_DIR/raw_{timestamp}_{msg_id}{ext}`, run PRD-09's multi-frame video hashing + SHA-256 deduplication against `posts`, and skip duplicates cleanly without wasting GPU or Gemini quota.
   - Support optional lightweight drop-channel caption directives (`lang: mr`, `voice: Orus`, `style: conversational`), defaulting cleanly to the active brand's settings (`hi`, `auto`, `light_hinglish`).
   - Create `Job(status=QUEUED)`, `Post(media_type=REEL)`, and `DubRun` rows atomically in SQLite, then hand off `job_id` to the async DubPipe queue.
2. **Async DubPipe Subprocess Client (`flowrelay/workers/dubpipe_client.py`):**
   - Pure async wrapper around `.venv\Scripts\dubpipe.exe` using `asyncio.create_subprocess_exec` (strictly list-args, zero `shell=True`, secret-redacted stderr logging).
   - Wraps the exact PRD-08 CLI contract: `run`, `resume`, `inspect --json`, `caption --json`, and `apply-feedback --json`, cleanly mapping exit code `0` (success), **`75` (`paused_no_keys`)**, and non-zero errors.
3. **Single-Slot GPU Queue & Lifecycle Orchestrator (`flowrelay/workers/dubpipe_queue.py`):**
   - Guards all DubPipe runs behind an **`asyncio.Semaphore(settings.DUBPIPE_MAX_CONCURRENT_JOBS)`** (default `1`) so dropping 3–5 reels into the channel queues them sequentially without OOMing the 4 GB VRAM GPU.
   - Executes the full automated post-ingest chain per job:
     `dubpipe run` (or `resume`) -> `dubpipe inspect --json` -> `dubpipe caption --json` (shared `api_key_rotator.db`!) -> `stage_media_file()` into `MEDIA_SERVE_DIR/job{id}_{dubpipe_job_id}_{lang}.mp4` -> persist `Post` (headline, caption, hashtags) & `DubRun` (voice, genre, QC badge, models used) -> transition `Job` to `IN_REVIEW` -> fire injectable `on_review_ready(job_id)` callback (wired to the DM approval card in `PRD-11`).
   - **Quota Pause (`exit 75`) & Auto-Resume:** If either `dubpipe run/resume` OR `dubpipe caption` exits `75`, persists `JobStatus.DUB_PAUSED_NO_KEYS` and `DubRun.pause_retry_at` (from `pause_state.next_retry_at` or `now + 15 min` fallback), notifies admin DM via `on_status_notify`, and lets a periodic APScheduler tick (`poll_paused_dub_jobs`) automatically re-enqueue `dubpipe resume` once `now_utc >= pause_retry_at` (skipping straight to `caption` if dubbing already completed!).
   - **Startup Recovery:** On startup, scans SQLite for interrupted `DUBBING` or `QUEUED` jobs (plus due `DUB_PAUSED_NO_KEYS` jobs) and re-enqueues them safely using `dubpipe resume` so crashes/reboots never strand reels.
   - **PRD-11 Ready Hooks:** Exposes `enqueue_feedback_edit(job_id, note)` (`apply-feedback --json` -> `resume`) and `enqueue_redub(job_id, config_path=None, voice=None, force_stage="synthesize")` so `PRD-11` only builds the Telegram DM UI and invokes these methods.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** modify ANY files inside DubPipe (`src/dubpipe/`, `src/dubpipe_workers/`, `configs/`, `tests/`, `.venv/`, `.venvs/`). DubPipe's test suite MUST stay untouched and 100% green.
- **DO NOT** install DubPipe dependencies or PyTorch into `flowrelay/venv`, and do NOT import `dubpipe` as a Python package inside `flowrelay/`—communicate strictly via subprocess CLI + JSON (`inspect --json`, `caption --json`, `apply-feedback --json`).
- **DO NOT** set `WindowsSelectorEventLoopPolicy` anywhere in `flowrelay/`. Assert/preserve Windows' default `ProactorEventLoop` so `asyncio.create_subprocess_exec` works reliably.
- **DO NOT** build the full interactive Telegram DM Approval Card, inline buttons, edit conversation handler, or Instagram instant/scheduled live bot UI (`PRD-11`). In this PRD, provide clean async notification callbacks (`on_review_ready`, `on_status_notify`) with a minimal plain-text Bot DM notifier fallback for smoke testing.
- **DO NOT** use deprecated `flowrelay/utils/ai_generator.py` or `gemini-1.5-flash` for reel captions—all reel captions MUST go through `dubpipe caption` so FlowRelay shares DubPipe's `state/api_key_rotator.db`.
- **DO NOT** make live Telegram, Telethon, Meta, or Gemini API calls inside `pytest` unit tests. All unit tests MUST run 100% offline with mocked Telethon events and a fake subprocess CLI script.
- **DO NOT** print or log `TG_BOT_TOKEN`, `TG_API_HASH`, `GEMINI_API_KEY*`, or `META_ACCESS_TOKEN`.

---

## 3. Inspection-First Step (Mandatory Before Writing Code)
Before creating or modifying any file, inspect exact current symbols in:
1. `flowrelay/config/settings.py` (exact setting names for `FLOWRELAY_INGESTION_CHAT_ID`, `DUBPIPE_EXE`, `DUBPIPE_CONFIG_DEFAULT`, `DOWNLOADS_DIR`, `MEDIA_SERVE_DIR`, `SESSIONS_DIR`)
2. `flowrelay/database/models.py`, `flowrelay/database/session.py`, and `flowrelay/database/migrations.py` (`Job`, `Post`, `Brand`, `DubRun`, `JobStatus`, `MediaType`)
3. `flowrelay/utils/hashing.py` (`compute_media_hashes`, `are_video_hashes_duplicate`)
4. `flowrelay/publishers/cloudflare_bridge.py` (`stage_media_file`)
5. `flowrelay/scheduler/watchdog.py` (`PROTECTED_STATUSES` — confirm `JobStatus.QUEUED` is also protected)
6. `flowrelay/ingestion/telethon_scraper.py` (existing Telethon session & event patterns)
7. `src/dubpipe/cli.py` (read-only verification of exact CLI flags for `run`, `resume`, `inspect --json`, `caption --json`, `apply-feedback --json`, and `EXIT_PAUSED_NO_KEYS = 75`)

---

## 4. Files to Create / Modify (Exact Manifest)

### Create
```text
flowrelay/workers/__init__.py
flowrelay/workers/dubpipe_client.py            # Async subprocess wrapper for DubPipe CLI (exit 0 / 75 / error)
flowrelay/workers/dubpipe_queue.py             # Semaphore(1) GPU queue, pause/auto-resume, recovery, edit/redub hooks
flowrelay/ingestion/channel_listener.py        # Telethon MTProto single-channel listener + dedup + directive parser
flowrelay/run_worker_smoke.py                  # Lightweight standalone runner (Telethon + DubPipe queue + DM ping) for PRD-10 smoke test
flowrelay/tests/fixtures/fake_dubpipe_cli.py   # Offline fake CLI script simulating exit 0, exit 75, caption, feedback & errors
flowrelay/tests/test_dubpipe_client.py         # Subprocess client tests (exit 0, exit 75, timeout, stderr redaction)
flowrelay/tests/test_dubpipe_queue.py          # Semaphore(1) serialization, pause->auto-resume, crash recovery, feedback->resume
flowrelay/tests/test_channel_listener.py       # Video + Document MP4 accept, non-video ignore, dedup skip, caption directives

```

### Modify (Minimal, Scoped Edits Only)

* `flowrelay/config/settings.py`: Add optional defaults if missing:
* `DUBPIPE_SUBPROCESS_TIMEOUT_SEC: int = 2400` (40 min safety ceiling per reel)
* `DUB_PAUSE_FALLBACK_RETRY_MINUTES: int = 15`
* `DUB_POLL_INTERVAL_SECONDS: int = 60`


* `flowrelay/scheduler/watchdog.py`: Ensure `JobStatus.QUEUED` is included inside `PROTECTED_STATUSES` alongside `DUBBING`, `DUB_PAUSED_NO_KEYS`, `PUBLISHING_NOW`, and `APPROVED` (never expire or GC queued reels).
* `flowrelay/database/models.py` & `flowrelay/database/migrations.py`: Add nullable `pause_stage: Mapped[Optional[str]]` (`String(32)`, e.g. `"dub"` | `"caption"`) to `DubRun` (idempotent `ALTER TABLE` in `ensure_schema()`) so quota-paused caption calls resume directly at `caption` without re-invoking `dubpipe resume`.

---

## 5. Detailed Module & Contract Specifications

### 5.1 Drop-Channel Ingestion (`flowrelay/ingestion/channel_listener.py`)

Watches **ONLY** `settings.FLOWRELAY_INGESTION_CHAT_ID` using Telethon (`TelegramClient(str(settings.SESSIONS_DIR / "listener_client"), settings.TG_API_ID, settings.TG_API_HASH)`).

1. **Chat ID Normalization (`parse_chat_id(raw: str) -> int | str`):**
* If `raw.strip().lstrip("-").isdigit()`: convert to `int` (preserves `-100...` private channel IDs).
* Else strip leading `@` for username lookup.
* Raise clear `ValueError` at startup if `FLOWRELAY_INGESTION_CHAT_ID` is empty.


2. **Accepted Video Media Check (`extract_video_attachment(message) -> tuple[bool, str]`):**
* Accept standard Telegram videos (`message.video is not None`, default ext `.mp4`).
* Accept uncompressed **Document uploads** (`message.document is not None`) IF `mime_type` starts with `"video/"` OR attached filename suffix (case-insensitive) is in `{".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}`.
* Ignore text-only messages, photos, stickers, and non-video documents cleanly (log `INFO` and return).


3. **Optional Drop-Channel Caption Directives (`parse_drop_directives(caption: str | None) -> DropDirectives`):**
* Deterministically parse optional key-value overrides from the channel message caption (case-insensitive):
* `lang: hi|mr|ta`
* `voice: <voice_name>`
* `style: light_hinglish|conversational|pure_native`
* `config: <yaml_filename>` (resolved strictly under `REPO_ROOT / "configs"` — reject path traversal `..`!)


* Unspecified fields inherit from the active default `Brand` row in SQLite.


4. **Download, Deduplicate & Persist (`ingest_channel_message(event_or_msg, session_factory, queue, notify_cb)`):**
* Ensure `settings.DOWNLOADS_DIR` exists; download cleanly via Telethon (`await message.download_media(file=str(target_path))` — supports up to 2 GB).
* Compute `hashes = await asyncio.to_thread(compute_media_hashes, target_path)` (never block the event loop!).
* **Duplicate Check:** Query `posts` joined with `jobs` where `jobs.status NOT IN (DECLINED, FAILED_DUB)`:
* Match on exact `sha256_hash` OR `are_video_hashes_duplicate(hashes, existing_post, threshold=5)`.
* If duplicate: delete `target_path`, log warning, call `await notify_cb(f"⚠️ Duplicate reel skipped (matches Job #{existing.job_id}).")`, and return `None`.


* **Atomic DB Creation:**
* Load active default `Brand` (ensuring `ensure_schema()` seeded `default_hinglish`).
* Create `Job(brand_id=brand.brand_id, source_platform="telegram_channel", source_url=f"tg://channel/{chat_id}/{msg_id}", raw_content={"channel_id": chat_id, "message_id": msg_id, "directives": ...}, status=JobStatus.QUEUED)`.
* Create `Post(job_id=job.job_id, brand_id=brand.brand_id, media_type=MediaType.REEL, asset_paths=[str(target_path)], sha256_hash=hashes.sha256_hash, phash=hashes.phash, dhash=hashes.dhash, review_status=ReviewStatus.PENDING)`.
* Create `DubRun(job_id=job.job_id, dubpipe_job_id=f"fr_{job.job_id}_{target_lang}", dub_config=resolved_config, target_lang=target_lang)`.
* Commit atomically.


* Notify admin DM (`📥 Reel received (Job #{job_id}) — queued for {target_lang} dubbing.`) and call `await queue.enqueue_job(job.job_id)`.



### 5.2 Async DubPipe CLI Client (`flowrelay/workers/dubpipe_client.py`)

* Defines `EXIT_PAUSED_NO_KEYS = 75`.
* `DubPipeCommandResult` (dataclass): `returncode: int`, `status: Literal["ok", "paused_no_keys", "error"]`, `stdout: str`, `stderr_tail: str`, `parsed_json: dict[str, Any] | None`, `elapsed_sec: float`.
* `DubPipeClient`:
* Constructor accepts `executable: list[str]` (default `[str(settings.DUBPIPE_EXE)]`, overridable in tests with `[sys.executable, str(fake_cli_script)]`), `cwd: Path = settings.REPO_ROOT`, `timeout_sec: int = settings.DUBPIPE_SUBPROCESS_TIMEOUT_SEC`.
* `_exec(args: list[str], expect_json: bool = False) -> DubPipeCommandResult`:
* Runs `await asyncio.create_subprocess_exec(*self.executable, *args, cwd=str(self.cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)`.
* Awaits `asyncio.wait_for(proc.communicate(), timeout=self.timeout_sec)`; on `TimeoutError`, kills subprocess cleanly (`proc.kill(); await proc.wait()`) and returns `status="error"` with timeout message.
* Redacts any potential token/key patterns (`AIza...`, `Bearer ...`, `x-goog-api-key`) from `stderr_tail` (last 2000 chars).
* Maps `returncode == 0` -> `"ok"`, `returncode == 75` -> `"paused_no_keys"`, else `"error"`.
* When `expect_json=True` and `stdout.strip()` is present: parses JSON cleanly (tolerating non-JSON error output gracefully without throwing unhandled `JSONDecodeError`).


* Concrete async methods matching PRD-08's exact CLI surface:
* `run_dub(input_video: Path, dubpipe_job_id: str, config_path: Path, target_lang: str, style: str, voice: str | None = None) -> DubPipeCommandResult`
* Always passes `--confirm-consent` (single-user private channel pipeline) and passes `--voice <voice>` ONLY when `voice` is set and `voice.lower() != "auto"`.


* `resume_dub(dubpipe_job_id: str, config_path: Path, voice: str | None = None, force_stage: str | None = None) -> DubPipeCommandResult`
* `inspect_job(dubpipe_job_id: str, config_path: Path | None = None) -> DubPipeCommandResult` (`inspect <id> --json`)
* `generate_caption(dubpipe_job_id: str, brand_tone: str | None, config_path: Path) -> DubPipeCommandResult` (`caption <id> --brand-tone ... --json`)
* `apply_feedback(dubpipe_job_id: str, note: str, config_path: Path) -> DubPipeCommandResult` (`apply-feedback <id> --note <note> --json`)





### 5.3 Single-Slot GPU Queue & Auto-Resume Orchestrator (`flowrelay/workers/dubpipe_queue.py`)

`DubPipeWorkerQueue`:

* Holds:
* `self._gpu_semaphore = asyncio.Semaphore(settings.DUBPIPE_MAX_CONCURRENT_JOBS)` (default `1` — strict GPU lock!)
* `self._queue: asyncio.Queue[QueueTask]` (`QueueTask`: `job_id`, `action`: `"run" | "resume" | "caption_only" | "feedback" | "redub"`, optional `note`, `voice`, `config_path`, `force_stage`)
* `self._inflight_job_ids: set[int]` (deduplicates accidental double-enqueues of the same `job_id`)
* Injectable async hooks:
* `on_review_ready: Callable[[int], Awaitable[None]] | None` (called as soon as a job reaches `IN_REVIEW` with staged MP4 + caption)
* `on_status_notify: Callable[[str], Awaitable[None]] | None` (sends concise status updates to `TG_ADMIN_CHAT_ID`)





**Core Execution Flow (`_process_task(task)` under `async with self._gpu_semaphore:`):**

1. **Stage A — Dubbing (`run` / `resume` / `redub`):** (skipped if `task.action == "caption_only"`)
* Set `Job.status = JobStatus.DUBBING`, commit.
* If `task.action == "run"` and `workspaces/{dubpipe_job_id}/manifest.json` does NOT exist -> call `client.run_dub(...)`; otherwise call `client.resume_dub(...)` (makes crash recovery automatic!).
* If `result.status == "paused_no_keys"`:
* Call `inspect_job()` to read `pause_state.next_retry_at` (fallback: `now_utc + DUB_PAUSE_FALLBACK_RETRY_MINUTES`).
* Update `Job.status = JobStatus.DUB_PAUSED_NO_KEYS`, `DubRun.pause_stage = "dub"`, `DubRun.pause_retry_at = next_retry_at`, commit.
* Notify DM: `⏸️ Job #{job_id} paused (API quota reached). Auto-resuming at {ist_time} IST.`
* Return cleanly (slot freed!).


* If `result.status == "error"`:
* Update `Job.status = JobStatus.FAILED_DUB`, `Job.error_log` + `DubRun.error_log = result.stderr_tail`, commit.
* Notify DM: `❌ Job #{job_id} dubbing failed. Check logs / inspect fr_{job_id}_{lang}.`
* Return cleanly.




2. **Stage B — Inspect & Stage Lossless Output MP4:**
* Call `insp = await client.inspect_job(dub_run.dubpipe_job_id, config_path)`.
* Extract `output_video`, `voice_used`, `genre_archetype`, `models_used`, `qc_passed`, `qc_warnings` from `insp.parsed_json`.
* Validate `Path(output_video).exists()`.
* Stage into `MEDIA_SERVE_DIR` via `stage_media_file(Path(output_video), unique_filename=f"job{job_id}_{dub_run.dubpipe_job_id}.mp4")` (zero re-encoding, hardlink-first, collision-proof!).
* Update `DubRun` fields (`output_mp4_path`, `staged_media_filename`, `voice_used`, `genre_archetype`, `qc_passed`, `qc_summary_json`, `models_used`, `pause_retry_at=None`, `pause_stage=None`, `error_log=None`) and update `Post.asset_paths = [str(staged_path), str(raw_path)]` (keeping staged dubbed MP4 at index `0` for publishing & preview, raw path at index `1` for traceability/GC).


3. **Stage C — Shared-Rotator Hinglish IG Caption (`dubpipe caption`):**
* Skip ONLY if `Post.cjp_caption` is already populated AND `task.action == "feedback"` (so editing one audio line doesn't overwrite a caption the user already approved/edited!).
* Call `cap = await client.generate_caption(dub_run.dubpipe_job_id, brand.tone_prompt, config_path)`.
* If `cap.status == "paused_no_keys"`:
* Parse `next_retry_at` from `cap.parsed_json` (or fallback `+15m`).
* Set `Job.status = JobStatus.DUB_PAUSED_NO_KEYS`, `DubRun.pause_stage = "caption"`, `DubRun.pause_retry_at = next_retry_at`, commit.
* Notify DM: `⏸️ Job #{job_id} dubbing finished, caption paused on API quota — auto-resuming at {ist_time} IST.`
* Return cleanly!


* If `cap.status == "ok"` and `cap.parsed_json`:
* Populate `Post.headline`, `Post.cjp_caption = parsed["caption"]`, `Post.hashtags = parsed["hashtags"]`, `Job.ai_virality_score`, `Job.ai_confidence_score`.


* If `cap.status == "error"`:
* Do NOT throw away a completed dubbed video! Log error in `DubRun.error_log`, set fallback caption placeholder `[Caption generation failed — tap Edit Caption]`, and still advance to `IN_REVIEW` so the user can review/edit manually.




4. **Stage D — Transition to `IN_REVIEW` & Hand Off:**
* Set `Job.status = JobStatus.IN_REVIEW`, `Post.review_status = ReviewStatus.PENDING`, commit.
* Fire `await self.on_review_ready(job_id)` (or fallback DM notification if no callback is attached).



**Feedback Edit Flow (`enqueue_feedback_edit(job_id, note)` — Ready for PRD-11):**

1. Calls `fb = await client.apply_feedback(dub_run.dubpipe_job_id, note, config_path)`.
2. If `fb.status == "paused_no_keys"`: notifies DM clearly (does NOT corrupt job state!).
3. If `fb.status == "error"`: returns `(False, error_message)` so Telegram DM tells the user exactly why (e.g., invalid voice `alec` or unknown segment ID).
4. If `fb.status == "ok"`: extracts `change_summary` from `fb.parsed_json`, updates `DubRun.voice_used` if `voice_override` was applied, enqueues `QueueTask(job_id=job_id, action="feedback")` (which runs `dubpipe resume` under the GPU lock and re-stages the updated MP4!), and returns `(True, change_summary)`.

**Auto-Resume Poller & Startup Recovery:**

* `async def recover_pending_jobs()`: runs once at startup -> re-enqueues all `QUEUED` and interrupted `DUBBING` jobs (`resume` if workspace exists, else `run`), plus calls `poll_paused_dub_jobs()`.
* `async def poll_paused_dub_jobs()`: called periodically (every 60s via `APScheduler`) -> queries `Job.status == DUB_PAUSED_NO_KEYS` joined with `DubRun` where `pause_retry_at is None or pause_retry_at <= now_utc` -> enqueues `caption_only` if `pause_stage == "caption"` else `resume` (skipping any `job_id` already in `_inflight_job_ids`).

### 5.4 Standalone Smoke Runner (`flowrelay/run_worker_smoke.py`)

Small runnable entrypoint for verifying PRD-10 end-to-end before `PRD-11` wires the full Bot DM approval UI:

* Explicitly asserts we are NOT on `WindowsSelectorEventLoopPolicy`.
* Calls `ensure_schema()`, starts `DubPipeWorkerQueue` + `recover_pending_jobs()`, starts APScheduler (`Asia/Kolkata`) with `poll_paused_dub_jobs` every 60s, starts Telethon `channel_listener`, and sends concise plain-text Bot DM pings to `TG_ADMIN_CHAT_ID` on receive / pause / `IN_REVIEW` / fail.

---

## 6. Unit & Integration Test Requirements (`flowrelay/tests/`)

All tests MUST run inside `flowrelay/venv` (`flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests`) completely offline in `< 15 seconds` using `tests/fixtures/fake_dubpipe_cli.py`:

1. `test_dubpipe_client.py`:
* Runs real `asyncio.create_subprocess_exec` against `fake_dubpipe_cli.py` on Windows `ProactorEventLoop`:
* Verifies `run_dub` exit `0`, `inspect_job` JSON parsing, `generate_caption` JSON parsing, `apply_feedback` JSON parsing.
* Verifies exit code `75` maps to `status == "paused_no_keys"`.
* Verifies non-zero error exit redacts any fake `AIza...` / `Bearer ...` secret from `stderr_tail`.
* Verifies timeout kills hung subprocess cleanly.




2. `test_dubpipe_queue.py`:
* **GPU Serialization Proof (`Semaphore(1)`):** Enqueue 2 jobs simultaneously against `fake_dubpipe_cli.py` (each sleeping 0.25s and logging start/end timestamps) -> assert job 2 starts **strictly after** job 1 exits (zero overlap!).
* **Happy Path:** `QUEUED` -> `DUBBING` -> `IN_REVIEW`, staged MP4 exists in `MEDIA_SERVE_DIR`, `Post.cjp_caption` & `Post.hashtags` populated from `caption --json`, `DubRun.qc_passed == True`, and `on_review_ready(job_id)` fired once.
* **Quota Pause (`exit 75`) & Auto-Resume:**
* Case 1 (paused during dubbing): transitions to `DUB_PAUSED_NO_KEYS`, sets `pause_stage="dub"` and `pause_retry_at`, notifies DM; once retry time arrives, `poll_paused_dub_jobs()` calls `resume`, completes, stages MP4, and reaches `IN_REVIEW`.
* Case 2 (dubbing succeeds, paused during `caption`): sets `pause_stage="caption"`; `poll_paused_dub_jobs()` invokes ONLY `caption` (0 extra `dubpipe resume` calls!) and reaches `IN_REVIEW`.


* **Startup Crash Recovery:** Seed DB with one `DUBBING` job and one `QUEUED` job -> call `recover_pending_jobs()` -> both complete cleanly.
* **Feedback Edit Hook (`enqueue_feedback_edit`):** Applies feedback, preserves existing `Post.cjp_caption`, runs `resume`, re-stages updated MP4, and fires `on_review_ready`.


3. `test_channel_listener.py`:
* Verifies `parse_chat_id("-1001234567890") == -1001234567890`.
* Verifies both Telegram `video` AND `document` (`test.mp4`) are accepted, while photos and plain text are ignored.
* Verifies `parse_drop_directives("lang: mr\nvoice: Orus\nstyle: conversational")` extracts overrides and rejects path traversal (`config: ../../secret.yaml`).
* Verifies duplicate video drops (matching SHA-256 or multi-frame pHash) delete the duplicate download, notify DM, and enqueue **0** DubPipe jobs.
* Verifies `watchdog.py` protects `QUEUED`, `DUBBING`, and `DUB_PAUSED_NO_KEYS`.



### Real End-to-End Channel-to-DubPipe Smoke Test (Manual Verification)

Run `flowrelay/venv/Scripts/python.exe -m flowrelay.run_worker_smoke` and drop one real short English reel (prefer "Send as File" for lossless test) into your private Telegram drop channel:

* Confirm Telethon downloads it cleanly into `flowrelay/downloads/` (even if `> 20 MB`).
* Confirm DubPipe runs sequentially, produces `workspaces/fr_<id>_hi/social_caption.json`, stages `flowrelay/media_out/job<id>_fr_<id>_hi.mp4`, marks the job `IN_REVIEW` in `flowrelay/database/app.db`, and sends a Bot DM notification confirming readiness.
* Drop the exact same reel a second time -> confirm duplicate is caught and skipped without triggering DubPipe.

---

## 7. Verification Gate (Definition of Done)

PRD-10 is complete ONLY when ALL of the following pass:

1. `flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests` passes **100%** of PRD-09 and PRD-10 tests completely offline (including real subprocess `ProactorEventLoop` tests against `fake_dubpipe_cli.py`).
2. **Zero DubPipe regressions:** `.venv/Scripts/pytest.exe -v` passes 100% of DubPipe's tests (`108+` + PRD-08 tests) and `.venv/Scripts/ruff.exe check src tests` is clean, with `.venv` still strictly PyTorch-free.
3. Zero references to `WindowsSelectorEventLoopPolicy` or deprecated `gemini-1.5-flash` remain in active `flowrelay/` code.
4. Real private-channel smoke test (`python -m flowrelay.run_worker_smoke`) successfully ingests a dropped reel, dubs it via DubPipe, generates a Hinglish caption via the shared rotator, stages the lossless MP4 in `media_out/`, and skips a duplicate re-drop.
5. `SYSTEM_STATE.md` is updated: `PRD-10` marked `[x] COMPLETED` with exact FlowRelay + DubPipe test counts, and `Next PRD to Execute` set to `docs/prds/PRD-11_TELEGRAM_DM_APPROVAL_EDIT_AND_PUBLISH.md`.