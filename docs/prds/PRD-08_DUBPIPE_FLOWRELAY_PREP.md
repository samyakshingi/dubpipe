# PRD-08: DubPipe-Side Prep for FlowRelay Integration (Captioning, Feedback Edits, Seam Guard & CLI Contract)

## 1. Objective
Harden **DubPipe** (`src/dubpipe/`) so **FlowRelay** (`PRD-09`–`PRD-11`) can drive the entire dubbing, captioning, and Telegram edit-review loop cleanly via subprocess CLI—with **zero duplicated Gemini clients**, **zero Python import coupling**, and **zero regressions** on the existing `108/108` test suite:

1. **Social Caption Generator (`dubpipe caption --job-id <id>`):**
   - Generates Hinglish/target-language Instagram Reels captions, hooks, and hashtags from the **actual dubbed transcript (`manifest.segments[*].target_text`) and genre/voice context**—routed through DubPipe's existing `api_key_rotator` (`state/api_key_rotator.db`) so FlowRelay and DubPipe never fight over Free-Tier RPM/RPD limits.
   - Atomically saves `workspaces/{job_id}/social_caption.json` and supports `--json` stdout output for FlowRelay.
2. **Hybrid Edit Interpreter (`dubpipe apply-feedback --job-id <id> --note "<reply>"`):**
   - Supports **both** zero-cost deterministic edits AND natural-language Telegram edit suggestions:
     - **Direct syntax (0 LLM calls):** `<seg_id>: <new text>` (supports multiple lines) and `voice: <voice_name>` (strictly validated against `configs/style_guides/voice_catalog.yaml`, blocking excluded voices like `alec`).
     - **Natural-language feedback (1 structured JSON call via `api_key_rotator`):** Interprets replies like *"line 3 sounds too formal, make it darker and shorter"* or *"switch to a deeper voice and shorten the intro"*, validates the returned patch against `manifest.segments` and `voice_catalog.py`, applies surgical edits via `mark_segment_edited()` (invalidating ONLY touched segments!), and emits a concise human-readable `change_summary` for Telegram confirmation.
3. **Voice Pinning & Publish-Grade Uniform-Model Seam Guard:**
   - Add `--voice <name>` override on `dubpipe run` and `dubpipe resume` (pinned in `manifest.voice_casting`, validated against `voice_catalog.py`) so series reels or user voice edits stay locked.
   - Add `tts.require_uniform_model: bool` (default `false` in `default.yaml`, `true` in `expressive_gemini.yaml`) and `tts.uniform_model_policy: Literal["rerender_on_stepdown", "pause_on_stepdown"]` (default `"pause_on_stepdown"` for publish runs, configurable via `--uniform-model`): eliminates the mid-reel voice timbre seam when `gemini-3.8-flash-tts` steps down to `3.1-flash-tts-preview` partway through a reel.
4. **Stable Machine-Readable CLI Contract for FlowRelay:**
   - Add `dubpipe inspect <job_id> --json` outputting a stable Pydantic JSON summary (stage status, output MP4 path, QC pass/warnings, voice used, models used, `pause_state`, and segment list) so FlowRelay never scrapes Rich tables.
   - Standardize CLI exit code **`75`** (`EXIT_PAUSED_NO_KEYS`) whenever `run`, `resume`, `caption`, or `apply-feedback` hits `paused_no_keys` (so FlowRelay distinguishes quota pause from hard failure cleanly).
5. **Config Resilience & Docs Sync:**
   - Give `configs/default.yaml` Stage 5 model-pool resilience (`gemini-3.8-flash` -> `3.5-flash` -> `2.5-flash`) so `AQ.*` keys that `404` on `gemini-2.5-flash` don't fail under the default config, while keeping `tts.provider: indic_parler_local` and `allow_external_tts: false` completely unchanged.
   - Confirm `AGENTS.md` is updated to v3.0.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** touch any files inside `flowrelay/`. All FlowRelay cleanup, `.env` unification, Meta Graph API v26/v27 upgrades, and Telegram wiring belong strictly to `PRD-09` through `PRD-11`.
- **DO NOT** install PyTorch or any FlowRelay dependencies (`sqlalchemy`, `telethon`, `python-telegram-bot`, `apscheduler`) into DubPipe's core `.venv`.
- **DO NOT** create a second Gemini HTTP client or bypass `src/dubpipe/api_key_rotator/`. Inspect `src/dubpipe/providers/translators/gemini_api.py` and `src/dubpipe/api_key_rotator/` first and reuse the exact existing rotator/transport layer.
- **DO NOT** re-introduce rejected TTS engines (`IndicF5`, `ChatterboxVC`, `ChatterboxMultilingualTTS`) or allow excluded voice `alec`.
- **DO NOT** make live Gemini API calls inside `pytest` unit tests. All new tests in `tests/` MUST run 100% offline with mocked HTTP transports / fake rotator responses.
- **DO NOT** break any existing CLI flags, `configs/*.yaml` profiles, or any of the existing `108` unit tests.

---

## 3. Inspection-First Step (Mandatory Before Writing Code)
Before creating or modifying any file, inspect and confirm exact current symbols in:
1. `src/dubpipe/cli.py` (existing exit handling, `run`, `resume`, `inspect`, `edit-segment`, `keys`)
2. `src/dubpipe/models/manifest.py` (exact `JobManifest`, `PauseState`, `voice_casting`, `StageStatus`, `mark_segment_edited`)
3. `src/dubpipe/config.py` and `configs/default.yaml`, `configs/expressive_gemini.yaml`
4. `src/dubpipe/providers/translators/gemini_api.py` and `src/dubpipe/api_key_rotator/` (how Gemini Stage 5 calls the rotator, handles `paused_no_keys`, and parses structured JSON)
5. `src/dubpipe/providers/tts/voice_catalog.py` and `configs/style_guides/voice_catalog.yaml`
6. `src/dubpipe/pipeline/s6_synthesize.py` (how `models_used` and step-downs are currently tracked per chunk/segment)

---

## 4. Files to Create / Modify (Exact Manifest)

### Create
```text
src/dubpipe/models/social.py                     # Pydantic schemas: SocialCaption, FeedbackPatch, InspectSummary
src/dubpipe/pipeline/captioner.py                # Hinglish/target-lang IG caption generator via api_key_rotator
src/dubpipe/pipeline/feedback_applier.py         # Deterministic parser + Gemini natural-language FeedbackPatch applier
tests/test_captioner.py                          # Offline tests: prompt context, schema validation, paused_no_keys exit 75
tests/test_feedback_applier.py                   # Offline tests: direct syntax, voice validation, NL patch, stale isolation
tests/test_uniform_model_and_cli_contract.py     # Offline tests: seam guard, --voice override, inspect --json, exit 75

```

### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/config.py`: Add backward-compatible defaults on `TTSConfig`:
* `require_uniform_model: bool = False`
* `uniform_model_policy: Literal["pause_on_stepdown", "rerender_on_stepdown"] = "pause_on_stepdown"`


* `configs/default.yaml`: Add Stage 5 fallback model pool (`gemini-3.8-flash`, `gemini-3.5-flash`, `gemini-2.5-flash`) matching `expressive_gemini.yaml` while keeping `allow_external_tts: false` and `tts.provider: indic_parler_local` intact.
* `configs/expressive_gemini.yaml`: Set `tts.require_uniform_model: true` and `tts.uniform_model_policy: pause_on_stepdown` (overrideable on CLI).
* `src/dubpipe/models/manifest.py`: Add helper `set_voice_override(manifest, voice_name, provider_name)` that locks voice in `manifest.voice_casting`, records `manual_voice_override=True` (backward-compatible default `False`), and marks `synthesize`, `align`, `mix_remux` stale cleanly without invalidating Stage 5 translations.
* `src/dubpipe/pipeline/s6_synthesize.py`: Enforce `require_uniform_model` seam guard and honor pinned `manifest.voice_casting` override (preventing Stage 5/auto-casting from overwriting a user-pinned voice on resume).
* `src/dubpipe/cli.py`:
* Define `EXIT_PAUSED_NO_KEYS = 75` and exit with `75` whenever a run/resume/caption/apply-feedback hits `paused_no_keys` (printing structured JSON when `--json` is passed).
* Add `--voice <name>` and `--uniform-model / --allow-mixed-models` to `dubpipe run` and `dubpipe resume`.
* Add `--json` flag to `dubpipe inspect <job_id>`.
* Add `dubpipe caption <job_id> [--brand-tone "..."] [--max-hashtags 10] [--config ...] [--json]`.
* Add `dubpipe apply-feedback <job_id> --note "<text>" [--config ...] [--json]`.



---

## 5. Detailed Module & Contract Specifications

### 5.1 `src/dubpipe/models/social.py`

Strict Pydantic v2 schemas (all JSON-serializable for FlowRelay subprocess parsing):

* `SocialCaption`:
* `job_id: str`
* `target_lang: str`
* `headline: str` (punchy 4–10 word reel title/hook)
* `caption: str` (scroll-stopping Hinglish/target-language Instagram caption, 2–4 short lines + natural CTA matching the reel's ending, zero clickbait clichés)
* `hashtags: list[str]` (normalized with leading `#`, deduplicated, max `max_hashtags`)
* `full_caption_text: str` (ready-to-post `caption + "\n\n" + " ".join(hashtags)`)
* `virality_score: float` (`0.0` to `10.0`)
* `confidence_score: float` (`0.0` to `1.0`)
* `model_used: str`
* `generated_at_utc: str`


* `SegmentEditOp`:
* `segment_id: int`
* `new_target_text: str | None = None`
* `new_emotion: str | None = None`
* `new_tts_direction: str | None = None`
* `new_speaking_pace: Literal["slow", "normal", "fast"] | None = None`


* `FeedbackPatch`:
* `mode: Literal["direct", "llm"]`
* `voice_override: str | None = None`
* `segment_edits: list[SegmentEditOp] = []`
* `change_summary: str`
* `stages_invalidated: list[str]`
* `model_used: str | None = None`


* `InspectSummary`:
* `job_id: str`
* `schema_version: str`
* `target_lang: str`
* `input_video: str`
* `output_video: str`
* `output_exists: bool`
* `stage_status: dict[str, str]`
* `is_paused_no_keys: bool`
* `pause_state: dict[str, Any] | None`
* `voice_used: str | None`
* `genre_archetype: str | None`
* `models_used: dict[str, str]`
* `qc_passed: bool | None`
* `qc_warning_count: int`
* `qc_warnings: list[str]`
* `social_caption_path: str | None`
* `segment_count: int`
* `segments: list[dict[str, Any]]` (`id`, `start_ms`, `end_ms`, `source_text`, `target_text`, `emotion`, `tts_status`, `manual_override`)



### 5.2 `src/dubpipe/pipeline/captioner.py` (`dubpipe caption`)

Signature: `generate_social_caption(manifest: JobManifest, job_dir: Path, config: AppConfig, brand_tone: str | None = None, max_hashtags: int = 10) -> SocialCaption`

1. Validate `manifest.segments` has non-empty `target_text` (Stage 5 must be completed).
2. Check `config.execution.allow_external_translation` (raises `ExternalAPIBlockedError` if `--offline` / disabled).
3. Assemble rich narrative context from `manifest`:
* Full dubbed script (`[f"{s.id}. {s.target_text}" for s in manifest.segments]`)
* Detected genre/archetype from `manifest.voice_casting` (if present)
* `manifest.dubbing_style`, `manifest.target_lang`, `manifest.video_meta.duration_ms`
* Optional `brand_tone` (passed by FlowRelay from `brands.tone_prompt`)


4. Route 1 single structured-JSON Gemini call through DubPipe's **existing `api_key_rotator` + Stage 5 model pool** (`responseMimeType: "application/json"`, `responseJsonSchema`).
* If the rotator exhausts all keys/models: raise the existing `NoAvailableKeysError` / pause exception cleanly (CLI maps it to exit code `75` and emits `{status: "paused_no_keys", next_retry_at: ...}` when `--json` is set—do NOT silently fall back to `"Discover amazing new content! ✨"`!).


5. Normalize hashtags (strip spaces, ensure `#` prefix, cap to `max_hashtags`), build `full_caption_text`, atomically save to `job_dir / "social_caption.json"` via `.tmp` + `os.replace`, and return `SocialCaption`.

### 5.3 `src/dubpipe/pipeline/feedback_applier.py` (`dubpipe apply-feedback`)

Signature: `apply_user_feedback(manifest: JobManifest, job_dir: Path, note: str, config: AppConfig) -> FeedbackPatch`

**Step 1 — Deterministic Direct-Syntax Parser (Zero LLM Calls):**
Parse non-empty lines of `note.strip()`. Treat the entire note as `"direct"` mode ONLY if **every** non-empty line matches one of:

* Voice directive (case-insensitive): `^voice\s*:\s*([A-Za-z0-9_-]+)$`
* Validate `<voice_name>` strictly against `voice_catalog.py` for the active TTS provider (case-insensitive canonical match; explicitly reject `alec` or unknown voices with a clear `DubPipeError` listing approved voices!).


* Segment line edit: `^(?:seg(?:ment)?\s*)?#?(\d+)\s*[:\-=>]\s*(.+)$`
* Validate `segment_id` exists in `manifest.segments`.
* Sanitize text through `glossary.py` (`sanitize_target_tts_text`) and recompute `estimated_aksharas`.



**Step 2 — Natural-Language Fallback (1 Structured JSON Gemini Call via `api_key_rotator`):**
If ANY line in `note` does not match direct syntax (e.g., *"make line 2 and 3 sound scarier and shorter, also switch to Orus"*):

1. Enforce `allow_external_translation` guard (fail cleanly under `--offline` telling the user to use direct `N: <text>` syntax offline).
2. Send current segments (`id`, `source_text`, `target_text`, `slot_ms`, `estimated_aksharas`, `acting.emotion`, `acting.tts_direction`, `acting.speaking_pace`), current voice + approved voice list from `voice_catalog.py`, `hinglish_genres.yaml` guidance, and user's `note` in **1 single structured JSON call** through `api_key_rotator`.
3. Validate returned `FeedbackPatch`:
* Reject unknown `segment_id`s or unapproved `voice_override`s (never silently accept `alec` or hallucinated voice names).
* Assert at least one concrete change (`voice_override` OR non-empty `segment_edits`), else raise `DubPipeError("Feedback produced no actionable edits; please specify line number or desired change.")`.
* Run `sanitize_target_tts_text()` on every edited `new_target_text` and recompute `estimated_aksharas`.



**Step 3 — Surgical Manifest Invalidation & Atomic Save:**

* If `voice_override` is set: call `set_voice_override(manifest, ...)` (marks `synthesize`, `align`, `mix_remux` stale; does NOT touch `ingest`–`translate`).
* For each `op` in `segment_edits`:
* Update `seg.target_text` (if `new_target_text`), `seg.acting.emotion`, `seg.acting.tts_direction`, `seg.acting.speaking_pace`, set `seg.manual_override = True`, set ONLY that segment's `status.tts`, `status.alignment`, `status.quality` to `"stale"` (keeping all untouched segments `"completed"`!).
* Roll `stage_status["synthesize"]`, `["align"]`, `["mix_remux"]` to `"stale"` if previously `"completed"`.


* Atomically save `manifest.json` and return `FeedbackPatch` (so FlowRelay can immediately run `dubpipe resume <job_id>` and regenerate only the changed lines in ~15–45 seconds!).

### 5.4 Uniform-Model Seam Guard (`src/dubpipe/pipeline/s6_synthesize.py`)

Inspect how `s6_synthesize.py` currently records the model used per synthesized chunk/segment (`models_used` / sidecar `.meta.json`):

1. Store `model_used` inside each segment/chunk's sidecar `.meta.json` (backward-compatible default `None` for older caches).
2. Track `primary_chunk_model`: the actual TTS model that rendered the first chunk of the current job.
3. If a subsequent chunk renders on (or must step down to) a **different** model while `config.tts.require_uniform_model` is `True`:
* **`uniform_model_policy == "pause_on_stepdown"` (default for `expressive_gemini.yaml`):**
* Do NOT mix two different TTS models in one reel!
* Leave already-completed primary-model segments intact on disk, set `manifest.stage_status["synthesize"] = "paused_no_keys"` with `PauseState` (`reason="uniform_model_stepdown_blocked"`, `failed_stage="synthesize"`, `next_retry_at` from rotator's earliest primary-model cooldown), atomically save `manifest.json`, and raise the pause exception (CLI exits `75`).


* **`uniform_model_policy == "rerender_on_stepdown"`:**
* Pin the stepped-down model as the job's uniform target model, invalidate earlier segments rendered on the prior model (max **1** full uniform re-render pass per job to prevent infinite loops!), and render all segments consistently on that single model so there is zero audible timbre jump.




4. Keep `require_uniform_model: False` by default in `configs/default.yaml` and comparison configs unless explicitly enabled via YAML or `--uniform-model`.

### 5.5 CLI `--voice`, `inspect --json`, and Exit Code `75` (`src/dubpipe/cli.py`)

* **`dubpipe run ... --voice <name>` / `dubpipe resume ... --voice <name>`:**
* Validate `<name>` against `voice_catalog.py` before running Stage 1/6 (fail fast with exit code `2` on invalid/excluded voice like `alec`).
* Persist override via `set_voice_override()` so Stage 5 auto-casting respects the pinned voice rather than replacing it.


* **`dubpipe inspect <job_id> --json`:**
* Prints pure JSON (`InspectSummary.model_dump_json(indent=2)`) to stdout with zero Rich ANSI escape codes or banner text!


* **Exit Code `75` (`EXIT_PAUSED_NO_KEYS`):**
* Wrap `run`, `resume`, `caption`, and `apply-feedback` so whenever the job ends in `paused_no_keys`, CLI prints a clean warning (or pure JSON error/pause payload when `--json` is passed) and exits via `raise typer.Exit(code=75)`.



---

## 6. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v` — ZERO Live API Calls!)

1. `tests/test_captioner.py`:
* Mock rotator + Gemini structured JSON response -> verifies `SocialCaption` validates, normalizes `#` hashtags, saves `workspaces/{job_id}/social_caption.json`, and feeds `target_text` + `brand_tone` into the prompt (never leaks API keys).
* Simulates exhausted rotator -> verifies `dubpipe caption <job_id> --json` exits with code **`75`** and valid JSON containing `paused_no_keys`.
* Under `--offline` -> raises `ExternalAPIBlockedError`.


2. `tests/test_feedback_applier.py`:
* **Direct multi-line syntax (`"2: नया टेक्स्ट\nvoice: Orus"`):** Zero LLM calls made; updates ONLY segment 2 (`manual_override=True`, `status.tts="stale"`), leaves segments 1 & 3 `"completed"`, pins `Orus` in `voice_casting`.
* **Excluded voice guard (`"voice: alec"`):** Fails fast with `DubPipeError` without corrupting `manifest.json`.
* **Natural-language feedback (`"make line 3 darker and punchier"`):** Mock rotator returns `FeedbackPatch` -> applies ONLY segment 3's text/emotion/direction, returns concise `change_summary`, invalidates ONLY segment 3 downstream.
* **Offline NL guard:** Natural-language feedback under `--offline` fails clearly while direct syntax `"2: नया टेक्स्ट"` still works 100% offline!


3. `tests/test_uniform_model_and_cli_contract.py`:
* **Uniform-model seam guard (`pause_on_stepdown`):** Chunk 1 renders on `gemini-3.8-flash-tts`, chunk 2 tries to step down to `gemini-3.1-flash-tts-preview` -> verifies Stage 6 pauses cleanly with `paused_no_keys` and CLI exits **`75`**, preserving chunk 1.
* **Uniform-model seam guard (`rerender_on_stepdown`):** Verifies earlier chunk is invalidated once and all chunks finish uniformly on the single stepped-down model.
* **`dubpipe inspect <job_id> --json`:** Parses cleanly via `json.loads(result.stdout)` with zero ANSI codes and accurate `qc_passed`, `voice_used`, `output_exists`, `is_paused_no_keys`.
* **`--voice` validation:** Rejects `alec` with exit code `2`; accepts `Fenrir` / `Orus`.
* **`configs/default.yaml` parity:** Verifies Stage 5 fallback model pool is configured while `allow_external_tts` stays `False` and `tts.provider == "indic_parler_local"`.



### Real End-to-End Smoke Verification (Against Existing Completed Workspace)

Run against one of your already-verified workspaces (e.g., `test_reel` / `mvp_test_hi` — zero need to re-run separation/ASR/TTS!):

```bash
# 1. Machine-readable inspect JSON
.venv/Scripts/dubpipe.exe inspect <existing_job_id> --json

# 2. Generate real Hinglish IG caption via shared api_key_rotator
.venv/Scripts/dubpipe.exe caption <existing_job_id> --brand-tone "suspenseful Hinglish storytelling" --json

# 3. Verify direct-syntax dry check on a copied temp workspace (do not mutate your golden reel)
#    or test `dubpipe keys status` to confirm rotator tracked the caption call cleanly
.venv/Scripts/dubpipe.exe keys status

```

---

## 7. Verification Gate (Definition of Done)

PRD-08 is complete ONLY when ALL of the following pass:

1. Core `.venv` remains **strictly PyTorch-free** (`python -c "import torch"` fails with `ModuleNotFoundError`).
2. `.venv/Scripts/pytest.exe -v` passes **100%** of all existing `108` tests PLUS all new PRD-08 tests (zero skipped/broken legacy tests).
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. `dubpipe inspect <existing_job_id> --json` outputs clean parseable JSON, and `dubpipe caption <existing_job_id> --json` writes a verified Hinglish `social_caption.json` through `state/api_key_rotator.db` with zero leaked secrets.
5. `AGENTS.md` is at v3.0 and `SYSTEM_STATE.md` is updated with `PRD-08` marked `[x] COMPLETED`, updated total pytest count, and `Next PRD to Execute` set to `docs/prds/PRD-09_FLOWRELAY_STABILIZATION_AND_META_UPGRADE.md`.