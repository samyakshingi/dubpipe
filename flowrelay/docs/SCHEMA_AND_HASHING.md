# Data Schema & State Machine Architecture
**Status:** Approved
**Version:** 2.0
**Phase:** Database Engine & Deduplication Logic

## 1. Relational Database Schema (SQLite)
The application will utilize SQLAlchemy to build a relational mapping across four core tables. The schema must use WAL (Write-Ahead Logging) to prevent database lockups during concurrent asynchronous read/writes.

### A. `brands` Table
Manages multi-brand profiles, allowing FlowRelay to act as an OS for multiple Instagram accounts.
* `brand_id`: Integer, Primary Key, Auto-increment.
* `brand_name`: String, Unique (e.g., "JoyMart", "FlowRelay_Test").
* `tone_prompt`: Text (Instructions passed to the Gemini LLM for caption generation).
* `is_active`: Boolean, Default `True`.

### B. `jobs` Table
The overarching lifecycle tracker for a piece of ingested content.
* `job_id`: Integer, Primary Key.
* `brand_id`: Integer, ForeignKey(`brands.brand_id`).
* `source_platform`: String (e.g., "TELEGRAM_AUTO", "TELEGRAM_MANUAL").
* `source_url`: String (Original Telegram deep link if applicable).
* `raw_content`: JSON (Stores the original caption and metadata).
* `status`: Enum -> `QUEUED`, `IN_REVIEW`, `REGENERATE_REQUESTED`, `APPROVED`, `PUBLISHED`, `FAILED_PUBLISH`, `EXPIRED`, `DECLINED`.
* `retry_count`: Integer, Default `0`.
* `error_log`: Text (Stores DLQ exception stack traces).
* `ai_virality_score`: Integer (0-100).
* `ai_confidence_score`: Integer (0-100).
* `created_at`: DateTime (UTC).
* `updated_at`: DateTime (UTC).

### C. `posts` Table
Contains the actual media payloads and platform-ready text strings linked to a specific Job.
* `post_id`: Integer, Primary Key.
* `job_id`: Integer, ForeignKey(`jobs.job_id`).
* `brand_id`: Integer, ForeignKey(`brands.brand_id`).
* `headline`: String (Optional visual hook).
* `cjp_script`: Text (Internal notes/script if applicable).
* `cjp_caption`: Text (The final, AI-generated or human-edited caption).
* `hashtags`: JSON (Array of string hashtags).
* `media_type`: Enum -> `REEL`, `SINGLE_IMAGE`, `CAROUSEL`.
* `asset_paths`: JSON (Array of local file paths in `/downloads`).
* `cover_image_path`: String.
* `sha256_hash`: String (For strict binary checking).
* `phash`: String (Perceptual Hash string).
* `dhash`: String (Difference Hash string).
* `review_status`: Enum -> `PENDING`, `APPROVED`, `REJECTED`, `MODIFIED`.
* `approved_at`: DateTime (UTC).
* `target_publish_time`: DateTime (UTC) (Modified by "Delay 2 Hours" button).

### D. `analytics` Table
Stores performance metrics scraped dynamically after publishing.
* `analytics_id`: Integer, Primary Key.
* `post_id`: Integer, ForeignKey(`posts.post_id`).
* `platform`: String (e.g., "INSTAGRAM").
* `external_post_id`: String (The Meta Graph API Media ID).
* `impressions`: Integer.
* `reach`: Integer.
* `likes`: Integer.
* `comments`: Integer.
* `shares`: Integer.
* `saves`: Integer.
* `watch_time_seconds`: Float.
* `fetched_at`: DateTime (UTC).

---

## 2. Advanced Perceptual Hashing (pHash) Deduplication
Version 1.0 relied strictly on SHA-256. If a Telegram source slightly cropped an image or compressed it differently, the SHA-256 hash changed, and duplicates bypassed the filter.

Version 2.0 implements visual embedding comparisons using the `imagehash` Python library.

### Implementation Logic:
1. **Extraction:** When a media file is downloaded, generate three hashes:
   * **SHA-256:** Standard cryptographic binary hash.
   * **pHash (Perceptual):** `imagehash.phash(Image.open(file_path))`
   * **dHash (Difference):** `imagehash.dhash(Image.open(file_path))`
   * *(Note: For videos, use `ffmpeg-python` to silently extract the first frame at `00:00:01`, then pass that frame to `imagehash`.)*
2. **Comparison:** 
   * Before inserting a new `Post` record, query the database for all existing `phash` values.
   * Use the Hamming Distance algorithm to compare the new pHash against existing pHashes.
3. **Threshold:** 
   * If the Hamming Distance is $\le 5$, the visual similarity is virtually identical. 
   * **Action:** Flag the incoming media as a duplicate, log it as rejected, and delete the ephemeral file without alerting the admin.

---

## 3. The Job Lifecycle State Machine

The progression of a job is strictly governed by the `status` column in the `jobs` table.

```text
[ INGESTION ] ────> [ QUEUED ] (System processing: Hashing, AI Gen)
                        │
                        ▼
                  [ IN_REVIEW ] <────────┐ (AI Regeneration loop)
                        │                │
      ┌─────────┬───────┴───────┬────────┴────────┐
      ▼         ▼               ▼                 ▼
[DECLINED]  [EXPIRED]      [REGENERATE]      [ APPROVED ]
(Trash)   (6-hr Timeout)                     (Added to active queue)
                                                  │
                                                  ▼ (Time-window met)
                                             [ PUBLISHING ]
                                                  │
                                          ┌───────┴───────┐
                                          ▼               ▼
                                    [ PUBLISHED ]   [ FAILED_PUBLISH ]
                                                    (Retries exhausted)