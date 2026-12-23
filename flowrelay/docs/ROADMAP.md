# Development Roadmap (`ROADMAP.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Overview
This document outlines the sequential implementation plan designed specifically for an autonomous AI development agent (like Antigravity). Because the architecture relies on decoupled modules, it is critical that the agent completes, tests, and verifies each phase entirely before moving to the next.

## Phase 1: Foundation & Database
**Objective:** Scaffold the project structure and establish the SQLite transaction engine.
* **Tasks:**
    * Initialize the `venv` and populate `requirements.txt`.
    * Create the directory tree (`app/`, `downloads/`, `database/`, `logs/`, `sessions/`).
    * Write `models.py` containing the `Job`, `TelegramMessage`, `InstagramPost`, and `Event` tables using SQLAlchemy.
    * Write the database initialization script to create `app.db` with WAL mode enabled.
* **Milestone:** The agent can run a script that successfully generates the `.db` file with all foreign keys properly mapped.

## Phase 2: Telegram Ingestion Pipeline
**Objective:** Capture media from Telegram and push it safely into the database.
* **Tasks:**
    * Implement the Telethon client in `app/listener/telethon_client.py`.
    * Write the file-hashing utility to compute SHA-256 fingerprints.
    * Implement the deduplication logic and the thread-safe `asyncio.to_thread` database insertion block.
* **Milestone:** Forwarding a photo to a monitored Telegram group results in the image saving to `/downloads` and a `NEW` job appearing in the database.

## Phase 3: Network Bridge & Media Validation
**Objective:** Expose the local media securely and validate its formatting.
* **Tasks:**
    * Build the `ThreadingHTTPServer` to expose the `downloads/` directory on port 8000.
    * Implement the URL generation utility parsing the `TUNNEL_URL` from `.env`.
    * Write the Pillow and FFprobe validation scripts in `app/processor/validator.py`.
* **Milestone:** The agent can access a downloaded file via `localhost:8000/file.jpg` in a browser, and the validator successfully rejects a dummy text file renamed to `.jpg`.

## Phase 4: Instagram Graph API Integration
**Objective:** Build the HTTP endpoints to interface with Meta's upload infrastructure.
* **Tasks:**
    * Implement the POST request for container creation (`/{IG_USER_ID}/media`).
    * Implement the GET request for status polling (`/{container_id}?fields=status_code`).
    * Implement the POST request for final publication (`/{IG_USER_ID}/media_publish`).
* **Milestone:** The agent successfully runs a standalone test script that pushes a hardcoded public image URL to your live Instagram feed.

## Phase 5: The State Machine Queue
**Objective:** Tie ingestion, validation, and publishing together in a scheduled loop.
* **Tasks:**
    * Implement the `JobProcessor` class containing the state transition logic (`DOWNLOADING` → `VALIDATING` → `READY` → `PUBLISHING` → `VERIFYING` → `DONE`).
    * Configure `APScheduler` to run the processor against pending jobs every 3 minutes.
    * Add cleanup logic to delete the local file via `os.remove()` when a job hits `DONE`.
* **Milestone:** A file dropped into the queue by Telethon autonomously moves through the database states, uploads to Meta, and is deleted from the host machine.

## Phase 6: Monitoring & Final Wiring
**Objective:** Add visibility and health checks to the headless system.
* **Tasks:**
    * Implement the Telegram Bot API notifier (`app/notifications/bot_notifier.py`).
    * Inject success/failure DM triggers into the `DONE` and `FAILED` states.
    * Build the Watchdog script to monitor disk space and stale queue jobs.
    * Write `main.py` to launch the HTTP server thread, Telethon loop, and APScheduler concurrently.
* **Milestone:** The system runs continuously from a single `python main.py` command, processing a full upload and pinging your personal Telegram with the success link.

## Phase 7: AI Capabilities (Deferred to Version 2)
**Objective:** Introduce active file manipulation and intelligent content generation once the base pipeline is proven stable.
* **Tasks (Preview):**
    * Hook into the `VALIDATING` phase to actively resize/pad rejected images using Pillow.
    * Integrate an LLM (e.g., OpenAI/Gemini API) to read the original Telegram caption and rewrite it with generated hashtags.
    * Implement FFmpeg transcoding for unsupported video codecs.
* *(Full details will be documented in `AI_EXTENSION.md`)*