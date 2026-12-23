# AGENTS.md — DubPipe As-Built Engineering Rules & Integration Protocol (v3.0)

## 1. Mission & Non-Negotiable Constraints
DubPipe is a **modular, provider-agnostic, local-audio Python video dubbing pipeline** for single-narrator faceless reels, evolving to serve as the headless dubbing engine behind **FlowRelay** (`flowrelay/`).

- **As-Built Architecture (PRD-00 through PRD-07 Completed):**
  - Core `.venv` (Python 3.11) MUST stay **strictly PyTorch-free** (`python -c "import torch"` must fail).
  - Heavy local ML stages run inside isolated `uv` subprocess workers (`.venvs/sep`, `.venvs/asr_nllb`, `.venvs/parler`) so the OS reclaims 100% of VRAM and RAM between stages on a 4 GB VRAM / 16 GB RAM Windows 11 laptop.
  - **FlowRelay Isolation Rule:** FlowRelay runs in its own isolated virtual environment (`flowrelay/venv` or `.venvs/flowrelay`) and MUST invoke DubPipe strictly via subprocess CLI (`.venv\Scripts\dubpipe.exe ...`) under Windows' default `ProactorEventLoop` (never `WindowsSelectorEventLoopPolicy`). Never merge FlowRelay dependencies (`SQLAlchemy`, `Telethon`, `python-telegram-bot`, `APScheduler`) into DubPipe's core `.venv`.
- **Video Fidelity Rule:** Never decode or re-encode the video stream. Always use FFmpeg `-c:v copy` + AAC 192k 48 kHz + `+faststart`. Never rely on blind `-shortest`; enforce explicit `abs(audio_ms - video_ms) <= 20 ms` pre-mux validation.
- **Secret Hygiene:** All API keys (`GEMINI_API_KEY`, `GEMINI_API_KEY_1`, `GEMINI_API_KEY_2`, `SPEECHIFY_API_KEY`, Telegram/Meta tokens) live ONLY in the root `.env` / environment variables. NEVER store raw keys in `state/api_key_rotator.db`, `manifest.json`, `social_caption.json`, `quality_report.json`, `worker_io/*.json`, logs, or `.env.example`.
- **Consent Gate:** Voice-related Stage 6 synthesis requires `manifest.consent_confirmed == True` (`--confirm-consent`).

## 2. As-Built Shipped Technology Stack (Source of Truth)
| Subsystem | Shipped Implementation | Exact Files / Notes |
| :--- | :--- | :--- |
| **Stage 1–2 (Ingest & Separation)** | FFmpeg 48 kHz WAV demux + `audio-separator` (`BS-RoFormer` / `htdemucs` fallback) | `.venvs/sep`, `s1_ingest.py`, `s2_separate.py` |
| **Stage 3–4 (ASR & Ref Clip)** | `faster-whisper` (`large-v3-turbo` INT8) + complete-sentence reference selector | `.venvs/asr_nllb`, `s3_transcribe.py`, `s4_ref_clip.py` |
| **Stage 5 (Dubbing & Casting)** | Multimodal audio-aware Gemini (`16 kHz mono 32 kbps MP3` vocal track) + `hinglish_genres.yaml` + `.agents/skills/dubpipe-hinglish-script/SKILL.md` + auto voice casting (`voice_catalog.yaml`) + adaptive pacing (`5.9` vs `7.2 ak/s`) + 2-round sync tightening | `gemini_api.py` (best-first pool `gemini-3.8-flash` -> `3.5-flash` -> `2.5-flash`); offline fallback: `nllb_local` (`nllb-200-distilled-600M`, CC BY-NC 4.0) |
| **Stage 6 (TTS Synthesis)** | **Local default (`default.yaml`):** `indic_parler_local` (`ai4bharat/indic-parler-tts`, `bfloat16`, NO VC, `allow_external_tts: false`). **Opt-in expressive cloud (`expressive_gemini.yaml` / `compare_speechify.yaml`):** `gemini_tts_api` (`gemini-3.8-flash-tts` -> `3.1-flash-tts-preview` -> `3.8-flash-lite-tts` -> `2.5-flash-preview-tts`, `paragraph_mode`, bare-script prompt on `3.*-tts`) and `speechify_api` (`simba-3.5`, `<prosody>`/`<break>` SSML) | **Rejected / Do NOT re-introduce:** `IndicF5`, `ChatterboxVC`, `ChatterboxMultilingualTTS`. Approved voices live strictly in `configs/style_guides/voice_catalog.yaml` (`alec` is excluded). |
| **API Key Rotator** | SQLite WAL (`BEGIN IMMEDIATE`), SHA-256 fingerprints, per-`(key, model)` 404 6h TTL, 3-fail transient circuit breaker, empty-candidate/`SAFETY` 503 retry, `paused_no_keys` + `PauseState` | `src/dubpipe/api_key_rotator/`, `state/api_key_rotator.db`, `dubpipe keys status|reset` |
| **Stage 7–8 (Align, Mix, QC)** | HiGHS LP (`u_i=4.0, v_i=1.5`, `math.ceil`), `rubberband` CLI with `ffmpeg_librubberband` fallback, 2-pass 95 Hz HPF + 12 kHz LPF + 11-band LTAS EQ + `±3.0 dB` RMS clamp, conditional `-24 dB` SFX-bed bleed gate (`bgm_rms_dbfs < -45.0`), 12-check QC (`tts_internal_silence_ratio <= 0.42`) | `timeline_solver.py`, `utils/rubberband.py`, `s7_align_match.py`, `s8_mix_remux.py`, `quality/evaluator.py` |

## 3. Strict Anti-Hallucination Rules for Coding Agents
1. **Inspect Before Editing:** Before modifying any file in `src/dubpipe/`, inspect its current signatures, Pydantic fields, and tests first. Never rely on older archived PRDs (`PRD-00`–`PRD-07`) over actual disk code.
2. **Zero Regressions:** All existing `pytest` tests (`108+`) and `ruff check src tests` MUST pass after every PRD.
3. **No Live Paid/Quota Calls in `pytest`:** Every unit test in `tests/` MUST run 100% offline using injected mock transports / fixtures.
4. **Reuse the Rotator — Never Duplicate Gemini Clients:** Any new Gemini-powered feature (`dubpipe caption`, `dubpipe apply-feedback`) MUST route through `src/dubpipe/api_key_rotator/` and reuse existing HTTP/JSON helpers so quota accounting stays unified across all jobs.
5. **Machine-Readable CLI Contract for FlowRelay:**
   - Exit code `0` = success
   - Exit code `75` = clean checkpointed `paused_no_keys` (retriable; FlowRelay reads `pause_state.next_retry_at` from `manifest.json` or `inspect --json`)
   - Exit code `2` = usage / validation error
   - Exit code `1` = hard runtime error
6. **One PRD Per Session:** Implement ONLY the files and scope in the active PRD, run every Verification Gate command, update `SYSTEM_STATE.md`, and stop.