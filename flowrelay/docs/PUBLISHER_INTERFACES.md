# Publisher Interfaces & Analytics Architecture
**Status:** Approved
**Version:** 2.0
**Phase:** Publishing Drivers & Telemetry Loops

## 1. Abstract Base Publisher Interface
To ensure FlowRelay acts as a true Content OS, publishing logic must be entirely decoupled from the core state machine. All platform integrations must reside in the `/publishers` directory and inherit from a strict Abstract Base Class (ABC).

### `BasePublisher` (Python ABC)
Every platform driver (e.g., Instagram, Threads, YouTube Shorts) must implement the following asynchronous interface:
* `validate_payload(post: Post) -> bool`: Pre-flight checks (aspect ratio, file size, token validity).
* `create_container(post: Post) -> str`: Initiates the upload sequence and returns a provider-specific Container ID or Task ID.
* `check_status(container_id: str) -> str`: Polls the provider to verify processing status (e.g., `IN_PROGRESS`, `FINISHED`, `FAILED`).
* `publish(container_id: str) -> str`: Executes the final go-live command and returns the public `external_post_id`.
* `fetch_analytics(external_post_id: str) -> dict`: Queries the provider's insights/analytics endpoints.

---

## 2. Meta Graph API Driver (`publishers/instagram.py`)
This is the primary publishing engine for Version 2.0. It must strictly adhere to Meta's asynchronous container architecture.

### A. The Cloudflare Network Bridge
Meta cannot access local `C:\` or `/downloads` file paths. The Instagram driver relies on the local HTTP threading server running on port `8000`, exposed to the internet via Cloudflare Tunnels (`TUNNEL_URL`).
* **Asset Translation:** `C:/downloads/img1.jpg` -> `{TUNNEL_URL}/downloads/img1.jpg`.

### B. Multi-Format Container Logic
The driver must evaluate the `media_type` from the `posts` table and execute format-specific Meta API calls.

* **1. `SINGLE_IMAGE`:**
  * **Endpoint:** `POST /{ig_user_id}/media`
  * **Payload:** `image_url={public_url}`, `caption={cjp_caption}`

* **2. `REEL`:**
  * **Endpoint:** `POST /{ig_user_id}/media`
  * **Payload:** `media_type=REELS`, `video_url={public_url}`, `caption={cjp_caption}`, `share_to_feed=true`
  * **Requirement:** Must heavily poll `/{container_id}?fields=status_code` until `FINISHED` before attempting to publish, as video processing takes significant time on Meta's end.

* **3. `CAROUSEL` (The Stitching Process):**
  * **Step 1:** Iterate through the `asset_paths` array. Call `POST /{ig_user_id}/media` for *each* item with `is_carousel_item=true`. Collect all returned internal Item IDs.
  * **Step 2:** Call `POST /{ig_user_id}/media` with `media_type=CAROUSEL`, passing the array of Item IDs (`children={item_ids}`) and the `caption`.
  * **Step 3:** Poll the Carousel Container ID until `FINISHED`, then publish.

---

## 3. The Analytics Engine & Feedback Loop
To eventually train the AI scoring models (Future Phase), FlowRelay must collect performance data on the content it publishes.

### The 24-Hour Analytics Scraper
* **Background Task:** A dedicated `APScheduler` loop running once daily at `03:00 AM IST`.
* **Target:** Queries the `posts` table for items where `status == PUBLISHED` and `external_post_id` is populated.
* **Meta Insights Integration:**
  * Iterates through external IDs, calling `GET /{external_post_id}/insights`.
  * Extracts core metrics: `impressions`, `reach`, `likes`, `comments`, `shares`, `saved`, and `video_views` (for Reels).
* **Database Persistence:** Inserts or updates a row in the `analytics` table, mapping the data back to the original `job_id`. This allows the admin to query which Telegram source channels yield the highest organic reach.