# Product Requirements Document (PRD)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved for Implementation

## 1. Overview
The Content Automation Engine is a self-hosted, lightweight pipeline designed to run 24/7 on a Windows machine. It continuously monitors designated Telegram groups/channels, downloads media, processes it, and publishes it to an Instagram Professional account completely autonomously.

The system is designed for a "simple, boring, and reliable" volume (1-5 posts per day). It prioritizes stability and low maintenance over complex distributed architecture.

## 2. Goals & Non-Goals

### 2.1 Goals
* **Fully Automated Pipeline:** Zero human intervention required between a Telegram post appearing and the Instagram post going live.
* **100% Free / Self-Hosted:** No ongoing cloud costs, utilizing a local Windows environment and free API tiers.
* **Robust State Management:** Recover gracefully from network drops, API rate limits, or unexpected machine restarts without losing queue state or double-posting.
* **API-First Approach:** Utilize Meta's official Instagram Graph API to avoid the fragility of UI scraping or browser automation.
* **Diagnostic Visibility:** Alert the administrator via a Telegram DM upon successful publication or pipeline failure.

### 2.2 Non-Goals (For Version 1)
* **Multi-Platform Publishing:** V1 strictly supports Telegram to Instagram. Facebook, X, or LinkedIn plugins are deferred to V2.
* **Advanced AI Pipelines:** Caption rewriting, OCR, and AI-generated Reels are out of scope for V1 to ensure baseline pipeline stability.
* **Distributed Architecture:** We will not use PostgreSQL, Redis, or Celery. A single-node SQLite database and in-process scheduler are sufficient for the target volume.

## 3. Core Features & Capabilities

### 3.1 Telegram Ingestion
* Authenticate using a persistent Telethon session (`.session` file).
* Listen for incoming `Message` events from specific target chat IDs.
* Extract text (captions) and download raw media attachments to a local disk.
* Generate a SHA-256 hash of downloaded media to detect and reject duplicate content.

### 3.2 Network Bridging (The Local Media Server)
* Because Meta's Graph API requires a public URL to ingest media, the system will run a local background HTTP server pointing to the `downloads/` directory.
* Integrate a Cloudflare Quick Tunnel (`cloudflared`) to expose this local server securely to the internet.

### 3.3 Media Validation
* Ensure downloaded media adheres to Instagram's constraints before attempting API upload.
* **Images:** Check resolution and aspect ratio constraints (between 1.91:1 and 4:5).
* **Videos:** Check duration, file size, codec (H.264), and audio codec (AAC).
* *Note: Media that fails validation will simply fail the job for V1; active FFmpeg/Pillow resizing/transcoding is reserved for a future iteration.*

### 3.4 Instagram Publishing
* Use the Instagram Graph API (linked to a Facebook Page) to upload content.
* Handle the two-step API flow asynchronously:
    1. Send the Cloudflare public URL to Meta to create a media container.
    2. Poll Meta's processing status until `FINISHED`, then execute the final publish call.

### 3.5 State Machine & Queue Engine
* A persistent queue powered by `APScheduler` tracking jobs through strict states: `NEW` → `DOWNLOADING` → `VALIDATING` → `READY` → `PUBLISHING` → `VERIFYING` → `DONE` (or `FAILED`).

## 4. User Interaction & Notifications
Since the system runs headlessly, the primary interface is a Telegram Bot (distinct from the Telethon client) used for notifications.
* **Success Alert:** Triggers when a job reaches `DONE`. Includes the Instagram permalink.
* **Failure Alert:** Triggers when a job reaches `FAILED`. Includes the specific error reason (e.g., `rate_limit_exceeded`, `invalid_media_format`).

## 5. Architectural Principles
1.  **Immutability of Queue State:** The SQLite database is the ultimate source of truth. If the Python process crashes during an upload, restarting the script will pick up the job exactly where it left off.
2.  **No Cloud Storage:** By bridging the local file system to Meta via Cloudflare, we eliminate the need for AWS S3 or Cloudinary. Files are physically deleted from the hard drive once the job reaches `DONE`.
3.  **Modular Isolation:** The Telethon listener, the APScheduler loop, and the network bridge operate concurrently but are logically decoupled, ensuring one component's delay doesn't block the others.