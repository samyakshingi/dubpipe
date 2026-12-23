# ROADMAP
**Description**: The sequential master plan for the Telegram-to-Instagram Engine.

* [x] **Phase 1: Foundation & Database**
  * Scaffold directory structure (`app/`, `downloads/`, `database/`, `sessions/`).
  * Setup `requirements.txt` and `.env` loader.
  * Setup SQLAlchemy models (`jobs`, `telegram_messages`, `instagram_posts`, `events`).
* [x] **Phase 2: Telegram Ingestion**
  * Setup `telethon_client.py`.
  * Implement SHA-256 deduplication and async DB insertion.
* [x] **Phase 3: Network Bridge & Validation**
  * Setup `media_server.py` (Local HTTP Daemon).
  * Setup `validator.py` (Pillow/FFprobe checks).
* [x] **Phase 4: Instagram Publisher**
  * Setup `graph_api.py` (Container creation, status polling, publishing).
* [x] **Phase 5: State Machine & Queue**
  * Setup `state_machine.py` (JobProcessor logic).
  * Wire up `APScheduler` in `main.py`.
* [x] **Phase 6: Notifications & Health**
  * Setup `bot_notifier.py` (Telegram DM alerts).
  * Setup watchdog checks and final integration.
* [x] **Phase 7: AI Layer & Media Enhancement (V2)**
  * Setup `ai_enhancer.py` (Gemini API link stripping and hashtag generation).
  * Setup `transformer.py` (Pillow image padding correction and watermarking).
  * Integrate new `PROCESSING` state in state machine queue.

