# PRD-04 (v2.1): Stage 5 — Gemini Dubbing Director (`light_hinglish`) + NLLB-200 Offline Fallback

> **As-Built Status (`2026-12-22`): `[x] COMPLETED` (expanded with Multimodal Audio, 11-Video Genre Guide, Auto Voice Casting, Adaptive Pacing & Cyclic Key Rotator)**
> - **Multimodal audio-aware dubbing:** Sends inline 16 kHz mono 32 kbps MP3 vocal track alongside segment prosody (`_encode_audio_inline_mp3`) and populates `ActingDirection.tts_direction` alongside `parler_caption`.
> - **11-video genre guide & skill:** Loads `configs/style_guides/hinglish_genres.yaml` (6 archetypes, English-mix bands, hook/CTA patterns, ban list) into `_build_system_prompt()`, mirrored in `.agents/skills/dubpipe-hinglish-script/SKILL.md`.
> - **LLM Auto Voice Casting:** Returns optional `recommended_gemini_voice`, `recommended_speechify_voice`, and `voice_selection_reason` validated against `configs/style_guides/voice_catalog.yaml` (`alec` / `en-GB` excluded) → `manifest.voice_casting`.
> - **Empirical adaptive pacing & 2-round pre-TTS tightening:** `estimate_reel_target_rate()` sets `5.9 ak/s` (dramatic/suspense, `src median < 4.8 syl/s`) or `7.2 ak/s` (brisk explainer, `>= 4.8 syl/s`), drives 2-round word+percent tightening before TTS, passes `aksharas_per_sec=reel_rate` into `estimate_duration_and_risk()`, and warns on under-fill (`< 0.72 * reel_rate` on slots `>= 2.2s`).
> - **Cyclic API Key Rotator (`src/dubpipe/api_key_rotator/`):** Multi-key SQLite WAL rotator (`BEGIN IMMEDIATE`, SHA-256 fingerprint sync, `paused_no_keys` checkpointing), `75s` HTTP timeout, `404_MODEL_UNAVAILABLE` instant per-model rotation (6h TTL), 3-fail per-model transient circuit breaker, `primary_transient_max_attempts=2`, empty-candidate `finishReason` retry (`503`), and honest `models_used` / `fallback_used` telemetry.
> - **Tier 4 pronunciation fixes:** `configs/glossaries/hi.yaml` adds `tts_pronunciation_fixes` (`Diner`→`डाइनर`, `Mayor`→`मेयर`, `Grandma`→`ग्रैंडमा`, `Sweater`→`स्वेटर`) for mixed-Hinglish cloud TTS.

## 1. Objective
Implement Stage 5 of `dubpipe` (`translate`) with a **dual-provider architecture** solving the literal-translation and flat-delivery failures uncovered in `PRD-00`:

1. **Primary V1 Translator — `gemini_api` (Movie/Netflix-India Dubbing Adapter & Acting Director):**
   - Runs directly from core `.venv` via `httpx` using `GEMINI_API_KEY` from `.env` (zero paid subscription required on Google AI Studio Free Tier; defaults to `gemini-3.8-flash`, configurable to `gemini-3.5-flash-lite` or `gemini-4-hydrogen`).
   - Sends the **entire reel transcript + per-segment timing & acoustic prosody** in **ONE single structured-JSON request** (minimizing Free Tier RPM usage and preserving full story context).
   - Generates **natural, conversational light Hinglish** written in **clean Devanagari script** (idiomatic storytelling—e.g., `"Follow for part two"` -> `"पार्ट टू के लिए फॉलो करो।"`, never word-for-word textbook Hindi) sized to fit each segment's `slot_ms` akshara budget.
   - Generates per-segment **`ActingDirection`** cues (`emotion`, `delivery_notes`, expressive `parler_caption`, `exaggeration`, `cfg_weight`, `speaking_pace`) so Stage 6 local TTS delivers suspense, tension, or warmth instead of flat studio reading.
   - Exposes a targeted `rewrite_segments_shorter(...)` helper ready for Stage 7 (`PRD-06`) overflow recovery.
2. **Air-Gapped Offline Fallback — `nllb_local` (`facebook/nllb-200-distilled-600M` via CTranslate2):**
   - Runs 100% locally inside `.venvs/asr_nllb` whenever `--offline` is passed or `translation.provider: nllb_local` is configured.
   - Applies the 3-tier deterministic Hindi glossary (`configs/glossaries/hi.yaml`) and derives baseline `ActingDirection` heuristics from measured `prosody` (`rms_dbfs`, `syllables_per_sec`) so Stage 6 always receives valid acting metadata offline.
3. **Shared Foundations:**
   - Reusable `providers/cloud_base.py` (secret-safe env key loader, injectable `HttpTransport` Protocol, bounded HTTP `429`/`5xx` retry backoff — reused later by `PRD-07`).
   - Orthographic Indic akshara/syllable estimator (`quality/syllable_estimator.py`).
   - Enhanced `dubpipe edit-segment` CLI supporting both text AND acting-direction overrides (`--text`, `--emotion`, `--exaggeration`).

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install `torch`, `ctranslate2`, `transformers`, or `sentencepiece` into core `.venv`. All NLLB-200 conversion and inference MUST remain isolated in `src/dubpipe_workers/nllb_worker.py` (`.venvs/asr_nllb`).
- **DO NOT** make live Gemini API calls inside `pytest` unit tests! All `tests/` MUST run 100% offline using an injected `MockHttpTransport`. (Real Gemini smoke test runs separately via CLI in Section 5.)
- **DO NOT** hardcode, print, or write `GEMINI_API_KEY` into `manifest.json`, `worker_io/*.json`, logs, or error messages.
- **DO NOT** send 1 Gemini request per segment (burning Free Tier RPM and destroying narrative context). Always batch all pending segments into **1 structured JSON call** per reel.
- **DO NOT** implement Stage 6 (`s6_synthesize.py`) or other cloud providers (`openai_api`, `sarvam_api`, `cartesia_api`, `elevenlabs_api`) in this PRD. Those belong to `PRD-05` and `PRD-07`.
- **DO NOT** overwrite segments where `manual_override == True` and `status.translation == "completed"` during `dubpipe resume`.

---

## 3. Files to Create / Modify (Exact Manifest)

### Create
```text
configs/glossaries/hi.yaml                       # Deterministic spoken Hindi / light Hinglish glossary rules
src/dubpipe/providers/cloud_base.py              # Env key loader, HttpTransport Protocol, HttpxTransport + retry
src/dubpipe/providers/translators/__init__.py    # Package marker + translator registration
src/dubpipe/providers/translators/glossary.py    # Script validator + deterministic post-glossary / cleanup
src/dubpipe/providers/translators/gemini_api.py  # Primary Gemini Flash Dubbing Adapter & Acting Director
src/dubpipe/providers/translators/nllb_local.py  # Offline TranslatorProvider wrapping nllb_worker
src/dubpipe_workers/nllb_worker.py               # Isolated .venvs/asr_nllb CTranslate2 worker
src/dubpipe/quality/__init__.py                  # Quality package marker (expanded in PRD-06)
src/dubpipe/quality/syllable_estimator.py        # Devanagari & Tamil akshara counter + duration risk check
src/dubpipe/pipeline/s5_translate.py             # Stage 5 handler: resumable dubbing translation + telemetry
tests/test_syllable_estimator.py                 # Unit tests for Devanagari/Tamil aksharas & overflow risk
tests/test_glossary.py                           # Unit tests for Hindi glossary, loanwords & script check
tests/test_gemini_translator.py                  # Offline MockHttpTransport tests for prompt, schema, 429 retry
tests/test_s5_translate.py                       # Stage 5, NLLB fallback, --offline switch & edit-segment tests

```

### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/providers/registry.py`: Register `gemini_api` (`is_external=True`, `kind="translator"`) and `nllb_local` (`is_external=False`, `kind="translator"`, `license_note="CC BY-NC 4.0 (non-commercial research weights)"`) in default registry bootstrap.
* `src/dubpipe/pipeline/orchestrator.py`: Register `"translate"` in `get_default_stage_handlers()`.
* `src/dubpipe/cli.py`:
* Add `dubpipe edit-segment <job_id> --seg <id> [--text "<new Hindi>"] [--emotion "<label>"] [--exaggeration <float>] [--config ...]`
* Enhance `dubpipe inspect <job_id>` to display `target_text`, `acting.emotion`, `acting.exaggeration`, `estimated_aksharas`, `manual_override`, and overflow warnings.



---

## 4. Detailed Module & Contract Specifications

### 4.1 `src/dubpipe/providers/cloud_base.py` (Shared Cloud Client Infrastructure)

* `require_env_key(env_var_name: str, provider_name: str) -> str`:
* Reads `os.environ.get(env_var_name, "").strip()`.
* Raises `MissingAPIKeyError(f"Set {env_var_name} in .env or environment to use '{provider_name}' (or pass --offline to use nllb_local).")` if empty. Never echoes the key value.


* `HttpResponse` (dataclass): `status_code: int`, `json_body: dict[str, Any] | None`, `raw_bytes: bytes`, `headers: dict[str, str]`.
* `HttpTransport(Protocol)`:
* `def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> HttpResponse: ...`
* `def post_multipart(self, url: str, headers: dict[str, str], data: dict[str, Any], files: dict[str, Any], timeout: float) -> HttpResponse: ...`


* `HttpxTransport`:
* Uses `httpx.Client(timeout=timeout)` with bounded exponential backoff (up to `max_retries=3`, delays `2s -> 5s -> 12s`, honoring `Retry-After` header when present) specifically for HTTP `429` (`RESOURCE_EXHAUSTED`) and `500/502/503/504`.
* Redacts `x-goog-api-key` and `Authorization` headers in any exception message or debug log.



### 4.2 `src/dubpipe/providers/translators/gemini_api.py` (Primary Dubbing Director)

Implements `TranslatorProvider` (`PRD-01` v2.1):

* `descriptor = ProviderDescriptor(name="gemini_api", kind="translator", is_external=True, supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or", "ur"), license_note="Google Gemini Developer API (Free Tier / Pay-as-you-go; verify active model quota in AI Studio)")`
* **Verified REST Endpoint & Auth:**
* URL: `f"https://generativelanguage.googleapis.com/v1beta/models/{config.translation.gemini_model}:generateContent"`
* Header: `{"x-goog-api-key": api_key, "Content-Type": "application/json"}`


* **Structured JSON Response Schema (via Pydantic `.model_json_schema()`):**
Define internal response models `_GeminiDubbingItem` and `_GeminiDubbingResponse`:
* `reel_genre_tone: str` (e.g., `"suspense storytelling"`, `"motivational explainer"`)
* `segments: list[_GeminiDubbingItem]`, each containing:
* `segment_id: int`
* `target_text: str` (spoken light Hinglish in native Devanagari script, ending with `।`, `?`, or `!`)
* `emotion: str` (e.g., `"hushed_tension"`, `"curious_build"`, `"dramatic_reveal"`, `"warm_conversational"`)
* `delivery_notes: str` (brief 5–12 word acting direction)
* `parler_caption: str` (expressive 1-sentence studio description for `indic-parler-tts` describing pitch inflection, pace, and emotional tone — explicitly forbidden from using `"flat"` or `"balanced pitch"` boilerplate!)
* `exaggeration: float` (`0.45` to `0.95` for `ChatterboxMultilingualTTS`)
* `cfg_weight: float` (`0.0` to `0.25`, defaulting to `0.0` for cross-lingual Hindi to avoid English accent bleed)
* `speaking_pace: Literal["slow", "normal", "fast"]`




* **Request Payload (`generationConfig`):**
```python
payload = {
    "systemInstruction": {"parts": [{"text": system_prompt}]},
    "contents": [{"role": "user", "parts": [{"text": user_payload_json}]}],
    "generationConfig": {
        "temperature": 0.4,
        "responseMimeType": "application/json",
        "responseJsonSchema": _GeminiDubbingResponse.model_json_schema(),
    },
}

```


* **Dubbing Prompt Requirements (Solves PRD-00 Literal & Flat Failures):**
Pass the full segment array as JSON (`segment_id`, `slot_ms`, `target_akshara_budget`, `source_text`, `rms_dbfs`, `syllables_per_sec`, `pause_before_ms`, `pause_after_ms`) with explicit system rules:
1. **Dub like Netflix India / top Indian YouTube storytellers, NEVER word-for-word translation:** Preserve dramatic hooks, idioms, punchlines, and implicit context (e.g., `"I got an A"` in a school story -> `"मेरा ए ग्रेड आया"`, `"Follow for part two"` -> `"पार्ट टू के लिए फॉलो करो।"`, `"hasn't moved an inch"` -> `"एक इंच भी नहीं हिला"`).
2. **Style Enforcement (`style` parameter):**
* `light_hinglish` (default): Natural spoken Hindi grammar with everyday English loanwords (`पार्ट टू`, `फॉलो`, `कॉफी`, `डाइनर`, `स्टार्टअप`, `एल्गोरिदम`) written **phonetically in Devanagari script** (zero stray Latin letters, because IndicF5/Parler/Chatterbox Hindi mispronounce raw Latin words!).
* `conversational`: Slightly cleaner everyday Hindi with minimal English loanwords.
* `pure_native`: Formal native vocabulary.


3. **Strict Timing Budget:** Target `<= target_akshara_budget` aksharas (`round((slot_ms / 1000.0) * aksharas_per_sec * 1.05)`) per segment so dubbed lines fit visual cuts without unnatural speedup.
4. **Punctuation Hygiene for Local TTS:** End every declarative Hindi line with `।` (Devanagari danda, never bare ASCII `.` mid-Hindi) and use `,` / `?` / `!` deliberately to guide natural breath cadence.
5. **Dynamic Acting Direction:** Use each segment's measured `rms_dbfs` and `syllables_per_sec` relative to the reel's median to vary `emotion`, `parler_caption`, `exaggeration`, and `speaking_pace` across quiet suspense vs. peak climax lines.


* **Strict Response Validation:**
* Parse `candidates[0].content.parts[0].text` via `_GeminiDubbingResponse.model_validate_json(...)`.
* Verify exact 1-to-1 `segment_id` match with input segments (if a segment ID is missing or duplicated, raise a clear `DubPipeError` rather than silently misaligning lines!).
* Run `glossary.py` Latin-to-Devanagari safety pass + punctuation cleanup on each `target_text`, and clamp `exaggeration` to `[0.25, 1.5]` and `cfg_weight` to `[0.0, 1.0]`.


* **Targeted Shortening Helper (`rewrite_segments_shorter`):**
* Accepts overflowing segments `[(seg, target_max_aksharas), ...]` plus full reel context -> 1 single Gemini JSON call returning strictly tighter Devanagari rewrites while preserving meaning and `ActingDirection`. (Called optionally by Stage 7 in `PRD-06`.)



### 4.3 `src/dubpipe/providers/translators/nllb_local.py` & `src/dubpipe_workers/nllb_worker.py` (Offline Fallback)

Keep the complete 100% offline CTranslate2 NLLB-200 stack working cleanly:

* **FLORES-200 Map:** `en -> eng_Latn`, `hi -> hin_Deva`, `mr -> mar_Deva`, `ta -> tam_Taml`, `te -> tel_Telu`, `bn -> ben_Beng`, `gu -> guj_Gujr`, `kn -> kan_Knda`, `ml -> mal_Mlym`, `pa -> pan_Guru`, `or -> ory_Orya`, `ur -> urd_Arab`.
* **`nllb_worker.py` (inside `.venvs/asr_nllb`):**
* Reuses `benchmarks/models/nllb-200-distilled-600M-ct2/model.bin` if present from `PRD-00` (copying to `models/nllb-200-distilled-600M-ct2`), else converts once via `ct2-transformers-converter --quantization int8` and saves tokenizer locally so all subsequent runs load with `local_files_only=True`.
* CUDA (`int8_float16`) with automatic OOM fallback to CPU (`int8`), batch size 8, stripping leading target language token.


* **`nllb_local.py`:**
* Applies `apply_source_normalizations()` -> invokes `nllb_worker` -> applies `apply_post_glossary()`.
* **Acoustic-Derived Offline `ActingDirection`:** Computes reel median `rms_dbfs` and maps louder/faster segments to higher `exaggeration` (`0.75–0.85`) and quieter/slower segments to softer/hushed `parler_caption` + `exaggeration` (`0.55–0.65`), `cfg_weight=0.0` so offline mode still produces expressive metadata rather than flat defaults.



### 4.4 `configs/glossaries/hi.yaml` & `src/dubpipe/providers/translators/glossary.py`

* Retain the 3-tier Hindi glossary (`source_normalizations`, `post_replacements`, `latin_to_native` including reel/storytelling terms like `part`, `follow`, `coffee`, `diner`, `algorithm`, `startup`, `dopamine`, `consistency`, `reels`, `video`, `youtube`, `instagram`, `ai`).
* `sanitize_hindi_tts_text(text: str, rules: GlossaryRules) -> str`:
* Applies `latin_to_native` whole-word phonetic replacement (catching any stray English words even in Gemini output).
* Replaces trailing ASCII `.` on Devanagari sentences with `।` (keeping `?` and `!` intact).
* Collapses duplicate spaces/punctuation.


* `validate_target_script(text: str, target_lang: str) -> tuple[bool, float]`: checks non-empty target script ratio (`\u0900-\u097F` for `hi`/`mr`, `\u0B80-\u0BFF` for `ta`).

### 4.5 `src/dubpipe/quality/syllable_estimator.py` (Core `.venv` — Pure Python)

* `count_devanagari_aksharas(word: str) -> int`: counts independent vowels + consonants NOT followed by virama/halant (`\u094D`, permitting optional nukta `\u093C`). Matras, anusvara, chandrabindu, visarga, and danda do not add extra aksharas (`"नमस्ते"` -> `3`, `"अनुशासन"` -> `5`, `"कंसिस्टेंसी"` -> `4`).
* `count_tamil_aksharas(word: str) -> int`: independent vowels + consonants NOT followed by pulli (`\u0BCD`).
* `estimate_aksharas(text: str, lang: str) -> int`: token-aware dispatcher supporting Devanagari, Tamil, Latin fallback (`estimate_english_syllables`), and digits.
* `estimate_duration_and_risk(aksharas: int, slot_ms: int, aksharas_per_sec: float = 5.0, max_stretch: float = 1.15) -> dict[str, Any]` (Stage 5 passes calibrated `aksharas_per_sec=reel_rate`, `5.9` or `7.2`).

### 4.6 `src/dubpipe/pipeline/s5_translate.py`

Signature: `run_translate(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify `len(manifest.segments) > 0`.
2. Resolve active translator via `ProviderRegistry.get_translator(config)` (enforces `allow_external_translation` guard automatically!).
3. **Segment-Level Resumability Filter:**
* Select ONLY segments where `s.status.translation != "completed"` (preserving `manual_override == True` completed segments).
* Note: For `gemini_api`, if only a subset of segments are pending, still pass read-only surrounding segments as narrative context while updating ONLY the pending segments!
* If `not pending_segs`: skip immediately.


4. Call `results = provider.translate_segments(pending_segs, manifest.source_lang, manifest.target_lang, job_dir, style=manifest.dubbing_style)`.
5. Map results by `segment_id`, update each pending segment's `target_text`, `acting`, `estimated_aksharas`, `status.translation = "completed"`, and mark downstream `tts`/`alignment`/`quality` `"stale"` if previously `"completed"`.
6. Record `manifest.telemetry["translate"]` (for `gemini_api`: `venv="core"`, `model_id=config.translation.gemini_model`, `device_used="cpu"`, `elapsed_sec`; for `nllb_local`: exact worker telemetry).
7. Return updated `manifest`.

### 4.7 Enhanced `dubpipe edit-segment` CLI (`src/dubpipe/cli.py`)

```bash
dubpipe edit-segment <job_id> --seg <id> [--text "<new Hindi>"] [--emotion "<tone>"] [--exaggeration <0.25..1.5>] [--config ...]

```

* Updates `target_text` (if provided) and/or `acting.emotion` / `acting.exaggeration` (if provided), sets `manual_override = True`, recomputes `estimated_aksharas`, marks ONLY that segment's `tts`/`alignment`/`quality` as `"stale"`, and atomically saves `manifest.json`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v` — ZERO Live Network Calls!)

1. `tests/test_syllable_estimator.py`: verifies exact Devanagari (`"नमस्ते" == 3`, `"अनुशासन" == 5`, `"कंसिस्टेंसी" == 4`, `"ज़्यादातर" == 4`) and Tamil akshara counts + overflow flagging.
2. `tests/test_glossary.py`: verifies `configs/glossaries/hi.yaml` load, Tier 1/2/3 replacements, ASCII `.` -> `।` normalization, and script validation.
3. `tests/test_gemini_translator.py`:
* Injects `MockHttpTransport` returning a valid `_GeminiDubbingResponse` JSON string:
* Verifies **1 single POST call** hits `/v1beta/models/gemini-3.8-flash:generateContent` with `x-goog-api-key` header and `responseJsonSchema`.
* Verifies `TranslationResult` populates Devanagari `target_text` AND `ActingDirection` (`emotion`, `parler_caption`, `exaggeration`, `cfg_weight`, `speaking_pace`).
* Verifies HTTP `429` triggers bounded retry and succeeds on retry #2 without leaking `GEMINI_API_KEY` in any log or error.
* Verifies missing `GEMINI_API_KEY` raises `MissingAPIKeyError`.
* Verifies `load_config(offline=True)` blocks `gemini_api` with `ExternalAPIBlockedError` and switches cleanly to `nllb_local`.
* Verifies `rewrite_segments_shorter()` returns tightened text in 1 call.




4. `tests/test_s5_translate.py`:
* Tests `run_translate()` with both mocked `gemini_api` and mocked `nllb_local`.
* Tests resumability (second run skips completed segments) and `dubpipe edit-segment --seg 1 --text "..." --exaggeration 0.85` preserving `manual_override=True` and invalidating ONLY segment 1 downstream.



### Real End-to-End Smoke Tests (Both Gemini Primary & `--offline` NLLB Fallback)

```bash
# 1. Primary Gemini Flash Dubbing Director (uses GEMINI_API_KEY from .env, 1 single API call)
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang hi --style light_hinglish --job-id smoke_prd04_gemini --stop-after translate
.venv/Scripts/dubpipe.exe inspect smoke_prd04_gemini

# 2. 100% Offline NLLB-200 Fallback Verification
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang hi --offline --job-id smoke_prd04_nllb --stop-after translate
.venv/Scripts/dubpipe.exe inspect smoke_prd04_nllb

```

Verify:

* `smoke_prd04_gemini` produces natural, conversational light Hinglish in Devanagari with varied `acting.emotion`, non-flat `acting.parler_caption`, and `exaggeration` values—and ZERO secrets anywhere in `manifest.json`.
* `smoke_prd04_nllb` completes 100% offline using `.venvs/asr_nllb` and CTranslate2 `nllb-200-distilled-600M`.
* `dubpipe edit-segment smoke_prd04_gemini --seg 1 --exaggeration 0.90` updates ONLY segment 1 cleanly.

---

## 6. Verification Gate (Definition of Done)

1. Core `.venv` still has ZERO PyTorch / `ctranslate2` / `transformers` packages.
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 through PRD-04 tests completely offline.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. Both real-reel smoke tests (`gemini_api` primary AND `--offline` `nllb_local` fallback) pass on `benchmarks/input/test_reel.mp4`, with zero API keys persisted to disk.
5. `SYSTEM_STATE.md` is updated: `PRD-04` marked `[x] COMPLETED` with exact test count and real Stage 5 telemetry.