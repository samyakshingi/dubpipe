# Telegram Listener Module (`TELEGRAM.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Overview and Responsibilities
The Telethon module acts as the ingestion point for the entire Content Automation Engine. Its strict responsibility is to monitor explicitly designated Telegram sources (groups or channels), capture incoming media, download it locally, and safely insert a `NEW` job into the SQLite database.

Because the main processing queue runs synchronously via `APScheduler`, the Telethon listener operates in its own isolated `asyncio` event loop.

## 2. Configuration & Authentication
To operate reliably without triggering Telegram's spam filters, the module must utilize a persistent session file and authenticate as a normal user client.

### 2.1 Environmental Variables
The following variables must be loaded from the `.env` file:
* `TG_API_ID`: Integer obtained from `my.telegram.org`.
* `TG_API_HASH`: String obtained from `my.telegram.org`.
* `TG_TARGET_CHATS`: A comma-separated list of integer Chat IDs (or strings/usernames) the client is allowed to monitor.

### 2.2 Session Management
Telethon natively supports SQLite for its session management. The client must be initialized securely targeting the `sessions/` directory.

```python
from telethon import TelegramClient

client = TelegramClient('sessions/listener_client', TG_API_ID, TG_API_HASH)

```

*Note: The first time this client runs, it will require manual intervention in the terminal to input the OTP code sent to your Telegram app. Subsequent runs will use the `.session` file autonomously.*

## 3. The Event Listener Pipeline

The module binds to Telethon's `events.NewMessage` hook, strictly filtering for incoming media within the allowed chats.

### 3.1 Basic Event Handler Structure

```python
from telethon import events

@client.on(events.NewMessage(chats=TARGET_CHATS))
async def handle_new_message(event):
    if not event.message.media:
        return # Ignore text-only messages
    
    # Pass to the download and database ingestion pipeline
    await process_incoming_media(event.message)

```

## 4. Media Download & Hashing Pipeline

To prevent the pipeline from duplicating content (e.g., if a channel admin forwards the same video twice), the file must be uniquely identified by its contents, not just its Telegram message ID.

### 4.1 SHA-256 Hashing Mechanism

We calculate the SHA-256 hash of the binary file *immediately* after it finishes downloading to the `downloads/` folder.

1. **Download:** Use `event.message.download_media(file="downloads/")` to pull the raw asset.
2. **Hash Computation:** Stream the file through Python's `hashlib` to generate a lightweight string representation.

```python
import hashlib

def compute_file_hash(filepath, chunk_size=8192):
    hasher = hashlib.sha256()
    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            hasher.update(chunk)
    return hasher.hexdigest()

```

### 4.2 Duplicate Rejection

Before inserting a new job into the pipeline, the listener queries the `telegram_messages.media_hash` index. If the hash exists, the script executes `os.remove(filepath)` to clean up the duplicate and aborts the ingestion gracefully.

## 5. Thread-Safe Database Ingestion

Because Telethon runs on an `asyncio` event loop and the SQLite SQLAlchemy engine established in `DATABASE.md` is synchronous (using a standard `sqlite3` driver), direct database calls inside the async handler will block the event loop and can cause database locking issues.

### 5.1 Utilizing `run_in_executor`

To safely bridge the async listener and the synchronous SQLite database, database inserts must be dispatched to a background thread using `asyncio.to_thread` (Python 3.9+).

### 5.2 Database Insert Logic

The ingestion function must execute a single atomic transaction that:

1. Creates a `Job` with `status = 'NEW'`.
2. Creates a `TelegramMessage` linked to the job via `job_id`.
3. Creates a lifecycle `Event` detailing the successful ingestion.

```python
import asyncio
from app.database.session import SessionLocal
from app.database.models import Job, JobStatus, TelegramMessage, Event

def db_insert_new_job(message_id, chat_id, caption, media_path, media_hash):
    with SessionLocal() as db:
        try:
            # 1. Deduplication Check
            existing = db.query(TelegramMessage).filter_by(media_hash=media_hash).first()
            if existing:
                return False # Duplicate found
            
            # 2. Create Job
            new_job = Job(status=JobStatus.NEW)
            db.add(new_job)
            db.flush() # Generate job.id
            
            # 3. Create Telegram Metadata
            tg_msg = TelegramMessage(
                message_id=message_id,
                chat_id=chat_id,
                job_id=new_job.id,
                caption=caption,
                media_path=media_path,
                media_hash=media_hash
            )
            db.add(tg_msg)
            
            # 4. Log Event
            db.add(Event(
                job_id=new_job.id,
                event_type="INGESTED",
                details={"source_chat": chat_id, "message_id": message_id}
            ))
            
            db.commit()
            return True
        except Exception as e:
            db.rollback()
            raise e

# Usage inside the async handler:
# success = await asyncio.to_thread(db_insert_new_job, msg_id, chat_id, text, path, file_hash)

```

## 6. Edge Cases & Resilience

### 6.1 Albums / Grouped Media

By default, Telegram sends albums (multiple photos/videos in one post) as distinct `NewMessage` events sharing a common `grouped_id`. For Version 1, each item in an album will be treated as an individual `Job` and posted to Instagram as a standalone piece of media. Handling Instagram Carousel uploads is reserved for V2.

### 6.2 Connection Drops

Telethon natively handles automatic reconnections to the Telegram API if the network interface drops. No custom wrapper is needed for socket timeouts. The `client.run_until_disconnected()` command keeps the loop alive indefinitely.

### 6.3 Cleanup on Failure

If the `to_thread` database ingestion fails (e.g., due to a rare SQLite lock timeout), the `except` block in the async handler must proactively run `os.remove(media_path)` to ensure the `downloads/` directory does not fill up with orphaned media files.
