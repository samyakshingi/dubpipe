# Database Schema Specification (`DATABASE.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Database Selection & Storage Profile
The storage layer uses a single-file embedded **SQLite** engine located at `database/app.db`. Given the targeted workload profile of 1–5 operations per day, a client-server architecture like PostgreSQL introduces unnecessary operational overhead. 

To ensure thread safety between the background write routines (Telethon, APScheduler) and concurrent read routines (Internal HTTP Server), the engine must be initialized with Write-Ahead Logging (WAL) and memory-mapped I/O.

### 1.1 Connection Optimization Settings
Upon establishing every connection instance, the application must immediately execute the following configuration primitives:

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```

## 2. Logical Entity Relationships

The data model utilizes a highly consolidated, strict relational pattern. Instead of separate execution log tables, lifecycle historical traces are offloaded to an open-schema event log.

  +-----------------------+
  |         jobs          |
  +-----------------------+
  | PK | id               | <==============+
  |    | status           |                | (1:1 Relationship)
  |    | created_at       |                |
  |    | updated_at       |                |
  |    | fail_reason      |                |
  +-----------------------+                |
    |                  |                   |
    | (1:N)            | (1:N)             |
    v                  v                   v
+------------------+ +------------------+ +------------------+
|      events      | |telegram_messages | | instagram_posts  |
+------------------+ +------------------+ +------------------+
| PK | id          | | PK | message_id  | | PK | id          |
| FK | job_id      | | PK | chat_id     | | FK | job_id (UQ) |
|    | timestamp   | | FK | job_id      | |    | ig_media_id |
|    | event_type  | |    | caption     | |    | permalink   |
|    | details     | |    | media_path  | |    | published_at|
+------------------+ |    | media_hash  | +------------------+
                     +------------------+

## 3. Data Definition Language (DDL)

```sql
-- 1. Main Execution Tracker
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL CHECK(status IN ('NEW', 'DOWNLOADING', 'VALIDATING', 'READY', 'PUBLISHING', 'VERIFYING', 'DONE', 'FAILED')),
    created_at DATETIME DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW', 'UTC')),
    updated_at DATETIME DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW', 'UTC')),
    fail_reason TEXT NULL
);

-- 2. Ingest Metadata & Deduplication Ledger
CREATE TABLE telegram_messages (
    message_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    caption TEXT NULL,
    media_path TEXT NOT NULL,
    media_hash TEXT NOT NULL,
    PRIMARY KEY (message_id, chat_id),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

-- 3. Outbound Publishing Metadata
CREATE TABLE instagram_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE,
    ig_media_id TEXT NULL,
    permalink TEXT NULL,
    published_at DATETIME NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

-- 4. Open-Schema Structured Audit Trail
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    timestamp DATETIME DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW', 'UTC')),
    event_type TEXT NOT NULL,
    details TEXT NULL, -- JSON String Field
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
```

## 4. Indexing & Optimization Strategy

Because this application runs on SQLite, lookup optimization is focused strictly on preventing sequential table scans during deduplication checks and pipeline event polling.

### 4.1 `idx_telegram_messages_hash`

* **Target Field:** `telegram_messages(media_hash)`
* **Type:** Unique B-Tree Index
* **Purpose:** This index is critical for performance. Before writing a new record, the Telethon listener hashes the incoming file and runs a point lookup query against this column. An explicit index scales this verification to $O(1)$ complexity.

```sql
CREATE UNIQUE INDEX idx_telegram_messages_hash ON telegram_messages(media_hash);
```

### 4.2 `idx_jobs_status`

* **Target Field:** `jobs(status)`
* **Type:** Standard B-Tree Index
* **Purpose:** Optimizes the polling performance of the APScheduler loop. Every 3 minutes, the scheduler selects records where `status NOT IN ('DONE', 'FAILED')`. This index eliminates full-table scans during every execution tick.

```sql
CREATE INDEX idx_jobs_status ON jobs(status) WHERE status NOT IN ('DONE', 'FAILED');
```

## 5. JSON Schema Specification for `events.details`

The `events` table uses a text-based JSON field to record structured operational payloads. This decouples our database schema from third-party API changes, eliminating the need to alter columns when Meta introduces new API parameters.

### 5.1 `PUBLISHING_TO_VERIFYING` Event State Payload

When a job creates an upstream container, the unique container tracking string must be preserved for subsequent polling iterations.

```json
{
  "container_id": "17841400000000000",
  "media_type": "VIDEO",
  "cloudflare_ingress_url": "https://words-bridge.trycloudflare.com/vid_9821.mp4"
}
```

### 5.2 `FAILED` Event State Payload

When a state machine transitions into an abort scenario, any error data returned directly by the Graph API or the OS network boundary must be converted to an immutable log string.

```json
{
  "phase": "VERIFYING",
  "error_type": "OAuthException",
  "api_code": 368,
  "api_subcode": 1404001,
  "message": "The video file could not be processed. Please verify the encoding profiles."
}
```