# Skill: Meta API & Platform Compliance
**Description**: Critical safety rules to ensure reliable interactions with the Instagram Graph API.

1. **Two-Step Publishing Flow**: You MUST respect Meta's asynchronous container processing. Step 1: POST the media URL to create a container. Step 2: Park the job and poll `/{container_id}?fields=status_code`. Step 3: Only publish when the status is `FINISHED`. Do NOT block the thread waiting for a video to process.
2. **Public URLs Only**: When creating a media container, you must combine the `TUNNEL_URL` from the `.env` file with the local filename. You cannot send local `C:\` paths to Meta.
3. **Media Validation First**: Always validate media before sending it to Meta. Images must be between 1.91:1 and 4:5. Videos must be max 15 minutes. Use `Pillow` and `ffmpeg-python` (ffprobe) to check this before touching the API.
4. **Rate Limits**: Abort any job and mark as `FAILED` if the API returns a rate limit exception (Code 9) or Token Expiration (Code 190).
