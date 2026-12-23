# System Architecture Document (`ARCHITECTURE.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Executive Summary
The Content Automation Engine is a single-node, event-driven, and polled hybrid application designed to run persistently on a local Windows host. It bridges the closed ecosystem of Telegram group media notifications with the public-facing automated ingestion of the Instagram Graph API. By shifting away from brittle browser-automation frameworks (e.g., Playwright) and heavy database infrastructure (e.g., PostgreSQL), this architecture leverages low-overhead, official API channels, a single-writer SQLite transaction engine, and a secure Cloudflare network tunnel.

---

## 2. High-Level Component Topology

The system comprises five core internal subsystems running inside a single Python process, communicating across a local SQLite database storage engine, paired with one external binary dependency (`cloudflared`).

```text
+------------------------------------------------------------------------------------------------+
|                                  WINDOWS LAPTOP (ALWAYS ON)                                    |
|                                                                                                |
|  +--------------------+      +--------------------+      +----------------------------------+  |
|  | Telethon Listener  |      | APScheduler Engine |      | Local Media Server               |  |
|  |                    |      |                    |      | (ThreadingHTTPServer)            |  |
|  | - Monitors Telegram|      | - Ticks every 3m   |      |                                  |  |
|  | - Downloads files  |      | - Evaluates state  |      | - Exposes ./downloads/           |  |
|  | - Hashes & Inserts |      | - Drives machine   |      | - Binds to localhost:8000        |  |
|  +---------+----------+      +---------+----------+      +----------------+-----------------+  |
|            |                           |                                  ^                    |
|            | Writes                    | Reads/Writes                     | Reads              |
|            v                           v                                  |                    |
|  +-------------------------------------+----------+                       |                    |
|  |              SQLite Storage Engine             |                       |                    |
|  |         (jobs, messages, posts, events)        |                       |                    |
|  +------------------------------------------------+                       |                    |
|                                                                           |                    |
+---------------------------------------------------------------------------|--------------------+
                                                                            |
                                                                            | Inbound
                                                                            | HTTP GET
                                                                            | Requests
                                                                            |
+-----------------------+              +---------------------+              |
|  Cloudflare Edge      |              |  cloudflared        |              |
|  (trycloudflare.com)  | <=========>  |  Daemon Process     | <------------+
|                       |  Secure Out- |                     |
+-----------^-----------+  bound Tunnel+---------------------+
            |
            | Fetches Media via Public HTTPS URL
            |
+-----------+-----------+
|  Meta Ingestion       |
|  Servers (Graph API)  |
+-----------------------+

```

---

## 3. Subsystem Specifications

### 3.1 Data Ingestion: Telethon Listener

* **Runtime Context:** Runs on an asynchronous event loop (`asyncio`) isolated from the synchronous scheduling mechanics.
* **Responsibilities:**
  * Establishes a persistent MTProto connection to Telegram using a pre-authenticated session block file (`sessions/client.session`).
  * Listens for `events.NewMessage` occurrences across explicitly whitelisted `chat_id` keys.
  * Downloads downstream video (`.mp4`) and photo (`.jpg`) payloads to the `downloads/` local directory.
  * Computes an atomic SHA-256 fingerprint of the disk file immediately upon stream resolution to perform an upstream deduplication block against the transaction ledger.


### 3.2 State Synchronization: SQLite Engine

* **Runtime Context:** Thread-safe execution using SQLAlchemy 2.0 scoped sessions wrapped in explicit transaction locks.
* **Responsibilities:**
  * Acts as the monolithic system state book.
  * Restricts external data access paradigms via tight foreign-key constraints linking tracking events directly to explicit lifecycle integers.
  * Utilizes Write-Ahead Logging (`PRAGMA journal_mode=WAL;`) to maintain consistent, concurrent read operations for the HTTP daemon during operational writes from the scheduler loop.

### 3.3 Orchestration Engine: APScheduler

* **Runtime Context:** Synchronous execution run via a `BlockingScheduler` spinning up on the master program thread.
* **Responsibilities:**
  * Emits system execution ticks at hardcoded intervals (default: 180 seconds).
  * Scans the `jobs` collection for records failing to match terminal conditions (`DONE` or `FAILED`).
  * Instantiates the transactional state machine, sequentially transitioning active rows through validation and remote publication routines.


### 3.4 Ingress Proxying: Network Bridge Stack

* **Runtime Context:** Composite stack consisting of a Python `ThreadingHTTPServer` thread and an external native Windows process (`cloudflared.exe`).
* **Responsibilities:**
  * **Internal Server:** Binds to `127.0.0.1:8000` and maps standard `GET` requests strictly to paths resolved inside `./downloads/`. Prevents general directory traversal attacks via explicit path canonicalization checks.
  * **External Daemon:** Establishes an outbound persistent TCP tunnel connection to Cloudflare’s nearest edge proxy node. It captures traffic from a dynamically assigned sub-domain name under `trycloudflare.com` and pipes it over the local socket boundary directly into the internal web server.

### 3.5 Upstream Integration: Meta Publisher

* **Runtime Context:** Consumes standard synchronous HTTP post hooks using the Python `requests` engine.
* **Responsibilities:**
  * Negotiates structural commands with the Meta Graph API gateway (`graph.facebook.com`).
  * Instructs Meta to execute asynchronous file pulls using the external Cloudflare proxy path pointing to the active host file.
  * Implements polling loops that periodically query Meta container validation keys before confirming final database row mutations.


---

## 4. Concurrency & Threading Model

To preserve low resource footprints on standard consumer laptops, the application enforces rigid thread isolation patterns. No multi-processing layer is used; instead, tasks are split between the main application engine and managed worker threads.

```text
[Main Thread] ──> Initializes SQLite Engine 
       │
       ├──> Spawns [Thread 1: Telethon asyncio Loop] ──> Listens to Telegram Stream
       │
       ├──> Spawns [Thread 2: ThreadingHTTPServer] ──> Exposes ./downloads/ via Port 8000
       │
       └──> Retains Main Context ──> Initiates [BlockingScheduler] (Process Queue Ticks)

```

### 4.1 Memory & Handle Constraints

1. **Thread-Safe DB Access:** Every invocation of a database update inside a thread block initiates its own short-lived context manager instance, closing file handles cleanly to avoid locking the single-writer engine.
2. **File Mutation Lockout:** The system enforces an architectural pattern where the Telethon listener cannot drop file write descriptors while a job entry reflects an active `VALIDATING` state profile.

---

## 5. Security & Network Isolation Profile

Given that the target machine sits within a residential network topology, the following explicit boundaries are enforced:

* **Zero Inbound Port Maps:** Router UPnP and manual NAT mapping configurations are entirely bypassed. `cloudflared` initiates outbound connections only via ports `443` and `7844`.
* **Static Asset Scrubbing:** Upon terminal status resolution (`DONE` or `FAILED` without system-fault designation), all local downloaded objects inside `./downloads/` are destroyed via `os.remove()` to restrict lingering surface exposures.
* **Directory Sandboxing:** The local HTTP router explicitly forces custom path checks, throwing `403 Forbidden` errors if incoming requests query items outside the absolute scope of the `./downloads/` base directory.