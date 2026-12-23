# PRD-11: Telegram DM Approval Studio, Hybrid Edit Loop, Instant/IST Publishing & Unified Runner

## 1. Objective
Complete the full end-to-end **FlowRelay + DubPipe** automated publishing loop inside `flowrelay/venv`:

**Private Drop Channel (Telethon) → Async DubPipe GPU Queue → Hinglish Caption → Telegram Bot DM Approval Studio → Hybrid Script/Voice/Caption Edits → Scheduled IST or Instant Instagram Reels Publishing → Analytics & Safe GC.**

Specifically, this PRD builds:
1. **Telegram 48 MB Proxy Helper (`flowrelay/utils/preview_proxy.py`):**
   - If a dubbed master MP4 is `<= 48 MB`, send the master directly to Telegram DM for review.
   - If it exceeds `48 MB` (Telegram Bot API caps uploads at 50 MB), generate a temporary 720p H.264/AAC preview proxy (`media_out/previews/prev_{job_id}.mp4`) **strictly for Telegram review** while always publishing the untouched lossless `-c:v copy` master MP4 to Instagram.
2. **Interactive Telegram DM Approval & Edit Studio (`flowrelay/bot/studio_bot.py`):**
   - Strictly restricted to `TG_ADMIN_CHAT_ID` (ignores/drops all unauthorized users/chats).
   - Uses clean, collision-proof `callback_data` (`fr:<action>:<job_id>`, always `< 32` bytes — permanently fixing the old `dl_copy_` underscore-split bug).
   - Sends a reliable **2-part Approval Card** (eliminating Telegram's 1,024-char `Media_caption_too_long` error):
     1. Dubbed video preview (or 720p proxy) with a compact status badge (`🎬 Job #{id} | Voice: {voice} | QC: 12/12 ✅`).
     2. Full Hinglish IG caption + hashtags + **Inline Approval Keyboard**:
        - `[ ✅ Approve (IST) ]` `[ ⚡ Post Now ]`
        - `[ 🎬 Edit Dub / Voice ]` `[ 📝 Edit Caption ]`
        - `[ 🔄 Re-dub ]` `[ 📋 Copy Caption ]`
        - `[ ⏳ Delay +2h ]` `[ ❌ Decline ]`
   - **Hybrid Edit Loop (`EditingSession` persisted in SQLite — survives restarts!):**
     - Tapping `🎬 Edit Dub / Voice` fetches numbered segments from `dubpipe inspect <id> --json`, displays them cleanly in DM with quick examples (`3: नया टेक्स्ट`, `voice: Orus`, or plain feedback like *"make line 2 darker & shorter"*), and routes your reply straight into `queue.enqueue_feedback_edit(job_id, text)` -> replies with the exact `change_summary` -> re-renders only touched lines (~15–45s) -> sends a fresh updated Approval Card.
     - Tapping `📝 Edit Caption` saves your next DM reply directly to `Post.cjp_caption` (auto-extracting any trailing `#hashtags` into `Post.hashtags`) and refreshes the approval card immediately with zero video work.
     - Tapping `🔄 Re-dub` opens an inline submenu (`Re-roll Gemini TTS`, `Switch to Speechify`, `Full Re-translate + Dub`, `⬅️ Back`).
   - **Admin DM Utility Commands:** `/status`, `/queue`, `/keys` (read-only `dubpipe keys status`), `/retry <job_id>`, `/cancel` (clears active `EditingSession`), `/help`.
3. **Publish Lock & Instant/Scheduled Instagram Reels Integration:**
   - Guard both `⚡ Post Now` and `run_scheduler_tick()` behind a shared **`asyncio.Lock()` (`publish_lock`)** + fresh DB status check (`status in {APPROVED, PUBLISHING_NOW}`) so a reel can NEVER be double-published if `⚡ Post Now` fires during a scheduler tick.
   - Notify Admin DM automatically upon successful Instagram publish (including the live **IG permalink**) or on publish error / DLQ (`FAILED_PUBLISH`).
4. **Unified Production Entrypoint (`flowrelay/main.py`) & Windows Launcher (`start_flowrelay.ps1`):**
   - Runs all 5 services concurrently on Windows' default **`ProactorEventLoop`** with clean `SIGINT`/`SIGTERM` shutdown:
     1. Local HTTP 206 Media Server (`cloudflare_bridge.py` on `127.0.0.1:PORT_LOCAL_SERVER`)
     2. `DubPipeWorkerQueue` + startup `recover_pending_jobs()` wired to `StudioBot.send_approval_card` and `StudioBot.send_admin_notice`
     3. Telethon single-channel listener (`channel_listener.py`) watching `FLOWRELAY_INGESTION_CHAT_ID`
     4. `python-telegram-bot` v22 async application (`initialize()` -> `start()` -> `updater.start_polling()` — NEVER `run_polling()` so it shares the loop cleanly with Telethon!)
     5. `AsyncIOScheduler(timezone=ZoneInfo("Asia/Kolkata"))`: `poll_paused_dub_jobs` (60s), `run_scheduler_tick` (60s), `run_auto_expirer` (hourly), `run_garbage_collector` (daily 02:00 IST, including optional cleanup of terminal `fr_{job_id}_*` DubPipe workspaces after 24h), and `analytics_scraper` (daily 03:00 IST).

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** modify ANY files inside DubPipe (`src/dubpipe/`, `src/dubpipe_workers/`, `configs/`, `tests/`, `.venv/`, `.venvs/`). DubPipe's entire test suite MUST remain untouched and 100% green.
- **DO NOT** call `application.run_polling()` in `main.py`—it takes over/closes the event loop and breaks Telethon + APScheduler. Use `await app.initialize()`, `await app.start()`, `await app.updater.start_polling()`, and clean async shutdown (`updater.stop()`, `app.stop()`, `app.shutdown()`).
- **DO NOT** set `WindowsSelectorEventLoopPolicy` anywhere.
- **DO NOT** upload or publish the 720p Telegram preview proxy to Instagram—Instagram MUST always receive the staged lossless `-c:v copy` master MP4 (`dub_run.staged_media_filename`).
- **DO NOT** allow unauthorized Telegram chats/users to trigger any bot command, button callback, or edit session—strictly validate `effective_chat.id == int(settings.TG_ADMIN_CHAT_ID)`.
- **DO NOT** make live Telegram, Telethon, Meta Graph API, or Gemini calls inside `pytest` unit tests. All unit tests MUST run 100% offline with mocked PTB `Update`/`Context` objects and `httpx.MockTransport`.
- **DO NOT** print, log, or leak any secret values (`TG_BOT_TOKEN`, `META_ACCESS_TOKEN`, `GEMINI_API_KEY*`, `TG_API_HASH`) in DM messages, logs, or `start_flowrelay.ps1`.

---

## 3. Inspection-First Step (Mandatory Before Editing)
Before creating or modifying any file, inspect exact current symbols in:
1. `flowrelay/main.py` (current outdated launcher to replace cleanly)
2. `flowrelay/ingestion/bot_listener.py` (inspect before moving to `_legacy_archive/` so no useful helper is lost)
3. `flowrelay/workers/dubpipe_queue.py` and `flowrelay/workers/dubpipe_client.py` (exact method signatures for `enqueue_feedback_edit`, `enqueue_redub`, `recover_pending_jobs`, `poll_paused_dub_jobs`, `inspect_job`)
4. `flowrelay/ingestion/channel_listener.py` (exact startup/stop interface)
5. `flowrelay/scheduler/cron_engine.py` and `flowrelay/scheduler/watchdog.py` (exact `publish_job_now`, `run_scheduler_tick`, `run_garbage_collector`)
6. `flowrelay/publishers/cloudflare_bridge.py` and `flowrelay/publishers/instagram.py`
7. `flowrelay/database/models.py` (`Job`, `Post`, `DubRun`, `EditingSession`, `JobStatus`, `ReviewStatus`)

---

## 4. Files to Archive, Create & Modify (Exact Manifest)

### Archive (Move Non-Destructively into `flowrelay/_legacy_archive/`)
```text
flowrelay/ingestion/bot_listener.py         -> flowrelay/_legacy_archive/bot_listener.py
flowrelay/ingestion/album_buffer.py         -> flowrelay/_legacy_archive/album_buffer.py
flowrelay/ingestion/telethon_scraper.py     -> flowrelay/_legacy_archive/telethon_scraper.py
flowrelay/utils/ai_generator.py             -> flowrelay/_legacy_archive/ai_generator.py

```

*(Replaced cleanly by `channel_listener.py`, `dubpipe_queue.py` + `dubpipe caption`, and `bot/studio_bot.py` so only ONE ingestion path and ONE bot exist in active code.)*

### Create

```text
flowrelay/utils/preview_proxy.py               # <=48 MB passthrough vs temporary 720p FFmpeg review proxy
flowrelay/bot/__init__.py
flowrelay/bot/keyboards.py                     # Callback parser (`fr:<action>:<job_id>`) + Approval & Re-dub keyboards
flowrelay/bot/studio_bot.py                    # PTB v22 DM Studio: cards, callbacks, persistent edits, admin commands
flowrelay/tests/test_preview_proxy.py          # Tests <=48 MB passthrough & real FFmpeg proxy generation
flowrelay/tests/test_studio_bot.py             # Offline tests: auth guard, all 8 buttons, hybrid edits, restart-safe sessions
flowrelay/tests/test_publish_lock_and_main.py  # Tests double-publish lock, instant vs IST publish notice, safe workspace GC
start_flowrelay.ps1                            # Windows PowerShell preflight + unified launcher at repo root

```

### Modify (Minimal, Scoped Edits Only)

* `flowrelay/config/settings.py`: Add optional defaults if missing:
* `TG_PREVIEW_MAX_MB: int = 48`
* `GC_CLEAN_DUBPIPE_WORKSPACES: bool = True` (strictly terminal jobs older than `GC_RETENTION_HOURS`, scoped only to `REPO_ROOT / "workspaces" / f"fr_{job_id}_*"`)
* `SPEECHIFY_CONFIG_PATH: Path = REPO_ROOT / "configs" / "compare_speechify.yaml"`


* `flowrelay/scheduler/cron_engine.py`: Accept optional `publish_lock: asyncio.Lock | None` and `on_publish_notify: Callable[[str], Awaitable[None]] | None` in `publish_job_now()` and `run_scheduler_tick()`, guarding against concurrent double-publish and notifying Admin DM with IG permalink on success or error alert on failure/DLQ.
* `flowrelay/scheduler/watchdog.py`: Extend `run_garbage_collector()` to also remove any temporary `media_out/previews/prev_{job_id}.mp4` files AND (when `settings.GC_CLEAN_DUBPIPE_WORKSPACES` is `True`) safely delete ONLY terminal (`PUBLISHED`, `DECLINED`, `EXPIRED`) `REPO_ROOT / "workspaces" / dub_run.dubpipe_job_id` directories older than `GC_RETENTION_HOURS` (asserting the resolved path is strictly a direct child of `REPO_ROOT / "workspaces"` and starts with `"fr_"` — never touching manual DubPipe test workspaces!).
* `flowrelay/main.py`: Replace legacy broken launcher with the clean unified async orchestrator wiring all 5 subsystems on `ProactorEventLoop`.

---

## 5. Detailed Module & Contract Specifications

### 5.1 Telegram Preview Proxy (`flowrelay/utils/preview_proxy.py`)

* `async def prepare_telegram_preview(master_mp4: Path, job_id: int, previews_dir: Path, max_mb: int = 48) -> tuple[Path, bool]`:
* Returns `(master_mp4, False)` immediately if `master_mp4.stat().st_size <= max_mb * 1024 * 1024`.
* Otherwise runs FFmpeg off the event loop (`asyncio.create_subprocess_exec`, list args) to generate `previews_dir / f"prev_{job_id}.mp4"`:
```text
-y -i <master_mp4> -vf scale=-2:720 -c:v libx264 -preset veryfast -crf 28 -c:a aac -b:a 128k -movflags +faststart <out_proxy>

```


* Returns `(out_proxy, True)` (note: `DubRun.staged_media_filename` and `Post.asset_paths[0]` remain the untouched lossless master MP4!).



### 5.2 Callback Grammar & Inline Keyboards (`flowrelay/bot/keyboards.py`)

* Strict `:`-delimited format (`fr:<action>:<job_id>` or `fr:<action>:<job_id>:<arg>`), asserted `<= 64` bytes:
* `fr:approve:{id}` — `✅ Approve (IST)`
* `fr:postnow:{id}` — `⚡ Post Now`
* `fr:editdub:{id}` — `🎬 Edit Dub / Voice`
* `fr:editcap:{id}` — `📝 Edit Caption`
* `fr:redubmenu:{id}` — `🔄 Re-dub`
* `fr:copycap:{id}` — `📋 Copy Caption`
* `fr:delay:{id}` — `⏳ Delay +2h`
* `fr:decline:{id}` — `❌ Decline`


* Re-dub Submenu (`build_redub_keyboard(job_id)`):
* `fr:redub:{id}:gemini` — `🎙️ Re-roll Gemini TTS`
* `fr:redub:{id}:speechify` — `🔊 Switch to Speechify`
* `fr:redub:{id}:full` — `🧠 Full Re-translate + Dub`
* `fr:back:{id}` — `⬅️ Back`


* `parse_callback_data(data: str) -> ParsedCallback | None`: deterministic parser returning `(action, job_id, arg)` or `None` on malformed input (never raises unhandled `ValueError`!).

### 5.3 Telegram DM Approval & Edit Studio (`flowrelay/bot/studio_bot.py`)

`StudioBot`:

* **Strict Admin Gate (`_is_authorized(update) -> bool`):** Checks `update.effective_chat` and `str(update.effective_chat.id) == str(settings.TG_ADMIN_CHAT_ID)`. Unauthorized updates are logged at `WARNING` (chat ID only) and ignored silently.
* **`async def send_approval_card(self, job_id: int)` (wired to `queue.on_review_ready`):**
1. Loads `Job`, `Post`, and latest `DubRun` from SQLite.
2. Builds compact header (`<= 300 chars`):
* `🎬 Job #{job_id} ({target_lang.upper()}) — Ready for Review`
* `🎙️ Voice: {voice_used} | Genre: {genre_archetype}`
* `🛡️ QC: {"✅ Passed" if qc_passed else "⚠️ Warnings"} ({warning_count} warnings) | Models: {models_used}`
* If `is_proxy`: adds `ℹ️ 720p preview shown; lossless master will publish to IG.`


3. Sends dubbed video via `bot.send_video(chat_id=admin_chat_id, video=preview_path.open("rb"), caption=header_text, supports_streaming=True)`.
4. Immediately sends the full review card via `bot.send_message(chat_id=admin_chat_id, text=caption_card_text, reply_markup=build_approval_keyboard(job_id))` (safely chunking/truncating cleanly if caption exceeds Telegram's 4,096-char text limit, keeping full caption + hashtags readable).


* **Callback Handlers:**
* **`approve`:** Validates job is in `IN_REVIEW` -> sets `JobStatus.APPROVED`, `Post.review_status = APPROVED`, `Post.approved_at = now_utc` -> edits message buttons to status confirmation showing next IST publish window (`08:00–10:00` or `19:00–22:00 IST`).
* **`postnow`:** Validates job is in `{IN_REVIEW, APPROVED}` -> sets `JobStatus.PUBLISHING_NOW`, `Post.review_status = APPROVED`, `Post.approved_at = now_utc` -> updates card to `⚡ Publishing to Instagram now...` -> spawns background task calling `publish_job_now(..., publish_lock=self.publish_lock, on_publish_notify=self.send_admin_notice)` (never blocks Telegram polling!).
* **`editdub`:** Calls `await client.inspect_job(dub_run.dubpipe_job_id)` to fetch the numbered dubbed segments (`1. ...`, `2. ...`, ...) -> upserts `EditingSession(chat_id=admin_chat_id, job_id=job_id, mode="dub_feedback")` in SQLite -> sends the numbered script (chunked cleanly if long) + concise prompt:
```text
✏️ Reply with your edit for Job #{job_id}:
• Direct line edit: `3: नई हिंदी लाइन।`
• Switch voice: `voice: Orus`
• Or describe freely: `line 2 sounds too formal, make it darker and shorter`
Send /cancel to abort.

```


* **`editcap`:** Upserts `EditingSession(chat_id=admin_chat_id, job_id=job_id, mode="caption")` in SQLite -> asks user to reply with the new caption + hashtags (or `/cancel`).
* **`redub`:**
* `gemini`: calls `queue.enqueue_redub(job_id, config_path=settings.DUBPIPE_CONFIG_DEFAULT, force_stage="synthesize")`
* `speechify`: calls `queue.enqueue_redub(job_id, config_path=settings.SPEECHIFY_CONFIG_PATH, force_stage="synthesize")`
* `full`: calls `queue.enqueue_redub(job_id, config_path=settings.DUBPIPE_CONFIG_DEFAULT, force_stage="translate")`
* Updates card to `🔄 Re-dubbing Job #{job_id}... I'll send the updated preview shortly.`


* **`copycap`:** Sends a standalone plain-text message containing ONLY `post.cjp_caption + "\n\n" + " ".join(post.hashtags)` for clean one-tap copy on mobile.
* **`delay`:** Sets `Post.target_publish_time = now_utc + timedelta(hours=2)`, `JobStatus.APPROVED`, `Post.review_status = APPROVED`, confirms exact IST target time.
* **`decline`:** Sets `JobStatus.DECLINED`, `Post.review_status = REJECTED`, clears any active `EditingSession` for that job, deletes staged file in `MEDIA_SERVE_DIR` + preview proxy cleanly, updates card to `❌ Job #{job_id} declined and archived.`


* **Persistent Text Reply Handler (`handle_admin_text`):**
* Looks up `EditingSession` by `chat_id` in SQLite (survives process restarts!).
* If no active session: ignores or reminds user of `/help`.
* If `mode == "caption"`: parses text (splits trailing `#hashtag` block into `Post.hashtags` if present, saves body to `Post.cjp_caption`), sets `Post.review_status = MODIFIED`, deletes `EditingSession`, confirms and re-sends the approval card with updated caption + keyboard (zero video re-work!).
* If `mode == "dub_feedback"`: deletes `EditingSession`, sends `🛠️ Applying edit to Job #{job_id}...`, calls `ok, summary = await queue.enqueue_feedback_edit(job_id, text)`:
* On `ok=True`: sends `✅ Applied edit:\n{summary}\n\n⏳ Re-rendering touched segments... I'll send the updated video shortly.`
* On `ok=False`: sends `⚠️ Could not apply edit: {summary}\nTap 🎬 Edit Dub / Voice to try again.`




* **Admin Commands:**
* `/status`: counts of `QUEUED`, `DUBBING`, `DUB_PAUSED_NO_KEYS`, `IN_REVIEW`, `APPROVED`, `PUBLISHED`, `FAILED_*`, plus current GPU queue depth and IST clock.
* `/queue`: lists the 10 most recent non-published jobs with status, voice, and `pause_retry_at` (if paused).
* `/keys`: runs `dubpipe keys status` via `DubPipeClient` (read-only!) and sends summarized output (zero raw keys).
* `/retry <job_id>`: re-enqueues a `FAILED_DUB`, `DUB_PAUSED_NO_KEYS`, or `FAILED_PUBLISH` job safely.
* `/cancel`: clears any active `EditingSession` in SQLite.
* `/help`: concise reference of the workflow and commands.



### 5.4 Unified Production Runner (`flowrelay/main.py`) & `start_flowrelay.ps1`

* **`flowrelay/main.py` (`async def run_flowrelay()`):**
1. Verify Windows loop is NOT `WindowsSelectorEventLoopPolicy`.
2. Call `ensure_schema(engine)` (creates/migrates DB + seeds default Hinglish brand).
3. Validate required env vars upfront (`TG_BOT_TOKEN`, `TG_API_ID`, `TG_API_HASH`, `TG_ADMIN_CHAT_ID`, `FLOWRELAY_INGESTION_CHAT_ID`) — fail fast with actionable missing-var list (never print values!). Warn clearly (do not crash) if `CLOUDFLARE_TUNNEL_URL` or `META_ACCESS_TOKEN` is missing so dry-run dubbing/review still works before IG publishing.
4. Start local HTTP 206 media server (`cloudflare_bridge.py` in daemon thread on `127.0.0.1:PORT_LOCAL_SERVER`).
5. Create shared `publish_lock = asyncio.Lock()`, `InstagramPublisher(...)`, `DubPipeClient(...)`, `DubPipeWorkerQueue(...)`, and `StudioBot(...)`. Wire `queue.on_review_ready = bot.send_approval_card` and `queue.on_status_notify = bot.send_admin_notice`.
6. Start `StudioBot` (`await app.initialize()`, `await app.start()`, `await app.updater.start_polling(drop_pending_updates=False)`).
7. Start `DubPipeWorkerQueue` worker loop + `await queue.recover_pending_jobs()`.
8. Start `AsyncIOScheduler(timezone=settings.IST_TIMEZONE)` with:
* `poll_paused_dub_jobs` (interval 60s)
* `run_scheduler_tick` (interval 60s, passing `publish_lock`, `publisher`, `on_publish_notify=bot.send_admin_notice`)
* `run_auto_expirer` (interval 1h)
* `run_garbage_collector` (cron `hour=2, minute=0`)
* `run_analytics_scraper` (cron `hour=3, minute=0`)


9. Start Telethon `channel_listener` (`await client.start()` + register `NewMessage(chats=[drop_chat_id])`).
10. Send startup ping to Admin DM (`🟢 FlowRelay + DubPipe online (IST). Watching drop channel.`) and await clean shutdown event (`SIGINT` / `SIGTERM`), gracefully stopping Telethon, PTB updater/app, APScheduler, worker queue, and HTTP server.


* **`start_flowrelay.ps1` (Repo Root):**
* Checks `.env` exists, verifies `flowrelay\venv\Scripts\python.exe` and `.venv\Scripts\dubpipe.exe` exist, performs a quick non-blocking `GET` check on `CLOUDFLARE_TUNNEL_URL/health` (if `CLOUDFLARE_TUNNEL_URL` is set in `.env`, reminding you to run `flowrelay\cloudflared.exe tunnel ...` if unreachable), and launches `flowrelay\venv\Scripts\python.exe -m flowrelay.main`.



---

## 6. Unit & Integration Test Requirements (`flowrelay/tests/`)

All tests MUST run inside `flowrelay/venv` (`flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests`) completely offline in `< 15 seconds`:

1. `test_preview_proxy.py`:
* Synthetic 2-second MP4 (`< 1 MB`) -> `prepare_telegram_preview(..., max_mb=48)` returns `(master_mp4, False)` without invoking FFmpeg.
* Same MP4 with `max_mb=0` (or tiny byte threshold override) -> invokes real FFmpeg, creates `prev_{id}.mp4`, returns `(proxy_path, True)`, and leaves `master_mp4` byte-for-byte untouched.


2. `test_studio_bot.py`:
* **Authorization Guard:** Unauthorized `chat_id` tapping `fr:postnow:1` or sending `/status` is completely rejected (`0` DB changes, `0` replies).
* **Callback Parsing:** Verifies all 12 callback patterns (`approve`, `postnow`, `editdub`, `editcap`, `redubmenu`, `redub:*`, `copycap`, `delay`, `decline`, `back`) stay `<= 64` bytes and malformed `callback_data` never raises.
* **Approval Card (`send_approval_card`):** Sends video with compact header (`<= 1024 chars` even with a 2,500-char caption!) followed by full caption message + 8-button keyboard.
* **All 8 Button Transitions:** Verifies DB state transitions for `approve` (`APPROVED`), `postnow` (`PUBLISHING_NOW` + invokes publish task), `delay` (`APPROVED` + `+2h`), `decline` (`DECLINED` + cleans staged file), `copycap` (plain text caption sent), and `redub:speechify` (calls `enqueue_redub` with `compare_speechify.yaml`).
* **Persistent Hybrid Edit Loop:**
* Tapping `editdub` persists `EditingSession(mode="dub_feedback")` in SQLite -> simulating restart (fresh `StudioBot` instance against same DB!) -> sending `"2: नई लाइन\nvoice: Orus"` clears session and calls `queue.enqueue_feedback_edit(job_id, ...)`!
* Tapping `editcap` persists `EditingSession(mode="caption")` -> replying `"New hook\n\n#hindi #reels"` updates `Post.cjp_caption` & `Post.hashtags` and clears session.
* Sending `/cancel` clears active session cleanly.




3. `test_publish_lock_and_main.py`:
* **Double-Publish Race Guard:** Fires `publish_job_now()` and `run_scheduler_tick()` concurrently on the same `PUBLISHING_NOW` job sharing one `asyncio.Lock()` against a slow mock `InstagramPublisher` -> asserts `publish_reel()` is called **EXACTLY ONCE** (`call_count == 1`).
* **Safe Workspace GC:** Creates fake `workspaces/fr_42_hi/` (terminal `PUBLISHED`, 30h old), `workspaces/fr_43_hi/` (`DUB_PAUSED_NO_KEYS`, 30h old), and `workspaces/mvp_test_hi/` (manual DubPipe workspace, 30h old) inside a temp repo root -> runs `run_garbage_collector()` -> asserts **ONLY** `fr_42_hi/` is deleted while `fr_43_hi/` and `mvp_test_hi/` remain completely intact!



### Real End-to-End Live Workflow Verification (Manual Smoke Test)

1. Start Cloudflare Tunnel pointing at `http://127.0.0.1:8000` (confirm `CLOUDFLARE_TUNNEL_URL` in root `.env` matches).
2. Run `.\start_flowrelay.ps1` -> confirm Admin DM receives `🟢 FlowRelay + DubPipe online (IST). Watching drop channel.`
3. Drop a short English reel (prefer "Send as File") into your private Telegram drop channel:
* Confirm DM receives `📥 Reel received...`
* Confirm DubPipe dubs & captions it automatically, and DM receives the dubbed preview video + Hinglish caption + 8-button Approval Card.


4. Test the edit loop: tap `🎬 Edit Dub / Voice` -> reply with 1 line tweak -> confirm only that line re-renders (~15–45s) and a refreshed preview card arrives.
5. Tap `✅ Approve (IST)` (to verify IST queue) OR `⚡ Post Now` (to verify immediate Instagram Reels publish + live IG permalink confirmation in DM).

---

## 7. Verification Gate (Definition of Done — Full End-to-End Pipeline Complete!)

PRD-11 is complete ONLY when ALL of the following pass:

1. `flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests` passes **100%** of PRD-09, PRD-10, and PRD-11 tests completely offline.
2. **Zero DubPipe regressions:** `.venv/Scripts/pytest.exe -v` passes 100% of DubPipe's tests (`108+` + PRD-08 tests) and `.venv/Scripts/ruff.exe check src tests` is clean, with `.venv` still strictly PyTorch-free.
3. `flowrelay/venv/Scripts/python.exe -c "import flowrelay.main, flowrelay.bot.studio_bot, flowrelay.utils.preview_proxy; print('imports ok')"` passes cleanly from repo root.
4. Live end-to-end smoke test succeeds: drop reel in private channel -> dubbed & captioned -> reviewed/edited in Bot DM -> scheduled/published to Instagram Reels (with permalink confirmation).
5. `SYSTEM_STATE.md` is updated: `PRD-11` marked `[x] COMPLETED` with final FlowRelay + DubPipe test counts and `Active Phase` updated to **FlowRelay + DubPipe End-to-End Pipeline Operational**.

