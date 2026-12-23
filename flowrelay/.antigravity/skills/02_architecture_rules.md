# Skill: V1 Local-Only Architecture Constraints
**Description**: Strict technical boundaries to keep infrastructure costs at $0.00 and ensure the app runs reliably on a local Windows host.

1. **No Heavy Infrastructure**: You are strictly forbidden from implementing Docker, Celery, Redis, PostgreSQL, or AWS/S3. 
2. **Database (SQLite)**: Use `sqlite3` via `SQLAlchemy`. You MUST configure the connection with `PRAGMA journal_mode=WAL;` to allow concurrent reads and writes.
3. **State & Queuing**: Use `APScheduler` (`BlockingScheduler`) running in the main process to handle the state machine. No external message brokers.
4. **Media Handling**: All media must be downloaded to the local `./downloads/` folder. Do not use temporary memory buffers for media.
5. **Network Bridge**: Expose the `./downloads/` folder using Python's built-in `http.server.ThreadingHTTPServer` running as a background daemon thread. This allows the external Cloudflare tunnel to route Meta API requests to the local files.
6. **No UI Scraping**: Never use Playwright or Selenium. Use the official Instagram Graph API via the `requests` library.
