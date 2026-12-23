# Test Plan & Quality Assurance (`TESTING.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Testing Strategy Overview
Because this system will be implemented iteratively by an AI agent (Antigravity), the testing strategy is divided into **Automated Unit Tests** (to be written and executed by the agent during development) and **Manual End-to-End (E2E) Validation** (to be performed by the human administrator prior to production deployment).

The testing framework of choice is `pytest`. 

## 2. Automated Unit Tests (Agent Execution)

The agent must create a `tests/` directory and write unit tests for each decoupled module, mocking external network calls to ensure fast, deterministic testing without hitting API rate limits.

### 2.1 Database & Schema (`test_database.py`)
* **Test Database Initialization:** Verify that SQLAlchemy successfully creates `app.db` in a temporary directory with all four tables.
* **Test Deduplication Logic:** Insert a `TelegramMessage` with a specific `media_hash`. Attempt to insert a second record with the identical hash and assert that SQLAlchemy throws an `IntegrityError`.
* **Test Cascade Deletion:** Delete a `Job` row and assert that the associated rows in `telegram_messages`, `instagram_posts`, and `events` are automatically deleted.

### 2.2 Media Validation (`test_media.py`)
* **Test Image Validation (Pillow):**
  * Provide a valid 4:5 JPEG; assert it returns `True`.
  * Provide a 16:9 JPEG (invalid aspect ratio); assert it returns `False` and an explicit error message.
  * Provide a dummy file exceeding 8MB; assert it returns `False`.
* **Test Video Validation (FFprobe mock):**
    * Mock `ffmpeg.probe` to return a dictionary simulating an H.264 video with AAC audio, 45 seconds long; assert `True`.
    * Mock an MKV codec response; assert it returns `False`.

### 2.3 Graph API Publisher (`test_publisher.py`)
* **Mock Container Creation:** Use the `responses` library to intercept the POST request to `/{IG_USER_ID}/media`. Return a dummy JSON `{"id": "12345"}` and assert the function returns `12345`.
* **Mock Status Polling:** Intercept the GET request to `/{container_id}?fields=status_code`. 
    * Return `{"status_code": "IN_PROGRESS"}`; assert the function passes without triggering publish.
    * Return `{"status_code": "ERROR"}`; assert the function throws the appropriate failure exception.
* **Mock Final Publishing:** Intercept the POST request to `/{IG_USER_ID}/media_publish`. Return `{"id": "98765"}`; assert the function returns the correct Instagram Media ID.

### 2.4 State Machine Logic (`test_state_machine.py`)
* **Test State Transitions:** Programmatically inject a `Job` with status `NEW`. Trigger the `JobProcessor`. Mock the download and validation steps, and assert the `Job` reaches the `VERIFYING` state.
* **Test Crash Recovery Reversion:** Inject a `Job` directly into the `PUBLISHING` state. Run the startup recovery function and assert the status is safely reverted to `READY`.

## 3. Manual End-to-End (E2E) Validation (Human Execution)

Since the pipeline relies on live Meta servers, Cloudflare networking, and Telegram MTProto connections, the administrator must manually validate the full lifecycle.

### 3.1 Environment Sandbox Preparation
1. Create a private, empty Telegram Group and add your user account.
2. Update the `.env` file to set `TG_TARGET_CHATS` to this test group ID.
3. Start the `cloudflared` tunnel and update the `TUNNEL_URL`.
4. Run `python main.py`.

### 3.2 Test Case 1: The "Happy Path" (Standard Image)
1. **Action:** Send a standard 1:1 square photo into the private Telegram test group with the caption "Test Post 1".
2. **Expected System Behavior:**
    * Terminal logs indicate successful Telethon download.
    * File appears in the `downloads/` folder.
    * Job moves through `VALIDATING` and `PUBLISHING`.
    * Meta fetches the file via the Cloudflare URL.
    * Within ~3 minutes, Job hits `DONE`.
    * The file is deleted from the `downloads/` folder.
    * You receive a Telegram DM from your bot with the live Instagram link.

### 3.3 Test Case 2: The "Happy Path" (Video Reel)
1. **Action:** Send a 15-second, 9:16 vertical MP4 video to the Telegram test group with the caption "Test Reel".
2. **Expected System Behavior:**
    * Job stalls safely in the `VERIFYING` state while Meta processes the video container.
    * Over the next 1-2 scheduler ticks (3-6 minutes), the system repeatedly polls the status.
    * Status switches to `FINISHED`, the reel is published, and you receive the Telegram DM.

### 3.4 Test Case 3: Duplicate Rejection
1. **Action:** Forward the exact same image from Test Case 1 into the Telegram test group.
2. **Expected System Behavior:**
    * The Telethon listener calculates the hash, queries the database, and immediately drops the file. 
    * No new job is added to the database.

### 3.5 Test Case 4: Cloudflare / Network Failure
1. **Action:** Close the `cloudflared` command prompt window to sever the tunnel. Send an image to the Telegram group.
2. **Expected System Behavior:**
    * The system attempts to send the URL to Meta, but Meta cannot reach it.
    * The Job moves to `FAILED`.
    * You receive a Telegram DM stating the job failed (likely an API error indicating Meta couldn't download the media).