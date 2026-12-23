# Architectural Update: Dual-Track Processing Topology
**Status:** Approved
**Version:** 1.1 (Detailed Specification)

## 1. State Machine Topology & Lifecycle Transitions

This document establishes the structural and architectural specifications required to transition the application into a dual-track routing engine. The system partitions data ingestion based on source channel validation into an **Instant Track** and a **Moderated Track**.

### 1.1 Ingestion Flow Routing Diagram

```text
                        [ Telegram Event Ingestion ]
                                     │
                                     ▼
                                  [ NEW ]
                                     │
                                     ▼
                              [ DOWNLOADING ]
                                     │
                                     ▼
                               [ VALIDATING ]
                                     │
                 ┌───────────────────┴───────────────────┐
                 │ (Source ∈ TG_INSTANT_CHATS)           │ (Source ∈ TG_MODERATED_CHATS)
                 ▼                                       ▼
              [ READY ]                         [ PENDING_APPROVAL ]
                 │                                       │
                 ▼                               ┌───────┴───────┐
           [ PUBLISHING ]                        ▼ (Approve)     ▼ (Decline / 85hr Expire)
                 │                       [ APPROVED_QUEUED ]  [ REJECTED ]
                 ▼                               │               │
             [ VERIFYING ]                       │ (1hr Cooldown)│ (Purge Local File)
                 │                               ▼               ▼
                 ▼                         [ PUBLISHING ]    [ TERMINAL ]
              [ DONE ]                           │
                                                 ▼
                                           [ VERIFYING ]
                                                 │
                                                 ▼
                                              [ DONE ]

```

### 1.2 Comprehensive State Matrix

| State | Source Track | Triggering Event | Target State on Success | Target State on Failure |
| --- | --- | --- | --- | --- |
| `NEW` | Both | Telethon message detection | `DOWNLOADING` | `FAILED` |
| `DOWNLOADING` | Both | Local I/O file stream open | `VALIDATING` | `FAILED` |
| `VALIDATING` | Both | Pillow / FFprobe execution | `READY` (Instant) <br>

<br> `PENDING_APPROVAL` (Mod) | `FAILED` |
| `PENDING_APPROVAL` | Moderated | Admin dispatch message sent | `APPROVED_QUEUED` (Click) | `REJECTED` (Click / 85hr) |
| `APPROVED_QUEUED` | Moderated | Admin interaction callback | `PUBLISHING` (Passed 1hr) | `FAILED` |
| `READY` | Instant | Validation checks passed | `PUBLISHING` | `FAILED` |
| `PUBLISHING` | Both | APScheduler loop execution | `VERIFYING` | `FAILED` |
| `VERIFYING` | Both | Container validation polling | `DONE` | `FAILED` |

---

## 2. Concurrency Model & Asyncio Event Loop Strategy

To sustain a zero-cost local architecture running headlessly, the system eliminates independent daemon subprocesses or heavy message queues. Instead, it aggregates all execution layers inside a single-threaded, multi-tasking cooperative event loop managed by `asyncio`.

### 2.1 Co-Routine Task Orchestration

The system initializes two permanent asynchronous network pollers alongside the cron scheduler. These tasks must share the exact same event loop space to prevent thread context-switch overhead and memory leakage.

```text
┌───────────────────────────────── Unified Asyncio Event Loop ─────────────────────────────────┐
│                                                                                              │
│  ┌─────────────────────────┐     ┌─────────────────────────┐     ┌─────────────────────────┐  │
│  │     Telethon Worker     │     │  Python-Telegram-Bot    │     │   APScheduler Engine    │  │
│  │  (Inbound Event Stream) │     │  (Callback Polling Loop)│     │ (State Worker Ticks)    │  │
│  └────────────┬────────────┘     └────────────┬────────────┘     └────────────┬────────────┘  │
│               │                               │                               │               │
│               ▼                               ▼                               ▼               │
│      [SQLite WAL Engine] <───────────> [Memory Cache] <───────────> [Local Data Directory]    │
└──────────────────────────────────────────────────────────────────────────────────────────────┘

```

### 2.2 Entry-Point Boot Execution Pattern

The root initialization routine inside `main.py` coordinates the simultaneous startup sequence using `asyncio.gather`.

```python
import asyncio
import logging
from app.database.session import init_db_tables
from app.listener.telethon_client import run_telethon_listener
from app.notifications.bot_notifier import run_telegram_bot_polling
from app.scheduler.state_machine import initialize_scheduler_engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

async def main():
    logging.info("Starting Telegram-to-Instagram Engine V2...")
    
    # Step 1: Core Storage & Table Verification
    init_db_tables()
    
    # Step 2: Initialize & Launch the APScheduler Background Daemon Loop
    scheduler = initialize_scheduler_engine()
    scheduler.start()
    logging.info("APScheduler engine initialized and running.")
    
    # Step 3: Run Network Asynchronous Listeners Concurrently
    try:
        await asyncio.gather(
            run_telethon_listener(),
            run_telegram_bot_polling(),
            return_exceptions=False
        )
    except Exception as e:
        logging.critical(f"Fatal System Event Loop Failure: {e}")
    finally:
        scheduler.shutdown()
        logging.info("System loop shut down completely.")

if __name__ == "__main__":
    asyncio.run(main())

```

---

## 3. Database Isolation & Transaction Architecture

SQLite lacks a native independent client-server daemon. To safeguard the engine against write collisions (`database is locked`) when the Telethon listener, the Telegram Bot, and the Scheduler attempt simultaneous transactions, the application implements a strict **Short-Lived Context Connection** design pattern operating in **Write-Ahead Logging (WAL)** mode.

### 3.1 Session Engine Optimization Settings

The SQLAlchemy engine instantiation layer inside `app/database/session.py` forces optimization pragmas on every thread connection event:

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.engine import Engine
from sqlalchemy import event
import os

DATABASE_URL = "sqlite:///database/app.db"

engine = create_engine(
    DATABASE_URL,
    connect_args={"timeout": 30.0, "check_same_thread": False}
)

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def init_db_tables():
    os.makedirs("database", exist_ok=True)
    Base.metadata.create_all(bind=engine)

```

### 3.2 Thread-Safe Isolation Scope Pattern

All components must wrap read and write states inside an explicit context-manager block. Long-running outbound HTTP requests (e.g., uploading files to Meta or downloading large video blocks from Telegram) must **never** occur inside an open database transaction scope.

```python
from contextlib import contextmanager
from app.database.session import SessionLocal

@contextmanager
def session_scope():
    """Provide a transactional scope around a series of operations."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

```

---

## 4. Interactive Callback Interface & Deep Linking Schema

The interactive moderation module bridges user decisions from the Telegram UI back to the local database state machine safely using lightweight token strings.

### 4.1 Callback Query Format

The `InlineKeyboardButton` components attached to approval cards emit string tokens parsed exactly via regex definitions matching:

```text
Pattern: ^(approve|decline)_([0-9]+)$

```

* `approve_154`: Transitions Job ID `154` to `APPROVED_QUEUED`.
* `decline_154`: Transitions Job ID `154` to `REJECTED`.

### 4.2 Dynamic UI In-Place Mutation

To ensure a reliable user experience and eliminate duplicate multi-click event anomalies, the callback handler must execute an atomic UI state mutation instantly before database serialization.

```text
[Initial Message State]
┌────────────────────────────────────────────────────────┐
│ Incoming Content Payload Target ID: #154               │
│ [🟢 Approve]                     [🔴 Decline]          │
└────────────────────────────────────────────────────────┘
                          │
                          ▼ (Admin Clicks [🟢 Approve])
[Mutated Message State via editMessageText]
┌────────────────────────────────────────────────────────┐
│ Incoming Content Payload Target ID: #154               │
│ 🟩 JOB APPROVED AND TRACKED IN CORE COOLDOWN QUEUE     │
└────────────────────────────────────────────────────────┘

```

### 4.3 Telegram Over-50MB Deep Link Translation Engine

When local disk evaluations reveal that a media object's file descriptor size reads strictly greater than `49.9 * 1024 * 1024` bytes, the system bypasses direct binary attachment uploading. The system instead computes a direct uniform resource indicator (URI) deep link path targeting the original asset location inside Telegram.

#### Chat ID Translation Formula

Telegram internal identifier payloads for channels and supergroups utilize an explicit private indexing scheme prefixed globally with `-100`. The URL generation algorithm must extract and normalize this layout block:

$$\text{Stripped Chat ID} = |\text{Raw Chat ID}| - 1000000000000$$

Or procedurally via string slicing:

```python
def generate_telegram_deep_link(raw_chat_id: int, message_id: int) -> str:
    chat_str = str(raw_chat_id)
    if chat_str.startswith("-100"):
        stripped_id = chat_str[4:]
    else:
        stripped_id = chat_str.lstrip("-")
    return f"[https://t.me/c/](https://t.me/c/){stripped_id}/{message_id}"

```

---

## 5. Pacing Engine & Cooldown Architecture

The `APPROVED_QUEUED` cron processing pipeline implements absolute validation checking against historically tracked publications to safeguard the primary Instagram publication account profile.

### 5.1 Throttle Query Verification Logic

When an `APScheduler` worker tick triggers, it isolates the queue execution logic from the rest of the application using a deterministic database state lookup:

```sql
-- Step 1: Check for pending approved items
SELECT COUNT(*) FROM jobs WHERE status = 'APPROVED_QUEUED';

-- Step 2: Extract the last published timestamp for a moderated job
SELECT MAX(j.updated_at) 
FROM jobs j
JOIN telegram_messages t ON j.id = t.job_id
WHERE j.status = 'DONE' 
  AND t.source_track_type = 'MODERATED';

```

### 5.2 Algorithmic Verification Routine

```python
from datetime import datetime, timezone
from app.database.models import Job, TelegramMessage

def verify_pacing_gate(session) -> bool:
    # Look up the last completed job from the moderated track
    last_mod_job = (
        session.query(Job)
        .join(TelegramMessage)
        .filter(Job.status == "DONE")
        .filter(TelegramMessage.source_track_type == "MODERATED")
        .order_by(Job.updated_at.desc())
        .first()
    )
    
    if not last_mod_job:
        return True  # No historical moderated posts exist. Safe to publish.
        
    delta = datetime.now(timezone.utc) - last_mod_job.updated_at.replace(tzinfo=timezone.utc)
    if delta.total_seconds() < 3600:
        return False  # Cooldown active. Gate is locked.
        
    return True  # 60 minutes have elapsed. Gate is open.

```