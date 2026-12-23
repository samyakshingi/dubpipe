# PRD-07 (v2.1): Phase 2 & 3 Readiness — Marathi/Tamil Dubbing, Paragraph Mode & Optional Cloud Plugins

> **As-Built Status (`2026-12-22`): `[x] COMPLETED`**
> - **Multilingual (`mr`, `ta`):** Added `configs/glossaries/mr.yaml` and `configs/glossaries/ta.yaml`, `sanitize_target_tts_text()` (preserves `.` for Tamil, `।` for Hindi/Marathi), Marathi/Tamil rules in `gemini_api.py`, and upfront `supported_langs` fail-fast validation in `s6_synthesize.py`. Verified offline with `smoke_prd07_mr` (`29/29` Devanagari, `37.57s`) and `smoke_prd07_ta` (`29/29` Tamil, `13.48s`).
> - **`paragraph_mode` & Studio/Speechify TTS:** `paragraph_chunker.py` (speech-weighted DP silence-valley slicer; expressive configs `8/1000ms/30s`), `gemini_tts_api.py`, `speechify_api.py`, `voice_catalog.py` (`alec` excluded), and `api_key_rotator/`.
> - **Remaining Optional Cloud Plugins (all behind explicit guards & `MockHttpTransport` tests; endpoints flagged `# VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING`):** `openai_api.py`, `sarvam_api.py`, `cartesia_api.py`, `elevenlabs_api.py`, optional `CloudProvidersConfig` in `config.py`, `ProviderRegistry.list_providers()`, and `dubpipe providers [--offline]`.
> - **Verification:** Core `.venv` PyTorch-free, `ruff` clean, **`108/108` pytest passed** (zero regressions).

## 1. Objective
Extend the completed v2.1 English-to-Hindi MVP (`PRD-06`) into a multilingual, A/B-testable, and cloud-optional platform **without modifying the core pipeline architecture or breaking local-TTS / `--offline` execution**:

1. **Marathi (`mr`) & Tamil (`ta`) Dubbing Support (Both Gemini Light-Code-Mix & Offline NLLB):**
   - Add spoken-language glossaries (`configs/glossaries/mr.yaml` and `configs/glossaries/ta.yaml`) with clean Devanagari Marathi (`mar_Deva`) and Tamil script (`tam_Taml`) phonetic loanwords.
   - Extend `gemini_api.py` (from `PRD-04`) with natural spoken Marathi (`light_hinglish` / `light_codemix` equivalent: conversational Pune/Mumbai Marathi storytelling) and spoken Tamil (natural conversational Tamil storytelling in Tamil script) dubbing instructions.
   - Enforce clean per-provider language capability checks so if the active local TTS provider does not support a requested language (e.g., verify whether `.venvs/chatterbox` `ChatterboxMultilingualTTS` supports `mr`/`ta` vs. `hi`-only), Stage 6 fails fast with a clear actionable provider-selection message instead of generating garbled audio.
2. **Configurable `paragraph_mode` Synthesis Strategy (Voice Continuity A/B Option):**
   - Add pure-DSP `paragraph_chunker.py` grouping 2–4 contiguous short segments (`gap <= 450 ms`, total slot `<= 16 s`) for smoother prosody across sentences, then slicing back into `work/segs/seg_XXX_raw.wav` via **akshara-guided silence-valley detection**—automatically falling back to `segment_mode` whenever a chunk lacks clean pause valleys.
3. **Remaining Optional Cloud Provider Plugins (Strictly Opt-In):**
   - Reusing `src/dubpipe/providers/cloud_base.py` (created in `PRD-04`), implement the remaining optional plugins behind existing Protocols:
     - Translator: `openai_api` (`OPENAI_API_KEY`, gated by `allow_external_translation: true`)
     - Voice-Cloning TTS: `sarvam_api` (`SARVAM_API_KEY`), `cartesia_api` (`CARTESIA_API_KEY`), `elevenlabs_api` (`ELEVENLABS_API_KEY`) — all gated by **`allow_external_tts: true`** AND `consent_confirmed: true`.
     - Studio Non-Cloned Reference TTS: `gemini_tts_api` (`GEMINI_API_KEY`, gated by `allow_external_tts: true`; clearly documented as **preset studio voiceover only — no voice cloning** so users can optionally benchmark expressiveness ceiling).
   - Add `dubpipe providers` CLI command displaying all local and cloud providers, active selection, granular guard status, supported languages, and license notes.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install PyTorch into core `.venv`.
- **DO NOT** re-implement `gemini_api.py` or `cloud_base.py` from scratch (both were already built in `PRD-04` v2.1; extend them cleanly without breaking `PRD-04` tests).
- **DO NOT** make live external API calls to OpenAI, Sarvam, Cartesia, ElevenLabs, or Gemini inside `pytest` unit tests. All plugin tests MUST use injected `MockHttpTransport`.
- **DO NOT** guess unverified live vendor HTTP schemas for fast-moving beta APIs—mark configurable `endpoint_url` / `model_id` constants clearly with `# VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING`.
- **DO NOT** build FastAPI or a Web UI yet (Phase 4).
- **DO NOT** log or persist any API keys to disk, `manifest.json`, or stdout.

---

## 3. Files to Create / Modify (Exact Manifest)

### Create
```text
configs/glossaries/mr.yaml                        # Spoken Marathi (Devanagari) glossary rules
configs/glossaries/ta.yaml                        # Spoken Tamil script glossary rules
src/dubpipe/pipeline/paragraph_chunker.py         # Paragraph grouping + akshara-guided valley splitter
src/dubpipe/providers/translators/openai_api.py   # Optional OpenAI-compatible JSON dubbing translator
src/dubpipe/providers/tts/sarvam_api.py           # Optional Sarvam AI voice-cloning TTS plugin
src/dubpipe/providers/tts/cartesia_api.py         # Optional Cartesia Sonic voice-cloning TTS plugin
src/dubpipe/providers/tts/elevenlabs_api.py       # Optional ElevenLabs v3/v4 voice-cloning TTS plugin
src/dubpipe/providers/tts/gemini_tts_api.py       # Optional Gemini studio preset-voice TTS (non-cloned)
tests/test_multilingual_glossaries.py             # Marathi & Tamil glossary, script & akshara tests
tests/test_paragraph_chunker.py                   # Grouping, valley splitting & automatic fallback tests
tests/test_cloud_plugins_and_guards.py            # Granular guard, missing-key, consent & mock-HTTP tests

```

### Modify (Minimal, Scoped Edits Only)

* `configs/default.yaml` & `src/dubpipe/config.py`: Add optional backward-compatible fields:
* `tts.paragraph_max_segments: 4`, `tts.paragraph_max_gap_ms: 450`, `tts.paragraph_max_slot_sec: 16.0`
* `cloud`: optional `CloudProvidersConfig` holding ONLY non-secret settings (model IDs, env var names, base URLs, timeouts — NEVER raw keys).


* `src/dubpipe/providers/translators/gemini_api.py`: Add language-specific dubbing style instructions for `mr` (conversational Marathi in Devanagari) and `ta` (conversational Tamil in Tamil script) cleanly alongside `hi`.
* `src/dubpipe/pipeline/s6_synthesize.py`:
* Validate `manifest.target_lang in provider.descriptor.supported_langs` upfront (clear `DubPipeError` listing compatible providers if unsupported).
* Support `config.tts.synthesis_strategy == "paragraph_mode"` alongside `"segment_mode"` (preserving `segment_mode` as default and keeping per-segment `.meta.json` resumability intact).


* `src/dubpipe/providers/registry.py`: Register `openai_api`, `sarvam_api`, `cartesia_api`, `elevenlabs_api`, and `gemini_tts_api` (all `is_external=True`) and expose `list_providers()`.
* `src/dubpipe/cli.py`: Add `dubpipe providers [--config configs/default.yaml] [--offline]`.

---

## 4. Detailed Module & Contract Specifications

### 4.1 `configs/glossaries/mr.yaml` & `configs/glossaries/ta.yaml`

* **`mr.yaml`:** `language: mr`, `script_unicode_range: ["0900", "097F"]`, `aksharas_per_sec: 4.9`, Tier 1 source normalizations (`5 AM`, `24/7`, `game-changer`, `100%`), Tier 2 Marathi post-replacements (`कलनविधी` -> `एल्गोरिदम`, `सुसंगतता` -> `कंसिस्टेंसी`, `अधिसूचना` -> `नोटिफिकेशन`), Tier 3 Devanagari phonetics (`algorithm: "एल्गोरिदम"`, `startup: "स्टार्टअप"`, `video: "व्हिडिओ"`, `habit: "हॅबिट"`, `habits: "हॅबिट्स"`, `part: "पार्ट"`, `follow: "फॉलो"`, `coffee: "कॉफी"`).
* **`ta.yaml`:** `language: ta`, `script_unicode_range: ["0B80", "0BFF"]`, `aksharas_per_sec: 5.3`, Tier 1 source normalizations, Tier 2 Tamil post-replacements (`நெறிமுறை` -> `அல்காரிதம்`, `அறிவிப்பு` -> `நோட்டிபிகேஷன்`), Tier 3 Tamil script phonetics (`algorithm: "அல்காரிதம்"`, `startup: "ஸ்டார்ட்அப்"`, `dopamine: "டோபமைன்"`, `video: "வீடியோ"`, `follow: "ஃபாலோ"`, `part: "பார்ட்"`, `coffee: "காபி"`).
* Note on punctuation: `glossary.py` uses `।` for Devanagari (`hi`, `mr`) and standard `.` / `?` / `!` for Tamil (`ta`).

### 4.2 `src/dubpipe/pipeline/paragraph_chunker.py`

1. `build_paragraph_chunks(pending_segments, max_segments=4, max_gap_ms=450, max_slot_sec=16.0)`:
* Groups contiguous pending segments respecting gap, count, and slot ceilings; preserves dominant `ActingDirection` (using median `exaggeration` and chunk-level `emotion`).


2. `split_paragraph_wav(paragraph_wav, segments, target_lang, pad_ms=35) -> list[np.ndarray] | None`:
* Computes cumulative akshara split ratios via `estimate_aksharas()`.
* Finds the deepest 40 ms smoothed RMS valley inside `expected_pos ± 22%`.
* **Quality Guard:** If any boundary valley is NOT at least `12 dB` quieter than the chunk's active speech median RMS, return `None` -> `s6_synthesize.py` logs a warning and cleanly falls back to `segment_mode` for ONLY that chunk's segments.



### 4.3 Optional Cloud Plugins (`is_external=True`)

All plugins inherit `HttpTransport` + `require_env_key` from `src/dubpipe/providers/cloud_base.py`:

* **`openai_api` (`kind="translator"`, `OPENAI_API_KEY`):** OpenAI-compatible Chat Completions structured-JSON dubbing adapter returning `list[TranslationResult]` (with `ActingDirection`) + `rewrite_segments_shorter()`. Supports configurable `base_url`.
* **`sarvam_api` (`kind="tts"`, `SARVAM_API_KEY`):** Voice cloning (`prepare_voice` + `synthesize_segment`) for Indian languages (`hi`, `mr`, `ta`, `te`, `bn`, `gu`, `kn`, `ml`, `pa`, `or`).
* **`cartesia_api` (`kind="tts"`, `CARTESIA_API_KEY`):** Cartesia Sonic multilingual cloning (`hi`, `mr`, `ta`, etc.) passing `acting.speaking_pace` / emotion controls where supported.
* **`elevenlabs_api` (`kind="tts"`, `ELEVENLABS_API_KEY`):** ElevenLabs Instant Voice Cloning (`prepare_voice` + `synthesize_segment`, multilingual v3/v4).
* **`gemini_tts_api` (`kind="tts"`, `GEMINI_API_KEY`):** Non-cloned studio voiceover reference using Gemini TTS (`responseModalities: ["AUDIO"]`, preset `voiceName`, PCM-to-WAV packaging). `descriptor.license_note` explicitly states `"Preset studio voices only (no voice cloning); useful as expressiveness ceiling benchmark."`

**Granular Guard Enforcement Verification:**

* Default config (`allow_external_translation: true`, `allow_external_tts: false`):
* `gemini_api` & `openai_api`: allowed (checked for env key).
* `sarvam_api`, `cartesia_api`, `elevenlabs_api`, `gemini_tts_api`: **HARD-BLOCKED** with `ExternalAPIBlockedError`.


* `--offline` config (`allow_external_translation: false`, `allow_external_tts: false`):
* ALL 6 cloud providers (`gemini_api`, `openai_api`, `sarvam_api`, `cartesia_api`, `elevenlabs_api`, `gemini_tts_api`): **HARD-BLOCKED** with `ExternalAPIBlockedError`.



### 4.4 `dubpipe providers` CLI Command

Prints a Rich table listing all registered providers with columns: `Name`, `Kind`, `Scope` (`local` / `cloud`), `Active`, `Status` (`allowed` / `blocked`), `Languages`, `License / Notes`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v` — ZERO Live Network Calls)

1. `tests/test_multilingual_glossaries.py`: verifies `mr.yaml` and `ta.yaml` loading, post-replacements, script validation, and akshara estimation (including Tamil `.` preservation vs. Devanagari `।`).
2. `tests/test_paragraph_chunker.py`: verifies grouping ceilings, synthetic 3-tone valley splitting (`±80 ms`), and automatic fallback to `segment_mode` when a continuous unpaused tone returns `None`.
3. `tests/test_cloud_plugins_and_guards.py`:
* Parametrized across `openai_api`, `sarvam_api`, `cartesia_api`, `elevenlabs_api`, `gemini_tts_api`:
* Under default config: cloud TTS plugins raise `ExternalAPIBlockedError`.
* Under `--offline`: ALL cloud translator and TTS plugins raise `ExternalAPIBlockedError`.
* When enabled without env key: raises `MissingAPIKeyError` (no secret leakage).
* When enabled with dummy key + `MockHttpTransport`: returns valid `TranslationResult` or valid WAV bytes (`actual_ms > 0`).


* Tests unsupported-language fail-fast guard in `s6_synthesize.py` and `dubpipe providers` output via `CliRunner`.



### Real Multilingual Stage 5 Smoke Tests

```bash
.venv/Scripts/dubpipe.exe providers
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang mr --offline --job-id smoke_prd07_mr --stop-after translate
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang ta --offline --job-id smoke_prd07_ta --stop-after translate

```

Verify Devanagari Marathi (`\u0900-\u097F`) and Tamil script (`\u0B80-\u0BFF`) outputs populate cleanly offline (`--offline`), and optionally test `--target-lang mr` with `gemini_api` if desired.

---

## 6. Verification Gate (Definition of Done)

1. Core `.venv` still has ZERO PyTorch / ML packages.
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 through PRD-07 tests offline.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. `dubpipe providers` and offline Marathi/Tamil Stage 5 smoke tests pass on `benchmarks/input/test_reel.mp4`.
5. `SYSTEM_STATE.md` updated: `PRD-07` marked `[x] COMPLETED` and `Active Phase` updated to **All Core PRDs Complete (V2.1 Local-TTS + Gemini Dubbing + Multilingual + Cloud-Ready)**.