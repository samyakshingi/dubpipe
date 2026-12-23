# Media Processing & Validation Module (`MEDIA_PROCESSING.md`)
**Project:** Telegram-to-Instagram Content Automation Engine
**Version:** 1.0
**Status:** Approved

## 1. Overview and V1 Scope
The Media Processing module is responsible for analyzing the downloaded Telegram assets before they are dispatched to the Instagram Graph API. 

For Version 1, this module operates strictly as a **Validator**. Instead of actively spending CPU cycles on transcoding, resizing, or padding files, it simply probes the media. If a file falls outside of Meta's strict ingestion parameters, the pipeline immediately flags the job as `FAILED` and preserves the file for manual review. Active transcoding (using FFmpeg/Pillow to manipulate files) is reserved for Version 2.

## 2. Image Validation Specifications
Images are validated using the `Pillow` library to read file headers without necessarily loading the entire bitmap into memory.

### 2.1 Meta Graph API Image Constraints
To pass validation and enter the `READY` state, an image must meet the following criteria:
* **Format:** JPEG or PNG. (Telegram typically serves JPEGs).
* **Maximum File Size:** 8 MB.
* **Aspect Ratio:** Must fall between **1.91:1** (Landscape) and **4:5** (Portrait).
* **Color Space:** sRGB is highly recommended by Meta, though not strictly enforced at the API rejection level.

### 2.2 Pillow Implementation Logic
```python
from PIL import Image
import os

def validate_image(filepath):
    # Check file size
    if os.path.getsize(filepath) > 8 * 1024 * 1024:
        return False, "File exceeds 8MB limit"

    try:
        with Image.open(filepath) as img:
            # Check format
            if img.format not in ['JPEG', 'PNG']:
                return False, f"Unsupported format: {img.format}"
            
            # Check aspect ratio
            width, height = img.size
            aspect_ratio = width / height
            
            # 1.91:1 is ~1.91, 4:5 is 0.8
            if not (0.8 <= aspect_ratio <= 1.91):
                return False, f"Invalid aspect ratio: {aspect_ratio:.2f}"
                
        return True, "Valid"
    except Exception as e:
        return False, f"Image read error: {str(e)}"

```

## 3. Video Validation Specifications

Videos (published as Instagram Reels) are validated using the `ffmpeg-python` library, specifically leveraging the `ffprobe` command to extract codec metadata.

### 3.1 Meta Graph API Reel Constraints

To pass validation, a video file must strictly adhere to Meta's Reel specifications:

* **Container:** MP4 or MOV.
* **Video Codec:** HEVC or H.264.
* **Audio Codec:** AAC (minimum 48khz, 128kbps recommended).
* **Maximum File Size:** 1 GB (Meta max is 1GB for up to 15 mins, but keeping it under 250MB is safer for residential upload speeds).
* **Duration:** Between 3 seconds and 15 minutes.
* **Aspect Ratio:** Meta highly recommends **9:16** for Reels. For V1, the validator will enforce an aspect ratio between 4:5 and 16:9 to avoid API rejections.

### 3.2 FFprobe Implementation Logic

```python
import ffmpeg
import os

def validate_video(filepath):
    # Check file size (e.g., limit to 250MB for reasonable upload times)
    if os.path.getsize(filepath) > 250 * 1024 * 1024:
        return False, "Video exceeds 250MB safe limit"
        
    try:
        probe = ffmpeg.probe(filepath)
        video_stream = next((stream for stream in probe['streams'] if stream['codec_type'] == 'video'), None)
        audio_stream = next((stream for stream in probe['streams'] if stream['codec_type'] == 'audio'), None)

        if not video_stream:
            return False, "No video stream found"

        # Check duration
        duration = float(video_stream.get('duration', 0))
        if not (3.0 <= duration <= 900.0):
            return False, f"Invalid duration: {duration} seconds"

        # Check codec
        codec = video_stream.get('codec_name')
        if codec not in ['h264', 'hevc']:
            return False, f"Unsupported video codec: {codec}"
            
        # Audio check (Meta strictly requires audio for Reels in some API versions)
        if not audio_stream or audio_stream.get('codec_name') != 'aac':
            return False, "Missing or unsupported audio codec (Requires AAC)"

        return True, "Valid"
    except ffmpeg.Error as e:
        return False, f"FFprobe error: {e.stderr.decode('utf8')}"

```

## 4. Pipeline Integration (The `VALIDATING` State)

The Job Processor invokes this module when a job transitions from `DOWNLOADING` to `VALIDATING`.

1. **Type Detection:** The module determines the file type based on the extension saved in `telegram_messages.media_path`.
2. **Execution:** It runs either `validate_image()` or `validate_video()`.
3. **Outcome:**
* If `True`, the processor transitions the job to `READY`.
* If `False`, the processor transitions the job to `FAILED` and writes the returned error string into the `jobs.fail_reason` column.

## 5. Future Hooks (Version 2 Expansion)

While V1 simply rejects invalid files, the architecture is designed so that V2 can intercept the `False` return values and route the file to a mutating function.

* **Image Resizing:** If an image is 16:9, V2 will use Pillow to apply a blurred background pad to bring it into a 1:1 or 4:5 square.
* **Video Transcoding:** If a video is in MKV format or uses a non-AAC audio codec, V2 will trigger a synchronous `ffmpeg.input().output().run()` command to generate a Meta-compliant `.mp4` file, updating the `media_path` before shifting the state to `READY`.