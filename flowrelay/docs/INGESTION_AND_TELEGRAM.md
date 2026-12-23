# Ingestion & Telegram Studio Hub Architecture
**Status:** Approved
**Version:** 2.0
**Phase:** Ingestion Routing & User Experience (UX)

## 1. The Dual-Ingestion Router
The ingestion layer (`/ingestion`) monitors incoming messages via the Telegram API (using Telethon and python-telegram-bot) and routes them into the FlowRelay state machine.

### A. Automated Channel Listener (`telethon_scraper.py`)
* Operates in the background, scraping configured `TG_AUTO_CHATS`.
* Silently downloads media, performs the pHash check, and if unique, creates a `Job` in the database with status `QUEUED`.

### B. Manual Studio Drop (`bot_listener.py`)
* Listens to direct messages sent to the Admin Bot by `TG_ADMIN_CHAT_ID`.
* Accepts ad-hoc photos, videos, and text notes.
* Allows the admin to forward posts from other channels directly to the bot for processing.

---

## 2. The 2-Second Album Buffer (Carousel Stitching)
**The Problem:** Telegram does not send an "Album" as a single message entity. It sends 4 photos as 4 rapid-fire individual messages that share a hidden `media_group_id`. If handled naively, this creates 4 separate Single Image jobs.

**The Solution:** Implement an asynchronous buffer map.
1. When a message arrives, check for `media_group_id`.
2. If absent, process immediately as `SINGLE_IMAGE` or `REEL`.
3. If present, add the media asset to a global dictionary: `album_buffer[media_group_id].append(media_path)`.
4. Trigger an `asyncio.create_task` that sleeps for exactly `2.0` seconds.
5. After waking up, lock the `media_group_id`, extract the array of local file paths (up to a maximum of 10), and create a single `Job` mapped to a `CAROUSEL` post type.

---

## 3. The Gemini Vision AI Hook
Before a job transitions from `QUEUED` to `IN_REVIEW`, it must pass through the `/utils/ai_generator.py` hook.

* **Payload Builder:** 
  * Combine the base media (or the first frame of a Reel) + any raw text/captions scraped from Telegram.
  * Append the target brand's `tone_prompt` from the `brands` database table.
* **LLM Request:** Use `google-genai` (Gemini 1.5 Flash or Pro) to analyze the visual and text context.
* **Structured Output (JSON schema):**
  * `cjp_caption`: The optimized Instagram caption (free of Telegram links/formatting).
  * `hashtags`: Array of 5-8 relevant tags.
  * `virality_score`: Integer (0-100).
  * `confidence_score`: Integer (0-100).
* **Save State:** Persist the AI output to the `posts` and `jobs` tables, then transition status to `IN_REVIEW` and dispatch the Approval Card to the Admin.

---

## 4. CallbackQuery Matrix Handler
The `python-telegram-bot` application must implement a robust `CallbackQueryHandler` to process the 6 inline buttons appended to the Approval Card.

**Callback Data Format:** `[action_code]_[job_id]` (e.g., `pub_1042`, `del_1042`).

### Action Specifications:
1. **`pub_{job_id}` (🚀 Auto-Publish):**
   * Change job status to `APPROVED`.
   * UI: Edit message to: `✅ APPROVED - Queued for next valid IST window.` (Remove inline keyboard).
2. **`dl_copy_{job_id}` (🎵 DL & Copy):**
   * Send the local `/downloads` file(s) back to the Admin chat via `send_document()`.
   * **Crucial UX:** Send a subsequent text message containing *only* the caption wrapped in monospace backticks: `` `{cjp_caption}` ``. This triggers Telegram's one-tap copy UI on mobile devices.
   * Update status to `PUBLISHED` (as it is manually handled).
3. **`edit_{job_id}` (✏️ Edit Caption):**
   * Use Telegram's `ForceReply` or a conversation state machine. 
   * Prompt: `Send the new caption for Job #{job_id}:`
   * Once the Admin replies, update `cjp_caption` in the database and re-render the Approval Card.
4. **`regen_{job_id}` (🔄 Regenerate):**
   * Update status to `REGENERATE_REQUESTED`. 
   * Edit message UI to show a loading state: `🔄 Asking Gemini to rewrite...`
   * Re-run the Gemini Vision Hook and push a fresh Approval Card.
5. **`delay_{job_id}` (⏰ Delay 2 Hours):**
   * Update the `target_publish_time` in the `posts` table to `datetime.now(timezone.utc) + timedelta(hours=2)`.
   * Update status to `APPROVED`.
   * UI: Edit message to: `⏰ APPROVED - Delayed by 2 hours.`
6. **`dec_{job_id}` (🗑️ Decline / Archive):**
   * Update status to `DECLINED`.
   * Call `os.remove()` on all associated `asset_paths`.
   * UI: Edit message to: `❌ DECLINED and purged from disk.`