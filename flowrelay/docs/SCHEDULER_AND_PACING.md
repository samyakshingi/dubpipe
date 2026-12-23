# Scheduler & Pacing Engine Architecture
**Status:** Approved
**Version:** 2.0
**Phase:** Cron Engine, Throttling, & Telemetry

## 1. IST-Aware Engagement Windows
FlowRelay must optimize organic reach by restricting automated publishing strictly to peak Indian Standard Time (IST) engagement slots. The scheduler engine (`/scheduler/cron_engine.py`) must use Python's built-in `zoneinfo` to handle timezones natively, avoiding naive UTC arithmetic errors.

**Required Timezone Mapping:** `ZoneInfo("Asia/Kolkata")`

**Active Publishing Windows (IST):**
* Morning Slot: `08:00:00` to `10:00:00`
* Evening Slot: `19:00:00` to `22:00:00`

### Implementation Logic:
The primary `APScheduler` loop evaluates `APPROVED` jobs every 5 minutes.
1. Determine current IST time.
2. If current time falls outside the active windows, the queue processor gracefully exits.
3. If inside the window, proceed to the Pacing check.

---

## 2. The 1-Hour Chrono-Pacing Throttle
Even within an active window, the engine must prevent API spamming and shadowbans by enforcing an absolute minimum cooldown between consecutive publications.

* **Database Check:** Query the `jobs` table for the most recent `updated_at` timestamp where `status == PUBLISHED` for the target `brand_id`.
* **Validation:** If `current_time - last_published_time < timedelta(hours=1)`, the queue holds.
* **Execution:** If > 1 hour, the scheduler selects the oldest `APPROVED` job (FIFO) and transitions it to `PUBLISHING`.
* **Delay Override:** If a job has a `target_publish_time` set in the future (via the "Delay 2 Hours" button), the scheduler must skip that specific job until its target time is met.

---

## 3. Automated Maintenance & Cleanup Routines
To ensure the system runs endlessly on a local machine without human intervention, background watchdog tasks must continuously prune stale data.

### A. The 6-Hour Auto-Expirer (Stale Approvals)
* **Trigger:** Runs hourly.
* **Target:** Jobs where `status == IN_REVIEW`.
* **Logic:** If `datetime.now(timezone.utc) - created_at > timedelta(hours=6)`, transition the job to `EXPIRED`.
* **Action:** Purge associated media from `/downloads` to free disk space. Send a silent update to the Telegram admin UI altering the message text to `⌛ EXPIRED - No action taken.`

### B. The 24-Hour Garbage Collector (Disk Safety)
* **Trigger:** Runs daily at 02:00 AM IST.
* **Target:** Jobs where `status IN (PUBLISHED, DECLINED, EXPIRED)`.
* **Logic:** Ensure any residual files inside the `asset_paths` array older than 24 hours are forcibly removed via `os.remove()`.

---

## 4. Resilience: Dead-Letter Queue (DLQ) & Exponential Backoff
Meta's Graph API and Cloudflare Tunnels are prone to temporary network drops. The publisher must implement retry logic to handle these gracefully.

* **Retry Logic:** If an upload fails, increment the `retry_count` in the `jobs` table.
* **Backoff Curve:** Schedule the next attempt using $2^n \times 60$ seconds (e.g., Retry 1 = 2 mins, Retry 2 = 4 mins, Retry 3 = 8 mins).
* **DLQ Transition:** If `retry_count >= 3`, transition the job to `FAILED_PUBLISH`. 
* **Logging:** Write the traceback exception explicitly into the `error_log` text column for later debugging.

---

## 5. Daily Telemetry Reporting
At exactly 08:00 AM IST daily, a scheduled task gathers system health metrics from the SQLite database and dispatches a concise morning briefing to the `TG_ADMIN_CHAT_ID`.

**Message Layout Blueprint:**
```text
📊 FlowRelay Daily Telemetry
Date: 04-Aug-2026

✅ Published: 4
⏳ Queued: 2
🗑️ Declined/Expired: 7
❌ Errors (DLQ): 0

System Status: 🟢 HEALTHY
Disk Usage: 450 MB / 50 GB