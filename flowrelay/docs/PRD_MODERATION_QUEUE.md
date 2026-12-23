# Feature PRD: Moderated Track, Interactive Bot, & Chrono-Throttling
**Status:** Approved
**Version:** 1.1 (Detailed Specification)
**Target Phase:** Phase 2 (Extension)

## 1. Executive Summary & Value Proposition
This upgrade transitions the Telegram-to-Instagram Engine from a fully autonomous passthrough script into a robust, dual-track moderation system. It grants the administrator absolute editorial control via human-in-the-loop approvals utilizing interactive Telegram buttons. Furthermore, it introduces a systematic 1-hour chronological pacing throttle exclusively for curated content to prevent Instagram algorithmic penalties or API rate limits.

## 2. Configuration & Environment Updates
The `.env` architecture must be updated to support two distinct ingestion arrays.

* **Deprecated Key:** `TG_TARGET_CHATS` must be removed.
* **New Keys:**
  * `TG_INSTANT_CHATS=-1001111111111,-1002222222222` (Comma-separated IDs for bypass channels).
  * `TG_MODERATED_CHATS=-1003333333333,-1004444444444` (Comma-separated IDs for review channels).
* **Dependency Addition:** `python-telegram-bot>=21.0` must be added to `requirements.txt` to support advanced `CallbackQuery` handling.

---

## 3. Database Schema Migrations
The SQLite state machine must be expanded to handle the paused states. 

**Target File:** `app/database/models.py`
The `JobStatus` Enum must be updated to include the following three new absolute states:
1. `PENDING_APPROVAL`: The media is validated, hashed, and awaiting human intervention.
2. `APPROVED_QUEUED`: The human has clicked "Approve", but the job is waiting for the 1-hour throttle.
3. `REJECTED`: The human has clicked "Decline", or the 85-hour timeout was reached. (Terminal state).

---

## 4. Detailed Feature Specifications & Acceptance Criteria

### 4.1 Dual-Track Routing Logic
The Telethon ingestion listener must dynamically route jobs based on their origin.
* **Logic:** Upon receiving a new media message, extract the `chat_id`. 
* **Branch A (Instant):** If `chat_id` is in `TG_INSTANT_CHATS`, the state machine follows `NEW` -> `DOWNLOADING` -> `VALIDATING` -> `READY`.
* **Branch B (Moderated):** If `chat_id` is in `TG_MODERATED_CHATS`, the state machine halts at `PENDING_APPROVAL` immediately after returning `True` from the validation phase.
* **Acceptance Criteria:** A file posted to a moderated group stops at `PENDING_APPROVAL` in the DB and is NOT picked up by the `APScheduler` publishing loop.

### 4.2 Interactive Moderation Bot Interface
The notification module (`app/notifications/bot_notifier.py`) must be upgraded to run an active polling loop using `python-telegram-bot`.

* **Trigger:** When a job enters `PENDING_APPROVAL`, send a DM to `TG_ADMIN_CHAT_ID`.
* **Payload Structure:** * The downloaded media file.
  * The original caption.
  * An `InlineKeyboardMarkup` containing two buttons: 
    * `[🟢 Approve]` (Callback data: `approve_{job_id}`)
    * `[🔴 Decline]` (Callback data: `decline_{job_id}`)
* **Callback Handling:**
  * **On Approve:** Update the database job status to `APPROVED_QUEUED`.
  * **On Decline:** Update the database job status to `REJECTED`. Immediately call `os.remove()` on the associated `media_path`.
  * **UI Update:** Upon either click, the bot MUST edit the original message to remove the inline keyboard and append a confirmation string (e.g., `\n\n✅ APPROVED` or `\n\n❌ DECLINED`) to prevent duplicate clicks.

### 4.3 Telegram 50MB Limit Exception Handling
The Telegram Bot API strictly limits outbound media uploads to 50MB. If a video from a moderated group exceeds this, the bot will crash if it attempts to send the video file.

* **Pre-Check:** Before sending the approval message, calculate `os.path.getsize(media_path)`.
* **Threshold:** 50,000,000 bytes.
* **Exception Flow:** If the file exceeds the threshold:
  * Do NOT attach the media. Send a text-only message.
  * Format the text as: 
    ```text
    ⚠️ Video too large to preview (>50MB).
    
    Caption: {caption}
    Source Link: [https://t.me/c/](https://t.me/c/){stripped_chat_id}/{message_id}
    ```
    *(Note: For private channels, Telegram links require stripping the `-100` prefix from the chat_id. For example, chat `-100123456` becomes `https://t.me/c/123456/{message_id}`)*.
  * Attach the exact same `[🟢 Approve]` and `[🔴 Decline]` inline buttons.

### 4.4 The 1-Hour Chrono-Throttle (Queue Pacing)
The `APScheduler` loop must act as a gatekeeper for `APPROVED_QUEUED` jobs to ensure they are spaced out by exactly 60 minutes.

* **Throttle Evaluation Logic:**
  1. The scheduler selects all jobs where `status == APPROVED_QUEUED`.
  2. If the queue is empty, exit the throttle check.
  3. If the queue has items, execute a SQL join between `jobs` and `telegram_messages`.
  4. Query for the most recent `updated_at` timestamp where `status == DONE` AND `chat_id` is inside `TG_MODERATED_CHATS`.
  5. **Decision:** If `datetime.now(timezone.utc) - last_published_time < timedelta(hours=1)`, do nothing. The jobs wait.
  6. **Action:** If the delta is > 1 hour (or if no moderated posts have ever been published), select the OLDEST job in `APPROVED_QUEUED` and transition it to `PUBLISHING`.
* **Acceptance Criteria:** Instant jobs (`READY`) are processed immediately. Moderated jobs (`APPROVED_QUEUED`) are processed one-by-one, strictly spaced 60 minutes apart.

### 4.5 The 85-Hour Auto-Purge Watchdog
To prevent neglected approvals from bloating the host machine's hard drive.
* **Logic:** Add a routine to the `APScheduler` watchdog loop. 
* **Query:** Find all jobs where `status == PENDING_APPROVAL` AND `updated_at < datetime.now(timezone.utc) - timedelta(hours=85)`.
* **Action:** For each stale job, transition status to `REJECTED`, delete the file via `os.remove(media_path)`, and log an `AUTO_EXPIRED` event in the `events` table.

---

## 5. Granular Implementation Task Breakdown (For AI Execution)

1. **Dependency & DB Setup**
   - Install `python-telegram-bot`. Update `requirements.txt`.
   - Update `.env.example` configurations.
   - Update `JobStatus` Enum in `models.py`.

2. **Ingestion Splitting (`telethon_client.py`)**
   - Import `.env` variables `TG_INSTANT_CHATS` and `TG_MODERATED_CHATS`.
   - Implement the conditional routing logic directly after the `VALIDATING` phase check.

3. **Bot Refactoring (`bot_notifier.py`)**
   - Replace the `requests.post` Notification bot with a `telegram.ext.Application` polling bot.
   - Implement `CommandHandler` (optional, for basic health checks) and `CallbackQueryHandler` (for the buttons).
   - Implement the 50MB `os.path.getsize()` logic and the `-100` prefix stripping for the source link.
   - Ensure the bot runs via `asyncio.create_task()` or `asyncio.gather()` inside `main.py` without blocking the Telethon client.

4. **Scheduler Modification (`state_machine.py`)**
   - Modify the `process_queue` function to handle `APPROVED_QUEUED` jobs.
   - Implement the database timestamp check against previously published moderated jobs.
   - Ensure `READY` (Instant) jobs bypass this check entirely.

5. **Watchdog Upgrade (`monitoring.py` or equivalent)**
   - Implement the 85-hour sweep function.
   - Register it with `APScheduler` to run every 60 minutes.