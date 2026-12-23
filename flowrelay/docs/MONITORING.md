# Monitoring & Notifications Module (`MONITORING.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Overview and Responsibilities
Because this application runs headlessly on a minimized Windows laptop, the administrator requires push notifications to monitor its health. The Monitoring module serves two distinct purposes:
1. **Active Notifications:** Alerting the admin immediately when a post is successfully published or explicitly fails.
2. **Passive Watchdog:** Periodically checking the host system (disk space, queue health) to prevent silent crashes before they happen.

## 2. The Notification Engine (Telegram Bot API)
To avoid thread collisions and session file locking with the Telethon listener (which acts as a normal user), the Notification Engine utilizes a separate, standard **Telegram Bot** via direct HTTP requests.

### 2.1 Configuration
You must create a bot via `@BotFather` on Telegram and obtain its token.
* `TG_BOT_TOKEN`: The API token for the notification bot.
* `TG_ADMIN_CHAT_ID`: Your personal Telegram User ID (where the bot will send DMs).

### 2.2 Implementation Logic
The module uses the synchronous `requests` library to hit Telegram's `sendMessage` endpoint. This is lightweight and avoids bringing in secondary Telegram frameworks.

```python
import os
import requests

def send_telegram_alert(message_text):
    bot_token = os.getenv("TG_BOT_TOKEN")
    chat_id = os.getenv("TG_ADMIN_CHAT_ID")
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    
    payload = {
        "chat_id": chat_id,
        "text": message_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Failed to send alert: {e}")

```

### 2.3 Alert Templates

* **Success Alert (Triggered on `DONE`):**
`"✅ <b>Post Published!</b>\n\n<b>Job ID:</b> {job.id}\n<b>Link:</b> {job.instagram_post.permalink}"`
* **Failure Alert (Triggered on `FAILED`):**
`"❌ <b>Job Failed</b>\n\n<b>Job ID:</b> {job.id}\n<b>Phase:</b> {job.status}\n<b>Reason:</b> {job.fail_reason}"`

## 3. The Watchdog (Health Checks)

The Watchdog is a separate function injected into the `APScheduler` loop, configured to run less frequently than the main Job Processor (e.g., every 60 minutes). It checks for environmental degradation.

### 3.1 Check 1: Host Disk Space

Since the application downloads raw media to the Windows `C:\` drive, the watchdog ensures the drive is not nearing capacity.

```python
import shutil

def check_disk_space():
    total, used, free = shutil.disk_usage(os.path.abspath("downloads/"))
    free_gb = free / (2**30)
    if free_gb < 5.0: # Alert if less than 5 GB remains
        send_telegram_alert(f"⚠️ <b>Low Disk Space</b>: Only {free_gb:.1f} GB remaining on host drive.")

```

### 3.2 Check 2: Queue Health (Stale Jobs)

If a job enters a transient state (`DOWNLOADING`, `PUBLISHING`) but the thread crashes before transitioning, it becomes "stuck". The watchdog queries the SQLite database for jobs that haven't updated in over 45 minutes.

```python
from datetime import datetime, timezone, timedelta
from app.database.models import Job, JobStatus

def check_stale_jobs(db_session):
    threshold = datetime.now(timezone.utc) - timedelta(minutes=45)
    stale_jobs = db_session.query(Job).filter(
        Job.status.in_([JobStatus.DOWNLOADING, JobStatus.PUBLISHING, JobStatus.VERIFYING]),
        Job.updated_at < threshold
    ).count()
    
    if stale_jobs > 0:
        send_telegram_alert(f"⚠️ <b>Queue Warning</b>: {stale_jobs} jobs have been stuck in transient states for over 45 minutes.")

```

### 3.3 Check 3: OAuth Exception Interception

Instead of predicting when the 60-day `IG_ACCESS_TOKEN` expires, the watchdog relies on the Publisher module. If the Publisher catches an Instagram Graph API error code `190` (OAuthException), it marks the job as `FAILED` and passes a specific flag to the notifier.

`"🚨 <b>CRITICAL: Token Expired</b>\n\nYour Instagram Graph API token has expired. The queue will pause until you update the .env file and restart the system."`

## 4. System Logging

Standard output logging is configured to track the system's heartbeat locally, which is helpful if you need to open the Windows terminal to debug.

* Use Python's built-in `logging` module.
* Write logs to the terminal (`stdout`) and a rotating file inside the `logs/` directory.
* Set the default level to `INFO`, retaining `DEBUG` only for Graph API response payloads.
