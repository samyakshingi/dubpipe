# Job Lifecycle & State Machine Specification (`PIPELINE.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. State Machine Topology
The system enforces a linear processing sequence with conditional terminal branching. Every item ingested exists in exactly one state inside the SQLite transaction ledger. State mutations are driven entirely by the `APScheduler` tick loop, except for the initial database insert executed by the Telethon listener thread.

```text
       [ Telegram Channel ]
                │
                ▼ (Telethon Event)
             +-----+
             | NEW |
             +--+--+
                │
                ▼ (Download Completed)
       +-----------------+
       |   DOWNLOADING   |
       +--------+--------+
                │
                ▼ (Hash Check / Format Match)
       +-----------------+
       |   VALIDATING    |
       +--------+--------+
                │
                ▼ (Checks Passed)
             +-----+
             |READY|
             +--+--+
                │
                ▼ (Public Container Created)
       +-----------------+
       |   PUBLISHING    |
       +--------+--------+
                │
                ▼ (Polling Meta Server)
       +-----------------+          (Meta Ready)          +------+
       |   VERIFYING     | ─────────────────────────────> | DONE |
       +--------+--------+                                +------+
                │
                │ (Validation Failure / API Exception)
                ▼
       +-----------------+
       |     FAILED      |
       +-----------------+

```

---

## 2. Structural State Definitions

### 2.1 `NEW`

* **Context:** Triggered exclusively by the Telethon listener.
* **Database Action:** Adds a row to `jobs` and `telegram_messages`.
* **Execution Logic:** The payload is verified to have an unspent `media_hash`. If it passes deduplication, the row is committed.

### 2.2 `DOWNLOADING`

* **Context:** Handled immediately following successful raw message tracking.
* **Execution Logic:** The script streams the binary attachment from Telegram's data centers directly into the local `./downloads/` file block.
* **Success Criteria:** File handle closures clear without OS error exceptions, and the total disk payload size strictly exceeds 0 bytes.
* **Error Trigger:** Timeout on the Telegram peer link or out-of-disk-space error events on the host drive. Transitions immediately to `FAILED`.

### 2.3 `VALIDATING`

* **Context:** Initiated on the subsequent scheduler engine tick.
* **Execution Logic:** Executes internal file attribute scraping via Pillow (for images) or FFmpeg stream probes (for videos).
* **Success Criteria:**
  * **Images:** File matches JPEG/PNG encoding standards, aspect ratio falls strictly within the 1.91:1 to 4:5 bounding coordinates.
  * **Videos:** Codec resolves to H.264/HEVC profiles, duration reads between 3 seconds and 15 minutes (Meta Reels ceiling).
* **Error Trigger:** Aspect mismatch, corrupt headers, or invalid container configurations. Transitions immediately to `FAILED`.

### 2.4 `READY`

* **Context:** Transitory structural placeholder state.
* **Execution Logic:** Identifies that a local file asset is completely staging-ready and available for ingestion inside the public web-server path.
* **Success Criteria:** Automatically picked up by the publisher block on the same scheduler execution tick.

### 2.5 `PUBLISHING`

* **Context:** Outbound network transmission stage.
* **Execution Logic:** Reads the session `TUNNEL_URL`, builds the external secure string, and performs an authorized HTTP POST to Meta's container-creation endpoint (`/v21.0/{ig-user-id}/media`).
* **Success Criteria:** Meta API drops an HTTP 200 OK JSON response containing an explicit `id` key (the container reference).
* **Error Trigger:** OAuth credential expiration, Cloudflare connection dropouts, or immediate synchronous API rejections. Transitions to `FAILED`.

### 2.6 `VERIFYING`

* **Context:** The asynchronous synchronization wait state.
* **Execution Logic:** Meta processes the exposed Cloudflare file on their background infrastructure. Every scheduler loop iteration polls Meta's container URI (`/v21.0/{container-id}?fields=status_code`).
* **Success Criteria:** The payload returns a status mapping exactly to `"FINISHED"`. The scheduler then runs the final single-step collection publication payload, yielding a permanent Instagram post ID.
* **Error Trigger:** Returns `"ERROR"` from Meta or polling duration surpasses an absolute timeout threshold of 15 minutes. Transitions to `FAILED`.

### 2.7 `DONE`

* **Terminal Operations:** Writes confirmation references to `instagram_posts`. Fires a victory signal to the Telegram Bot notification module. Deletes the underlying disk payload via `os.remove()`.

### 2.8 `FAILED`

* **Terminal Operations:** Appends raw system track errors into the `fail_reason` database column. Compiles a direct diagnostic report string and broadcasts it to your admin Telegram DM window.

---

## 3. Transaction Isolation & System Safety

To protect the single-threaded SQLite architecture against write collisions or inconsistent read operations, all changes follow a strict database-first workflow pattern.

```text
Step 1: Fetch Pending Row IDs using Read Isolation
Step 2: Atomically Transition the Targets to an Active Processing State (e.g., 'READY' -> 'PUBLISHING')
Step 3: Release the Database Transaction Lock
Step 4: Execute Long-Running Network HTTP Operations (Meta/Cloudflare Interaction)
Step 5: Re-open Database Context to Record the Final Success or Failure State

```

By ensuring that long-running network operations (Step 4) occur entirely outside open database transactions, the system eliminates write timeouts (`database is locked`) and ensures that the local HTTP thread can read state data without delay.

---

## 4. Crash Recovery Profile

Because the application runs on a standard household Windows laptop, it must handle abrupt power cuts, OS updates, or manual process terminations safely.

* **Boot Evaluation Sequence:** Upon system launch inside `main.py`, the engine executes an introductory sweeping lookup prior to initiating the `APScheduler` loops.
* **Interrupted Jobs Resumption:** Any data rows hanging in transient states (`DOWNLOADING`, `VALIDATING`, `PUBLISHING`) are reset to their previous step. For example, a job found in a `PUBLISHING` state during boot is reverted to `READY`, allowing the system to regenerate a clean Cloudflare link and safely retry the operation.
* **Idempotent Ingestion Check:** If a crash happens during the `VERIFYING` phase, the engine reads the container ID from the `events` table and picks up polling where it left off, avoiding double-posts.