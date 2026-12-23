# AI Extension & Future Features (`AI_EXTENSION.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 2.0 (Draft)
**Status:** Deferred (For Future Implementation)

## 1. Overview and Philosophy
The core philosophy of Version 1 is "boring, simple, and reliable." It moves files from Point A (Telegram) to Point B (Instagram) without altering them. 

Version 2 introduces the **Content Automation Engine's AI Layer**. Because the V1 architecture isolates the ingestion, queuing, and publishing systems, AI capabilities can be injected directly into the middle of the pipeline without rewriting the endpoints.

## 2. Architectural Updates for V2

To accommodate AI, the Job Lifecycle state machine will be expanded to include a `PROCESSING` state immediately following `VALIDATING`.

```text
[ VALIDATING ] ──> (If passed, or if recoverable) ──> [ PROCESSING ] ──> [ READY ]

```

During the `PROCESSING` state, the queue engine will pass the job payload to an orchestrator that decides which AI or media manipulation modules to run based on the configuration.

## 3. Proposed AI Modules

### 3.1 Text & Context Generation (LLM Integration)

Using lightweight API calls to models like OpenAI (GPT-4o-mini) or Anthropic (Claude 3 Haiku), the system will dynamically rewrite the original Telegram text.

* **Caption Rewriting:** Strip out Telegram-specific formatting (e.g., "Join our channel! t.me/link"), correct grammar, and apply an engaging, brand-consistent tone.
* **Contextual Hashtags:** Analyze the image (via Vision API) or the rewritten caption to generate 5-10 highly relevant hashtags, avoiding shadowban-heavy generic tags.
* **Translation:** Automatically detect the source language of the Telegram post and translate the caption to a target language (e.g., English) before publishing.

### 3.2 Image Enhancement & Manipulation

Instead of blindly rejecting images that fail Meta's aspect ratio requirements (as V1 does), V2 will proactively fix them.

* **AI Outpainting / Padding:** If an image is 16:9 (widescreen), use Pillow to apply a blurred, color-matched background pad to convert it to a 4:5 vertical format, preventing API rejection.
* **OCR (Optical Character Recognition):** Scan incoming images for text. If an image contains heavy promotional text or watermarks from competitor channels, the job can be automatically flagged and dropped.
* **Auto-Watermarking:** Programmatically overlay your own brand's transparent PNG logo onto the bottom corner of every processed image before shifting it to `READY`.

### 3.3 Dynamic Video & Reel Creation

This is the most computationally expensive extension and requires careful management of the host machine's resources.

* **Format Transcoding (FFmpeg):** Automatically convert MKV files to H.264 MP4s and strip/transcode unsupported audio streams to AAC.
* **Image-to-Reel Generation:** If a Telegram post contains a group of 3-5 images (an album), use a library like `MoviePy` to stitch them together into a 1080x1920 video. Apply Ken Burns (pan/zoom) effects, fade transitions, and overlay a royalty-free audio track to generate an automated Reel.
* **AI Cover Frames:** Extract the most visually engaging frame from a video using a localized AI heuristic, saving it as the designated cover image for the Instagram post.

### 3.4 Advanced Deduplication (Embeddings)

V1 uses strict SHA-256 binary hashing. If a user changes a single pixel in an image, the hash changes, and the duplicate passes through.

* **Vector Deduplication:** V2 will pass incoming images through a lightweight visual embedding model (e.g., CLIP) and store the vector in a local vector store (like FAISS or a SQLite vector extension). The system will check for *visual similarity* rather than binary exactness, catching cropped or slightly compressed duplicates.

## 4. Implementation Constraints & Guidelines

When the time comes to build these features, the Antigravity agent must adhere to the following constraints to preserve system stability:

1. **API Cost Management:** AI text and vision generation must use low-cost models. Avoid using flagship reasoning models for simple caption rewriting.
2. **Synchronous Blocking:** Heavy video processing (`MoviePy` / `FFmpeg`) must be offloaded to a background thread (`asyncio.to_thread` or a distinct worker pool) so it does not block the main `APScheduler` queue from polling Meta for other jobs.
3. **Graceful Degradation:** If an LLM API request times out or throws a 500 error, the system should catch the exception, fall back to the original Telegram caption, and push the job to `READY`. An AI failure should not cause a publishing failure.