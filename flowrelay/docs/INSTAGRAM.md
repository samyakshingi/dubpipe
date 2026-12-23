# Instagram Publisher Module (`INSTAGRAM.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Overview and Responsibilities
The Instagram module bridges the gap between the local processing queue and Meta's infrastructure. By utilizing the official Instagram Graph API, it avoids the fragility of browser UI automation. 

Its primary responsibilities are exposing the local media file to the internet securely, executing the two-step Graph API upload process, handling Meta's asynchronous video processing delays, and returning the permanent Instagram post ID.

## 2. Configuration & Authentication
Publishing via the Graph API requires an Instagram Professional (or Creator) account linked to a Facebook Page.

### 2.1 Environmental Variables
The module relies on the following `.env` configuration keys:
* `IG_USER_ID`: The specific Graph API node ID for your Instagram account.
* `IG_ACCESS_TOKEN`: A Long-Lived User Access Token (valid for 60 days).
* `TUNNEL_URL`: The temporary Cloudflare Quick Tunnel URL (e.g., `https://random-words.trycloudflare.com`) generated upon system boot.

## 3. The Local Media Bridge
Because Meta's API does not accept direct binary file uploads from local hard drives, the media must be fetched by Meta from a public HTTPS URL. 

### 3.1 Background HTTP Server
Before the `APScheduler` loop starts, the system launches a daemon thread running Python's `http.server.ThreadingHTTPServer`.
* **Port:** Binds to `localhost:8000`.
* **Directory:** Strictly serves the `downloads/` directory.

### 3.2 Cloudflare Tunnel Integration
The user runs `cloudflared tunnel --url http://localhost:8000` alongside the application. This pipes external HTTPS requests to the local HTTP server.
When a job enters the `PUBLISHING` state, the script concatenates the tunnel URL with the local filename:
`public_media_url = f"{TUNNEL_URL}/{os.path.basename(media_path)}"`

## 4. The Graph API Upload Pipeline
The module interacts with the `graph.facebook.com/v21.0` endpoint using the `requests` library. The pipeline handles images and videos (Reels) using the same foundational container logic.

### 4.1 Step 1: Container Creation (`PUBLISHING` State)
The system instructs Meta to fetch the media and prepare an upload container.
* **Endpoint:** `POST /{IG_USER_ID}/media`
* **Payload (Image):** `image_url` and `caption`
* **Payload (Video/Reel):** `video_url`, `caption`, and `media_type=REELS`
* **Response:** Returns an integer `ig_container_id`.

```python
def create_media_container(public_url, caption, is_video=False):
    url = f"[https://graph.facebook.com/v21.0/](https://graph.facebook.com/v21.0/){IG_USER_ID}/media"
    payload = {
        "access_token": IG_ACCESS_TOKEN,
        "caption": caption
    }
    if is_video:
        payload["media_type"] = "REELS"
        payload["video_url"] = public_url
    else:
        payload["image_url"] = public_url
        
    response = requests.post(url, data=payload)
    return response.json().get("id") # The Container ID

```

### 4.2 Step 2: Status Polling (`VERIFYING` State)

For videos, Meta's servers take time to fetch the file, transcode it, and run copyright checks. The module exits the execution loop and waits for the next scheduler tick (every 3 minutes) to poll the container's status.

* **Endpoint:** `GET /{ig_container_id}?fields=status_code`
* **Expected States:**
  * `IN_PROGRESS`: Do nothing; check again next tick.
  * `FINISHED`: Proceed to Step 3.
  * `ERROR`: Fails the job and extracts the error message.

### 4.3 Step 3: Container Publishing (Transition to `DONE`)

Once the container is `FINISHED`, the system triggers the final publication.

* **Endpoint:** `POST /{IG_USER_ID}/media_publish`
* **Payload:** `creation_id={ig_container_id}`
* **Response:** Returns the final `ig_media_id`. This ID is logged into the `instagram_posts` database table.

## 5. Rate Limits & Error Handling

The module must intercept and cleanly format Graph API errors to ensure the queue does not enter an infinite retry loop on non-recoverable API rejections.

* **Rate Limits:** As of API v21.0, an account is limited to 25 API-published posts per rolling 24-hour window. If a `code 9` (Rate limit exceeded) is caught, the job is marked `FAILED`.
* **Token Expiration:** If the `IG_ACCESS_TOKEN` throws an OAuthException (code 190), the pipeline halts and sends a critical Telegram DM to the administrator requesting a token refresh in the `.env` file.
* **Media Rejection:** If the container polling returns `ERROR`, Meta typically provides a subcode (e.g., `368` for copyright audio or `1404001` for invalid format). The local file is preserved, the job fails, and the error subcode is injected into the database `fail_reason`.