# Product Requirements Document (PRD): FlowRelay OS v2.0
**Status:** Approved
**Version:** 2.0
**Phase:** Core Architecture & UX Definition

## 1. Objective & System Overview
FlowRelay v2.0 transitions the platform from a single-channel Telegram-to-Instagram automation script into a resilient, platform-agnostic **Content Operating System (OS)**. 

The system must decouple brand-specific logic from publishing logic, support multi-format media (Single Images, Carousels, Vertical Reels), implement intelligent perceptual deduplication, enforce strict time-window scheduling (IST), and track post-performance metrics via an internal analytics engine. The Telegram interface acts as the central interactive "Studio Hub" for all human-in-the-loop approvals.

---

## 2. Target Directory Architecture
To support multi-platform extensibility, the codebase must be refactored into a strict modular architecture. The agent must strictly adhere to this folder structure:

```text
flowrelay_os/
├── config/              # Environment variables, constants, IST timezone configs
├── database/            # SQLite models, DB session, CRUD operations
├── publishers/          # Abstract base classes & platform drivers (instagram.py, facebook.py)
├── ingestion/           # Telethon channel listener & interactive Telegram Bot
├── scheduler/           # APScheduler cron engine, time-window logic, DLQ, telemetry
├── utils/               # Perceptual hashing (pHash/dHash), Cloudflare checks, validators
├── downloads/           # Ephemeral local storage for media processing
├── logs/                # System application and error logs
├── main.py              # Asyncio entry point & event loop aggregator
└── requirements.txt

```

---

## 3. Dual-Ingestion Pathways

The system must support two independent methods for ingesting media into the state machine.

### A. Automated Channel Scraping

The existing Telethon listener will continue to monitor configured channels, download media, apply perceptual hashing (pHash) for deduplication, and transition jobs to the `IN_REVIEW` state.

### B. Bidirectional Manual & Album Ingestion (The Studio Hub)

The interactive Telegram bot must accept user-initiated media uploads sent directly via DM to the bot.

* **Album Buffer:** When a user uploads multiple photos/videos as an album, Telegram sends them as separate messages with identical `media_group_id` tags. The ingestion router must implement a **2-second asyncio buffer** to group these assets together into a single `CAROUSEL` job rather than treating them as separate single-image jobs.
* **Context Extraction:** Any text attached to the media upload must be extracted as base context.
* **AI Processing Hook:** Manual uploads will be routed through a Gemini Vision API utility to automatically generate a brand-consistent caption, extract hashtags, and assign a virality/confidence score before presenting the Approval Card to the admin.

---

## 4. The 6-Action Interactive Studio Hub (Telegram UX)

Every job entering the `IN_REVIEW` state must trigger an Approval Card sent to the admin's Telegram DM. The card must include the generated caption, AI scores, and an inline keyboard with exactly 6 actions.

1. **`[ 🚀 Auto-Publish ]`**
* **Action:** Transitions the job to `APPROVED`. The scheduler will pick it up during the next valid IST engagement window.


2. **`[ 🎵 DL & Copy Caption ]`**
* **Action:** Designed for manual posting (e.g., using trending Instagram audio). Sends the raw media file back to the admin.
* **UX Constraint:** Because Telegram bots cannot natively trigger a mobile device's clipboard, the bot must send a follow-up message containing *only* the caption formatted inside a monospace code block (``caption text``). This allows the admin to tap the message once on iOS/Android to instantly copy it to their clipboard.


3. **`[ ✏️ Edit Caption ]`**
* **Action:** Puts the bot into a "listening" state. The admin replies to the message with new text. The DB `cjp_caption` field is updated dynamically without restarting the ingestion loop.


4. **`[ 🔄 Regenerate ]`**
* **Action:** Triggers a re-prompt to the Gemini LLM to write a new caption/hashtag set. Updates the preview card upon completion.


5. **`[ ⏰ Delay 2 Hours ]`**
* **Action:** Edits the job's target publishing timestamp, pushing it forward by exactly 120 minutes. Useful for spreading out dense content queues.


6. **`[ 🗑️ Decline / Archive ]`**
* **Action:** Transitions the job to `DECLINED`, deletes all local ephemeral files from the `/downloads` directory, and clears the inline keyboard to prevent ghost clicks.



---

## 5. Extensibility & Publisher Decoupling

The core state machine must never contain Meta Graph API logic directly.

* All API interactions must occur via modular scripts inside the `/publishers` directory.
* The system will utilize an abstract `BasePublisher` class defining methods like `create_container()`, `check_status()`, and `publish()`.
* This allows future integration of `publishers/youtube.py` or `publishers/threads.py` simply by instantiating a new driver class.