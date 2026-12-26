# PRD-14: FlowRelay + DubPipe Web Studio — Responsive Vite/React Dark-First SPA

## 1. Objective
Build the responsive, minimalist dark-first **Vite + React + TypeScript** Web Studio inside `flowrelay/web/`, compiling to static assets in `flowrelay/web/dist/` served directly by `PRD-13`'s FastAPI backend (`127.0.0.1:8080`) for seamless remote access from **PC and phone via Cloudflare Tunnel**—operating side-by-side with the active Telegram channel & Bot DM:

1. **Auth & Security Integration:** Minimalist Password/PIN login (`/login`), `HttpOnly` cookie session handling, automatic `X-Requested-With: FlowRelayStudio` CSRF header on every mutating call, `429` lockout countdown display, and clean `401` session-expiry redirect.
2. **Real-Time Sync (SSE):** Persistent `/api/events` EventSource hook with auto-reconnect and live status pill (`Live` / `Reconnecting`) so Telegram approvals, background DubPipe progress, quota pauses, and publish completions update the browser automatically.
3. **5 Focused, Responsive Views (Desktop Sidebar + Mobile Bottom Nav):**
   - **Queue & Upload (`/`):** Live pipeline status filter chips, GPU concurrency badge, drag-and-drop / mobile MP4 upload with real XHR progress bar (plus brand/language/style/voice selectors and `409` duplicate jump-link), search, and quick actions (`Review`, `Retry`, `Resume`).
   - **Review, Edit & Publish Studio (`/jobs/:jobId`):** Responsive 9:16 HTML5 `<video>` player with HTTP 206 scrubbing and `Dubbed` / `Original` / `Preview` toggle; QC & model badges; **Script & Voice Editor** (inline per-segment text edits -> 0-LLM direct syntax, approved voice picker excluding `alec`, natural-language feedback box, and Re-dub actions); **Caption & Publish Panel** (headline, caption, hashtags, 1-tap Copy, per-post **Instagram** & **YouTube** toggles, **Approve (IST)**, **Delay +2h / custom IST**, **Post Now**, **Decline**, and live published permalinks).
   - **Keys & Quota Health (`/keys`):** Active `DUB_PAUSED_NO_KEYS` jobs banner with live IST countdown + 1-tap `Resume Now`, masked SHA-256 key cards grouped by provider, live per-`(key, model)` cooldown countdowns, circuit-breaker indicators, and `Reset Cooldowns`.
   - **Analytics (`/analytics`):** Instagram Reels + YouTube Shorts KPI cards, manual refresh trigger, and side-by-side per-post performance table (views/reach, likes, comments, shares, saves, voice/genre tags, external links).
   - **Presets & Settings (`/settings`):** Full Brand CRUD (`tone_prompt`, `dub_enabled`, `dub_config_path`, `dub_target_lang`, `dub_style`, `dub_voice`, `publish_instagram`, `publish_youtube`, `is_active`) + non-secret System Health summary (IST clock, Telegram/IG/YT/Tunnel readiness) + Logout.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **INSPECT PRD-13 FIRST:** Before writing `src/api/types.ts` or any fetch call, inspect the exact shipped `flowrelay/api/schemas.py` and `flowrelay/api/routes/*.py`. Every field name, query param, HTTP method, and enum value MUST match the real backend verbatim—NEVER guess schema keys.
- **DO NOT** modify ANY files inside DubPipe (`src/dubpipe/`, `src/dubpipe_workers/`, `configs/`, `tests/`, `.venv/`, `.venvs/`).
- **DO NOT** modify `flowrelay/api/` unless a real schema/CORS/SSE bug is discovered during integration (and if touched, keep all PRD-13 pytest tests 100% green and log the fix in `SYSTEM_STATE.md`).
- **DO NOT** install legacy Tailwind v3 PostCSS packages (`postcss`, `autoprefixer`, `tailwind.config.js`). Use **Tailwind CSS v4** strictly via `tailwindcss` + `@tailwindcss/vite` (`@import "tailwindcss";` in `src/index.css`).
- **DO NOT** check Node compatibility blindly: run `node -v` first. Vite 8 requires Node `>= 20.19` or `>= 22.12`; if an older Node 20 minor is installed, use Vite 6/7 cleanly rather than failing mid-install, and document the installed versions in `SYSTEM_STATE.md`.
- **DO NOT** store passwords, session tokens, or API keys in `localStorage` or `sessionStorage`. Authentication relies strictly on the backend's `HttpOnly` `studio_session` cookie.
- **DO NOT** require Node.js to run in production—`npm run build` MUST output a self-contained static bundle to `flowrelay/web/dist/` served by FastAPI.
- **DO NOT** make live network calls to FastAPI, Meta, YouTube, or Gemini inside `vitest` unit tests—mock `fetch` / `EventSource` / `XMLHttpRequest` cleanly offline.

---

## 3. Inspection-First Step (Mandatory Before Scaffolding)
Inspect these exact files and tools first:
1. Run `node -v` and `npm -v` to confirm local Node runtime version.
2. Read `flowrelay/api/schemas.py` (exact Pydantic field names for Auth, Job list/detail, Upload, Feedback, Redub, Caption, Keys, Brands, Voices, Settings, Analytics).
3. Read `flowrelay/api/routes/*.py` (exact URL paths, query parameters, status codes `201/202/401/403/409/413/429/503`, and SSE event names in `flowrelay/api/events.py`).
4. Read `flowrelay/api/app.py` (confirm exact `STUDIO_UI_DIST_DIR` path and SPA fallback behavior).
5. Read `start_flowrelay.ps1` and `.gitignore` / `flowrelay/.gitignore`.

---

## 4. Files to Create / Modify (Exact Manifest)

### Create (`flowrelay/web/`)
```text
flowrelay/web/
├── index.html
├── package.json
├── tsconfig.json
├── vite.config.ts                               # @vitejs/plugin-react + @tailwindcss/vite + /api dev proxy (SSE-safe)
├── src/
│   ├── main.tsx                                 # React 19 root + BrowserRouter
│   ├── index.css                                # @import "tailwindcss"; + dark-first theme tokens & safe-area utilities
│   ├── App.tsx                                  # Auth gate, AppShell layout, route definitions, global Toast provider
│   ├── api/
│   │   ├── types.ts                             # Exact TypeScript interfaces mirroring flowrelay/api/schemas.py
│   │   ├── client.ts                            # Fetch wrapper (credentials: include, CSRF header, 401 handler) + XHR upload
│   │   └── useEventStream.ts                    # SSE /api/events hook with auto-reconnect & subscription bus
│   ├── components/
│   │   ├── AppShell.tsx                         # Desktop slim sidebar + mobile bottom nav + IST clock + SSE dot
│   │   ├── StatusBadge.tsx                      # Semantic badges for all JobStatus & publication states
│   │   ├── ConfirmModal.tsx                     # Reusable confirmation dialog (Post Now, Decline, Reset Keys)
│   │   ├── ToastStack.tsx                       # Non-intrusive bottom-right / top-mobile notification toasts
│   │   ├── UploadModal.tsx                      # Drag-and-drop + mobile picker, preset selectors, XHR progress, 409 link
│   │   ├── VideoPlayerCard.tsx                  # 9:16 player, Dubbed/Original/Preview switch, cache-bust, QC warnings drawer
│   │   ├── ScriptVoiceEditor.tsx                # Inline segment text editor + voice picker + NL feedback + Re-dub menu
│   │   └── CaptionPublishPanel.tsx              # Caption/hashtags, Copy, IG/YT switches, Approve/Delay/Post Now/Decline
│   ├── pages/
│   │   ├── LoginPage.tsx                        # PIN/password login, 429 countdown timer, 503 setup guidance
│   │   ├── QueuePage.tsx                        # Status chips, GPU lock indicator, upload button, search, job cards
│   │   ├── JobDetailPage.tsx                    # Responsive 2-col desktop / tabbed mobile Review & Edit Studio
│   │   ├── KeysPage.tsx                         # Paused jobs auto-resume cards + provider key cooldowns & reset
│   │   ├── AnalyticsPage.tsx                    # IG Reels vs YT Shorts KPIs, refresh button, per-post comparison table
│   │   └── SettingsPage.tsx                     # Brands CRUD form + non-secret System Health summary + Logout
│   └── __tests__/
│       ├── setup.ts                             # jsdom + @testing-library/jest-dom + mock EventSource
│       ├── client.test.ts                       # CSRF header, 401 redirect callback, 429 Retry-After parsing, XHR upload
│       ├── LoginAndAuth.test.tsx                # Login flow, 429 lockout timer, 503 hint
│       ├── JobDetailStudio.test.tsx             # Direct line edits -> "N: text", NL feedback, voice picker (no alec), IG/YT toggles
│       └── KeysAndQueue.test.tsx                # Queue filtering, SSE live refresh trigger, paused job Resume Now & Reset Keys

```

### Modify (Minimal, Scoped Edits Only)

* `.gitignore` and/or `flowrelay/.gitignore`: Ensure `flowrelay/web/node_modules/`, `flowrelay/web/dist/`, and `flowrelay/web/.vitest/` are ignored (never commit `node_modules` or build artifacts).
* `start_flowrelay.ps1`: Check if `flowrelay\web\dist\index.html` exists before launch (print an actionable `cd flowrelay\web; npm run build` reminder if missing) and display the local Studio URL (`http://127.0.0.1:8080`).
* `flowrelay/tests/test_api_spa_serving.py` (New tiny backend integration test): Verify `create_app(ctx)` serves `index.html` cleanly on `GET /` and `GET /jobs/42` (SPA fallback) when `STUDIO_UI_DIST_DIR` contains a built `index.html`, while still returning `404` JSON on unknown `/api/does-not-exist` routes.

---

## 5. Detailed Frontend Architecture & UX Specifications

### 5.1 Toolchain & Vite Config (`flowrelay/web/vite.config.ts`)

* Dependencies (`package.json`):
* Runtime: `react`, `react-dom`, `react-router`, `lucide-react`
* Dev: `vite`, `@vitejs/plugin-react`, `tailwindcss`, `@tailwindcss/vite`, `typescript`, `@types/react`, `@types/react-dom`, `vitest`, `jsdom`, `@testing-library/react`, `@testing-library/jest-dom`, `@testing-library/user-event`


* Scripts: `"dev": "vite"`, `"build": "tsc -b && vite build"`, `"preview": "vite preview"`, `"test": "vitest run"`.
* `vite.config.ts`:
* Plugins: `[react(), tailwindcss()]`
* `build.outDir = "dist"`, `build.emptyOutDir = true`
* Dev proxy:
```ts
server: {
  port: 5173,
  proxy: {
    "/api": {
      target: "[http://127.0.0.1:8080](http://127.0.0.1:8080)",
      changeOrigin: true,
    },
  },
}

```




* `src/index.css`:
* Starts with `@import "tailwindcss";`
* Defines clean dark-first semantic CSS variables (`--bg-canvas: #0B0D10`, `--bg-surface: #13161C`, `--bg-elevated: #1A1F28`, `--border-subtle: #242A36`, `--accent: #6366F1` or clean neutral teal/indigo, `font-variant-numeric: tabular-nums` utility for timestamps/metrics/countdowns).
* Never imports bloated third-party CSS frameworks; keeps bundle lightweight for fast mobile loading over Cloudflare Tunnel.



### 5.2 API Client & CSRF / Auth Handling (`src/api/client.ts`)

* Every request uses `credentials: "include"`.
* Every `POST`, `PUT`, `PATCH`, `DELETE` request automatically injects header:
```ts
"X-Requested-With": "FlowRelayStudio"

```


* Structured `ApiError` class preserving `status`, `detail`, `retryAfterSec` (parsed from `Retry-After` header on `429`), and optional `existingJobId` (on `409` duplicate upload).
* Global `401` interceptor triggers registered `onUnauthorized()` handler (except on `/api/auth/login` and `/api/auth/me` bootstrap check) to route cleanly back to `/login`.
* **`uploadReelWithProgress(formData, onProgress)`:** Uses `XMLHttpRequest` (`withCredentials = true`, sets `X-Requested-With: FlowRelayStudio`) reporting `0–100%` upload progress cleanly so uploading a 40–150 MB reel from phone or PC shows real progress rather than a frozen spinner.

### 5.3 Live SSE Sync (`src/api/useEventStream.ts`)

* Opens `new EventSource("/api/events", { withCredentials: true })` ONLY while authenticated.
* Tracks connection state (`"live" | "reconnecting" | "offline"`).
* Listens to `job_updated`, `queue_changed`, `publish_completed`, `keys_changed` and dispatches to active page subscribers (with a 250 ms debounce so bursts of events don't spam refetches).
* Reconnects automatically with capped backoff (`1s -> 2s -> 5s -> 15s`) and cleans up cleanly on logout or unmount.

### 5.4 View-by-View UX Requirements

#### A. `LoginPage.tsx` (`/login`)

* Minimalist centered card on `#0B0D10` canvas: app title ("FlowRelay Studio"), password/PIN input (`type="password"` with reveal toggle, `autoFocus`, `autoComplete="current-password"`), submit button.
* On `429`: disables submit and renders live ticking countdown (`"Too many attempts. Try again in MM:SS."`).
* On `503`: shows clear setup command (`flowrelay/venv/Scripts/python.exe -m flowrelay.scripts.set_ui_password`).

#### B. `QueuePage.tsx` (`/`)

* Top bar: compact horizontal scrollable status filter chips (`All`, `In Review`, `Dubbing`, `Paused`, `Approved`, `Published`, `Failed`) with live counts + **GPU Queue Badge** (`GPU Active: Job #X` or `GPU Idle`) + primary **`+ Upload Reel`** button.
* Search input (debounced 250 ms, matches job ID, headline, filename, voice).
* **Upload Modal (`UploadModal.tsx`):**
* Drag-and-drop dropzone + native file picker (`accept="video/mp4,video/quicktime,video/x-matroska,video/webm,.mp4,.mov,.mkv,.webm"`).
* Compact preset controls: Brand (defaults to active default brand), Language (`hi` / `mr` / `ta`), Style (`light_hinglish` / `conversational` / `pure_native`), Voice (`auto` + approved voices from `/api/presets/voices`).
* Live upload progress bar + file size readout; on `409 Duplicate`, shows inline link `"Duplicate of Job #X — Open Job"`; on `201`, closes modal, shows toast, and navigates or highlights the new queued card.


* **Job Cards (Mobile-Friendly Stack / Clean Desktop Rows):**
* Displays: `#job_id`, status badge, headline/caption snippet (or raw filename while dubbing), target lang + voice pill, QC badge (`QC Pass` / `N warnings`), IG + YT status icons, IST timestamp, and contextual quick buttons (`Open Studio` for `IN_REVIEW`, `Resume` for `DUB_PAUSED_NO_KEYS`, `Retry` for `FAILED_*`).



#### C. `JobDetailPage.tsx` (`/jobs/:jobId`)

* **Responsive Split:** On desktop (`lg:grid-cols-12`), Left 5 cols = sticky `VideoPlayerCard` + Metadata/QC Card; Right 7 cols = clean 2-tab switcher (`Script & Voice` | `Caption & Publish`). On mobile, vertical stack with compact video preview on top + sticky tab bar.
* **`VideoPlayerCard.tsx`:**
* HTML5 `<video controls playsInline preload="metadata" className="aspect-[9/16] max-h-[65vh] w-full rounded-xl bg-black object-contain" />`.
* Source URL: `/api/jobs/${jobId}/video?kind=${kind}&v=${cacheKey}` where `cacheKey` increments whenever SSE receives `job_updated` after a re-dub/feedback edit so the browser always fetches the newly rendered audio!
* Segmented toggle: `Dubbed` | `Original` (plus `Proxy` if present), disabling unavailable kinds cleanly.
* Compact telemetry strip: Voice used, Genre archetype, Models used, and expandable QC Warnings accordion (zero clutter when QC passed cleanly).


* **`ScriptVoiceEditor.tsx`:**
* **Voice Override Row:** Dropdown grouped by provider (Gemini / Speechify from `/api/presets/voices` — never `alec`) + `Apply Voice & Re-dub` button (`POST /api/jobs/{id}/feedback` with `{note: "voice: <name>"}`).
* **Inline Segment Editor:** Lists every segment from `inspect` (`#id`, `MM:SS – MM:SS`, muted English `source_text`, editable Devanagari/target `textarea`, `emotion` pill, `manual` badge if overridden).
* Tracks dirty segments cleanly (`dirtyCount` badge) and enables a sticky **`Apply N Line Edits & Re-dub`** bar that serializes dirty edits into zero-LLM direct syntax (`2: ...\n5: ...`) and submits to `POST /api/jobs/{id}/feedback`!


* **Natural-Language Feedback Box:** Textarea (*"e.g., make line 2 darker and shorter, switch voice to Orus"*) + `Apply AI Feedback & Re-dub` button -> displays returned `change_summary` toast immediately.
* **Re-dub Actions Row:** `Re-roll Gemini TTS`, `Switch to Speechify`, `Full Re-translate + Dub` (`POST /api/jobs/{id}/redub`).
* Gracefully shows a read-only notice if the DubPipe workspace was already cleaned up by 24h GC after publishing.


* **`CaptionPublishPanel.tsx`:**
* Headline input, Caption textarea (with live char count vs IG 2,200 / YT 5,000 byte guidance), Hashtags input/chips, `Copy Full Caption` button (copies caption + hashtags cleanly to clipboard with toast confirmation), and `Save Caption` (`PATCH /api/jobs/{id}/caption`).
* **Platform Target Switches:** Explicit toggle switches for **Instagram Reels** and **YouTube Shorts** (visually indicating `"Brand default"` vs `"Overridden"`), persisted via `PATCH /api/jobs/{id}/caption` and included on Approve.
* **Action Footer (44px+ touch targets on mobile):**
* `Approve (IST Queue)` (`POST /api/jobs/{id}/approve`)
* `Post Now` (opens `ConfirmModal` listing exact active targets e.g. `"Instagram Reels + YouTube Shorts"` -> `POST /api/jobs/{id}/post-now`)
* `Delay`: quick `+2h` button + collapsible custom IST date/time picker (`POST /api/jobs/{id}/delay`)
* `Decline` (opens `ConfirmModal` -> `POST /api/jobs/{id}/decline`)


* **Publication Status List:** Shows per-platform row (`Instagram Reels`, `YouTube Shorts`) with status pill (`PUBLISHED` / `PENDING` / `FAILED`), clickable external permalink (`target="_blank" rel="noreferrer"`), redacted error summary if failed, and `Retry Failed Platform` button (`POST /api/jobs/{id}/retry`).



#### D. `KeysPage.tsx` (`/keys`)

* **Paused Jobs Banner:** Lists every `DUB_PAUSED_NO_KEYS` job with `pause_stage` (`dub` / `caption`), live ticking countdown to `pause_retry_at` (IST), and 1-tap `Resume Now` (`POST /api/keys/resume/{job_id}`).
* **Provider Key Health Table / Cards:** Grouped by provider (`gemini`, `speechify`), displaying masked SHA-256 fingerprint (`key_a1b2c3...`), active/cooldown/circuit-open badge, live ticking `remaining_sec` countdown per `(key, model)` cooldown, failure counts, and `Reset Cooldowns` button (per-provider + global, guarded by `ConfirmModal` -> `POST /api/keys/reset`).

#### E. `AnalyticsPage.tsx` (`/analytics`)

* Top 4 KPI summary cards (Instagram Reach/Views, Instagram Engagement, YouTube Shorts Views, YouTube Engagement) + `Refresh Analytics` button (`POST /api/analytics/refresh`, handles 5-min rate limit gracefully with toast).
* Clean responsive comparison table (cards on mobile, tabular table on desktop) showing recent published reels side-by-side: Title/Job, Voice/Genre, Published IST date, IG metrics + link, YT Shorts metrics + link.

#### F. `SettingsPage.tsx` (`/settings`)

* **Brands & Dubbing Presets:** List of brands + `+ New Brand` / inline Edit drawer (`brand_name`, `tone_prompt`, `dub_enabled`, `dub_config_path` dropdown from `active_configs`, `dub_target_lang`, `dub_style`, `dub_voice` from catalog, `publish_instagram`, `publish_youtube`, `is_active`) backed by `POST /api/brands` & `PATCH /api/brands/{brand_id}`.
* **System Health Card (Read-Only Non-Secret):** IST server clock, Telegram Bot active pill, Instagram & YouTube configured pills, Cloudflare Tunnel configured + reachable indicator, IST publish windows & cooldown, GPU max concurrent jobs, and `Sign Out` button (`POST /api/auth/logout`).

---

## 6. Test Requirements (`vitest` + Backend SPA Test)

1. **Frontend Unit & Component Tests (`cd flowrelay/web && npm test`) — 100% Offline:**
* `client.test.ts`: confirms `X-Requested-With: FlowRelayStudio` + `credentials: "include"` on `POST`/`PATCH`, `401` triggers unauthorized callback, `429` exposes `Retry-After`, and `uploadReelWithProgress` emits progress events cleanly.
* `LoginAndAuth.test.tsx`: renders login form, handles `429` lockout countdown, handles `503` unconfigured password message, and redirects authenticated users to `/`.
* `JobDetailStudio.test.tsx`: renders video player + segment rows; editing segments 1 & 3 submits exact direct syntax `"1: ...\n3: ..."` to `/api/jobs/{id}/feedback`; voice dropdown renders approved catalog voices and strictly excludes `alec`; toggling IG/YT switches sends `publish_instagram` / `publish_youtube` overrides; `Post Now` requires modal confirmation before firing.
* `KeysAndQueue.test.tsx`: renders status filter chips + GPU badge; SSE `job_updated` triggers queue refresh; clicking `Resume Now` calls `/api/keys/resume/{id}`; clicking `Reset Cooldowns` confirms via modal before calling `/api/keys/reset`.


2. **Backend SPA Serving Test (`flowrelay/tests/test_api_spa_serving.py`):**
* Builds/uses a temp `dist/index.html` and verifies FastAPI serves `index.html` on `GET /` and `GET /jobs/123` while returning JSON `404` on `/api/nonexistent`.



---

## 7. Verification Gate (Definition of Done — Web Studio Complete!)

PRD-14 is complete ONLY when ALL of the following pass:

1. `cd flowrelay/web && npm ci` (or `npm install`) completes cleanly using Tailwind CSS v4 (`@tailwindcss/vite`) with zero `tailwind.config.js` / `postcss.config.js`.
2. `cd flowrelay/web && npm test` passes **100%** of all Vitest unit/component tests offline.
3. `cd flowrelay/web && npm run build` passes strict TypeScript (`tsc -b`) and builds `flowrelay/web/dist/index.html` + `assets/` with zero errors.
4. `flowrelay/venv/Scripts/pytest.exe -v flowrelay/tests` passes **100%** (including `test_api_spa_serving.py` and all PRD-09..13 tests).
5. **Zero DubPipe regressions:** `.venv/Scripts/pytest.exe -v` and `.venv/Scripts/ruff.exe check src tests` pass completely with `.venv` still strictly PyTorch-free.
6. Manual live smoke test via `.\start_flowrelay.ps1`: open `http://127.0.0.1:8080` in browser -> log in -> verify Queue, Video playback/scrubbing, Segment edit, Keys panel, Analytics, and Brands settings all load cleanly without console errors (and verify mobile viewport via browser DevTools responsive mode at `390x844`).
7. `SYSTEM_STATE.md` is updated: `PRD-14` marked `[x] COMPLETED` with exact Vitest + FlowRelay + DubPipe test counts and Node/Vite versions, and `Active Phase` updated to **FlowRelay + DubPipe + Web Studio Complete**.