# PRD-05 (v2.1): Stage 6 — Expressive Local TTS & Voice-Cloning Provider (`synthesize`)

> **As-Built Status (`2026-12-22`): `[x] COMPLETED` (`indic_parler_local` implemented; opt-in cloud TTS plugins added under PRD-07)**
> - **Implemented local default:** **`indic_parler_local`** (`src/dubpipe/providers/tts/indic_parler_local.py` + `src/dubpipe_workers/parler_worker.py`, `bfloat16` + dynamic acting captions, **NO `ChatterboxVC`**). Options A (`indicf5_local`) and C (`chatterbox_multilingual_local`) below were **not implemented** after PRD-00 listening rejection.
> - **Implemented opt-in cloud TTS providers (`allow_external_tts: true`):**
>   - `gemini_tts_api` (`src/dubpipe/providers/tts/gemini_tts_api.py`): preset studio voices (no cloning), best-first pool (`gemini-3.8-flash-tts` → `3.1-flash-tts-preview` → `3.8-flash-lite-tts` → `2.5-flash-preview-tts`), bare-script prompt guard for `gemini-3.*-tts`, empty/`finishReason` candidate validation as retryable `503`, `paragraph_mode`, and `voice: auto`.
>   - `speechify_api` (`src/dubpipe/providers/tts/speechify_api.py`): `simba-3.5`, `<prosody>`/`<break>` SSML only (`—` → `, `), Tier 4 `tts_pronunciation_fixes`, `segment_mode`, and `voice: auto`.
> - **Auto-casting & honest telemetry:** `src/dubpipe/providers/tts/voice_catalog.py` resolves `voice: auto` from `manifest.voice_casting` (`alec` excluded); `s6_synthesize.py` supports per-chunk checkpointing, `paused_no_keys`, optional `fallback_provider` (`null` in expressive/compare configs), and records comma-joined `models_used` + `fallback_used` / `fallback_reason`.

## 1. Objective
Implement Stage 6 of `dubpipe` (`synthesize`) using the **winning local voice-cloning path selected in `PRD-00`** (recorded in `SYSTEM_STATE.md -> Section 2`), wired behind the provider-agnostic `TTSProvider` Protocol with strict consent enforcement, per-segment **`ActingDirection`** tuning from Stage 5, single-load batch execution, and crash-resilient **segment-level resumability**.

This v2.1 spec directly resolves all three audio-quality defects uncovered in `PRD-00`:
1. **Flat / Robotic Delivery:** Passes per-segment `seg.acting` (`emotion`, `parler_caption`, `exaggeration`, `cfg_weight`, `speaking_pace`) into the local TTS engine instead of hardcoded neutral defaults.
2. **Excessive Dead Silence (45–57% in IndicF5):** Adds deterministic edge-silence trimming AND **internal dead-air compression** (`max_internal_silence_ms: 450`) inside `clip_utils.py`.
3. **Clipping & Harsh Distortion (+0.07 dBFS in ChatterboxVC):** Enforces pre-VC headroom (`-3.0 dBFS`) and post-TTS soft peak limiting (`target_peak_dbfs: -2.0 dBFS`) on every generated segment WAV.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **Read `SYSTEM_STATE.md -> Section 2` FIRST:** Identify which local TTS path won the `PRD-00` re-run (`chatterbox_multilingual_local`, `indicf5_local`, OR `native_vc_local`).
  - Implement ONLY the **winning provider and its isolated worker(s)** in this PRD (exact specs for all 3 paths are provided below so whichever won is 100% unambiguous).
  - Update `configs/default.yaml -> tts.provider` and `tts.venv` to match the recorded winner if not already set.
- **DO NOT** install `torch`, `torchaudio`, `transformers`, `f5-tts`, `parler-tts`, or `chatterbox-tts` into core `.venv`. All TTS/VC inference MUST live strictly in `src/dubpipe_workers/` inside `.venvs/*`.
- **DO NOT** guess Chatterbox or IndicF5 import paths—verify the exact module import inside the target `.venvs/<name>` with `python -c "import ..."` before writing worker code.
- **DO NOT** implement Stage 7 (`s7_align_match.py`), Stage 8 (`s8_mix_remux.py`), or cloud TTS plugins (`sarvam_api`, `cartesia_api`, `elevenlabs_api`). Those belong to `PRD-06` and `PRD-07`.
- **DO NOT** bypass `ConsentRequiredError` or `allow_external_tts: false`.
- **DO NOT** fake, copy, or generate sine-wave placeholder WAVs inside `src/`.

---

## 3. Files to Create / Modify (Exact Manifest)

### Create (Shared Core Stage 6 Files — Always Create)
```text
src/dubpipe/providers/tts/__init__.py              # Package marker + local TTS provider registration
src/dubpipe/providers/tts/clip_utils.py            # Acting-aware hash cache, internal silence compressor & peak limiter
src/dubpipe/pipeline/s6_synthesize.py              # Stage 6 handler: consent check, batch synthesis, resumability
tests/test_tts_clip_utils.py                       # Unit tests for internal silence compression, -2 dBFS cap & hash cache
tests/test_s6_synthesize.py                        # Stage 6, consent guard, crash-resume & acting-edit tests

```

### Create (Conditional on `PRD-00` Winner in `SYSTEM_STATE.md`)

* **If Winner is `chatterbox_multilingual_local` (Path C):**
```text
src/dubpipe_workers/chatterbox_mtl_worker.py     # Isolated .venvs/chatterbox batch worker (Python 3.11)
src/dubpipe/providers/tts/chatterbox_mtl_local.py

```


* **If Winner is `indicf5_local` (Path A):**
```text
src/dubpipe_workers/indicf5_worker.py            # Isolated .venvs/indicf5 batch worker (Python 3.10)
src/dubpipe/providers/tts/indicf5_local.py

```


* **If Winner is `native_vc_local` (Path B):**
```text
src/dubpipe_workers/parler_worker.py             # Isolated .venvs/parler batch worker (dynamic acting captions)
src/dubpipe_workers/chatterbox_vc_worker.py      # Isolated .venvs/chatterbox batch worker (headroom-safe VC)
src/dubpipe/providers/tts/native_vc_local.py

```



### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/providers/base.py`: Add `TTSSegmentRequest` (including `acting: ActingDirection`), `TTSSegmentResult`, and optional `synthesize_batch(...)` support without breaking `prepare_voice` / `synthesize_segment`.
* `src/dubpipe/providers/registry.py`: Register the winning local TTS provider (`is_external=False`, `kind="tts"`) in default registry bootstrap.
* `src/dubpipe/pipeline/orchestrator.py`: Register `"synthesize"` in `get_default_stage_handlers()`.
* `src/dubpipe/cli.py`: Ensure `dubpipe inspect <job_id>` displays each segment's `tts_status`, `actual_ms`, `actual_ms / slot_ms` ratio, and `acting.emotion` / `acting.exaggeration`.

---

## 4. Detailed Module & Contract Specifications

### 4.1 Crash-Resilient Checkpointing & Audio Hygiene (`src/dubpipe/providers/tts/clip_utils.py`)

1. **Acting-Aware Deterministic Cache Key (`compute_tts_cache_hash`):**
Must include BOTH text AND acting parameters so running `dubpipe edit-segment --seg 1 --exaggeration 0.90` cleanly invalidates ONLY segment 1:
```python
key = (
    f"{provider_name}|{model_id}|{voice_id}|{language}|{target_text.strip()}|"
    f"{acting.emotion}|{acting.parler_caption or ''}|{acting.exaggeration}|{acting.cfg_weight}|{acting.speaking_pace}"
)
cache_hash = sha256(key.encode("utf-8")).hexdigest()[:16]

```


2. **Atomic Per-Segment Sidecar (`seg_{id:03d}_raw.meta.json`):**
Written atomically immediately after each segment inside the worker loop (`{segment_id, cache_hash, sample_rate, raw_duration_ms}`). If killed mid-run, `dubpipe resume` verifies `cache_hash` and skips all completed clips.
3. **Edge Trimming, Internal Dead-Air Compression & Soft Limiting (`postprocess_and_validate_clip` — Core `.venv`):**
* Read synthesized WAV as mono `float64`; assert finite samples and audible speech (`peak_dbfs > -40.0`).
* **Edge Silence Trim:** Strip leading and trailing 20 ms RMS frames below `config.tts.trim_silence_db` (`-42.0 dBFS`), retaining `config.tts.pad_silence_ms` (`35 ms`) of clean breath margin.
* **Internal Silence Compression (PRD-00 IndicF5 Fix):** Scan internal contiguous silent runs below `trim_silence_db`:
* Any internal pause longer than `config.tts.max_internal_silence_ms` (`450 ms`) is compressed cleanly down to `300 ms` using a 15 ms half-cosine crossfade at the splice point (preserves natural dramatic pauses without leaving multi-second dead gaps!).


* **Anti-Clipping Headroom Limiter (PRD-00 ChatterboxVC Fix):** Apply smooth soft-knee peak limiting (`tanh`-blended ceiling above `-3.5 dBFS`) so final clip peak NEVER exceeds `config.tts.target_peak_dbfs` (`-2.0 dBFS` = `0.794` linear).
* Compute and persist `peak_dbfs` and `internal_silence_ratio` (fraction of frames below `trim_silence_db`) back into `seg_{id:03d}_raw.meta.json` so Stage 8 QC can audit every clip cleanly.
* Validate duration in `[150 ms, max_clip_duration_sec * 1000]`, apply 10 ms edge fades, atomically overwrite `seg_{id:03d}_raw.wav` (`PCM_24` mono at native sample rate), and return exact trimmed `actual_ms`.



### 4.2 Option C Spec (Use If `PRD-00` Winner == `chatterbox_multilingual_local`)

#### `src/dubpipe_workers/chatterbox_mtl_worker.py` (Runs Inside `.venvs/chatterbox`, Python 3.11)

* Verify exact import in `.venvs/chatterbox` before writing (expected: `from chatterbox.mtl_tts import ChatterboxMultilingualTTS`).
* **Input `WorkerRequest.payload`:**
* `ref_audio_path`: absolute path to `work/voice_ref.wav` (24 kHz mono, `-3.0 dBFS` complete sentence)
* `language`: target language code (e.g. `"hi"`)
* `default_exaggeration`: `float` (`0.70`)
* `default_cfg_weight`: `float` (`0.0`)
* `segments`: list of `{segment_id, text, out_wav, cache_hash, exaggeration, cfg_weight}`


* **Model Load, Length Guard & OOM Fallback:**
1. Load `model = ChatterboxMultilingualTTS.from_pretrained(device=device)` once (CUDA first if available, automatic fallback to `cpu` on OOM with `fallback_used=True` logged).
2. For each segment:
* Determine `exag = item["exaggeration"] if item["exaggeration"] is not None else default_exaggeration` (clamped `[0.25, 1.35]`).
* Determine `cfg = item["cfg_weight"] if item["cfg_weight"] is not None else default_cfg_weight` (clamped `[0.0, 0.5]`; keeping `0.0` for cross-lingual Hindi suppresses English accent carryover).
* **Long-Line Clause Split Guard:** If `len(text) > 280` characters, split cleanly on `।` / `?` / `!` / `,` into sub-chunks `<= 280` chars, synthesize each with the same `ref_audio_path`/`exag`/`cfg`, and concatenate with 120 ms breath silence (prevents autoregressive drift/hallucination on long sentences).
* Call:
```python
wav = model.generate(
    text=chunk_text,
    language_id=language,
    audio_prompt_path=ref_audio_path,
    exaggeration=exag,
    cfg_weight=cfg,
)

```


* Peak-limit to `-2.0 dBFS` before saving (`wav` -> 1D float32 numpy, `soundfile.write(..., model.sr, subtype="PCM_24")`), write atomically + write `.meta.json`.


3. Return `WorkerResponse` with `payload: {"results": [...]}` and real VRAM/RAM/wall-time telemetry.



#### `src/dubpipe/providers/tts/chatterbox_mtl_local.py`

* `descriptor`: `name="chatterbox_multilingual_local"`, `kind="tts"`, `is_external=False`, `supported_langs=("hi",)` (verify supported Indian language IDs inside `.venvs/chatterbox` and populate `supported_langs` accurately!), `license_note="chatterbox-tts is MIT licensed (embeds Resemble PerTh audio watermark)"`.
* `prepare_voice(ref_audio, ref_text, workspace_dir)`: validates `ref_audio.exists()` and returns content-hashed local voice ID.
* `synthesize_batch(...)`: invokes `run_worker(venv_name=config.tts.chatterbox_venv, worker_module="dubpipe_workers.chatterbox_mtl_worker", ...)`.

### 4.3 Option A Spec (Use If `PRD-00` Winner == `indicf5_local`)

#### `src/dubpipe_workers/indicf5_worker.py` (Runs Inside `.venvs/indicf5`, Python 3.10)

* Load `AutoModel.from_pretrained("ai4bharat/IndicF5", trust_remote_code=True)` once with CUDA -> CPU OOM fallback.
* Ensure every segment text ends cleanly with Hindi `।` / `?` / `!` (prevents trailing babble/silence).
* Pass verified complete-sentence `ref_audio_path` and exact verbatim `ref_text`.
* Peak-limit to `-2.0 dBFS`, write 24 kHz mono `PCM_24` WAV + `.meta.json` atomically per segment.
* Core `clip_utils.postprocess_and_validate_clip()` then runs internal dead-air compression (`max_internal_silence_ms: 450`) to eliminate IndicF5's long internal pauses.

#### `src/dubpipe/providers/tts/indicf5_local.py`

* `descriptor`: `name="indicf5_local"`, `kind="tts"`, `is_external=False`, `supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or", "as")`, `license_note="ai4bharat/IndicF5 is MIT licensed (gated Hugging Face download)"`.
* `prepare_voice(...)`: validates `ref_audio.exists()` AND non-empty `ref_text`.

### 4.4 Option B Spec (Use If `PRD-00` Winner == `native_vc_local`)

#### Worker 6A: `src/dubpipe_workers/parler_worker.py` (`.venvs/parler`, Python 3.11)

* Loads `ai4bharat/indic-parler-tts` with dual tokenizers (`AutoTokenizer.from_pretrained(repo)` and `AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)`).
* **Dynamic Expressive Caption Per Segment (PRD-00 Fix):** Uses `item["parler_caption"]` from Stage 5's `ActingDirection` (combining pitch-matched speaker name `Divya` for `global_f0_hz >= 165` else `Rohit` with the dynamic emotional/pacing caption — NEVER flat `"balanced pitch"` boilerplate!).
* **Pre-VC Headroom Limiting:** Peak-limits every `seg_{id:03d}_native.wav` strictly to **`-3.0 dBFS`** before saving so ChatterboxVC never receives overdriven input.
* Exits cleanly so 100% of VRAM is freed before Worker 6B boots.

#### Worker 6B: `src/dubpipe_workers/chatterbox_vc_worker.py` (`.venvs/chatterbox`, Python 3.11)

* Loads `ChatterboxVC.from_pretrained(device)` once with CUDA -> CPU OOM fallback.
* Converts every `seg_{id:03d}_native.wav` using `target_voice_path = work/voice_ref.wav`.
* **Post-VC Anti-Clipping Limiter:** Soft-limits output strictly to **`-2.0 dBFS`** before writing `seg_{id:03d}_raw.wav` + `.meta.json` atomically.

#### `src/dubpipe/providers/tts/native_vc_local.py`

* Chains `parler_worker` -> `chatterbox_vc_worker` in separate sequential subprocesses, aggregating telemetry (`max peak_vram_mb`, `sum elapsed_sec`).

### 4.5 `src/dubpipe/pipeline/s6_synthesize.py`

Signature: `run_synthesize(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Enforce `ConsentRequiredError` if `config.tts.require_consent_flag and not manifest.consent_confirmed`.
2. Validate `manifest.voice_ref.selected_path` exists and all segments have `status.translation == "completed"`.
3. Resolve active TTS provider via `ProviderRegistry.get_tts(config)` (automatically enforces `allow_external_tts: false`!).
4. Call `voice_id = provider.prepare_voice(ref_audio, manifest.voice_ref.selected_transcript, job_dir)`.
5. Scan `work/segs/` using acting-aware `compute_tts_cache_hash(...)` to recover already-synthesized segments after a crash and skip completed segments cleanly.
6. Dispatch ONLY pending segments via `provider.synthesize_batch(...)` (passing `seg.acting` for every segment).
7. Run `postprocess_and_validate_clip()` on every returned WAV, update `seg.tts_wav`, `seg.actual_ms`, `seg.status.tts = "completed"`, and mark downstream `alignment`/`quality` `"stale"` if previously `"completed"`.
8. Persist `manifest.telemetry["synthesize"]`. If any segment failed, mark `stage_status["synthesize"] = "partial"`, save manifest, and raise `DubPipeError` so completed clips are preserved on `dubpipe resume`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v`)

1. `tests/test_tts_clip_utils.py`:
* **Internal Silence Compression Regression Test (PRD-00 Fix):** Generate a synthetic 24 kHz WAV with `0.8s lead silence + 1.0s tone + 2.0s dead internal silence + 1.0s tone + 0.9s trail silence` (5.7s total) -> assert `postprocess_and_validate_clip()` compresses it cleanly to `~2.37s` (`1.0 + 0.30 + 1.0 + 2*0.035`), with `internal_silence_ratio < 0.25`.
* **Anti-Clipping Regression Test (PRD-00 Fix):** Feed a hot `+0.5 dBFS` (`1.06` linear) signal -> assert output peak is strictly `<= -1.9 dBFS` (`<= 0.804` linear) with zero `NaN`s.
* **Acting-Aware Hash Test:** Verify changing `acting.exaggeration` or `acting.parler_caption` changes `compute_tts_cache_hash()` even when `target_text` is identical.


2. `tests/test_s6_synthesize.py`:
* Verifies `ConsentRequiredError` when `consent_confirmed=False`.
* Verifies `ProviderRegistry.get_tts(config)` allows local winning provider when `allow_external_tts=False`.
* Tests full batch synthesis, zero-work second run, mid-run crash recovery (recovers segment 1 from `.meta.json`, dispatches only segments 2–3), and single-segment acting edit (`dubpipe edit-segment --seg 2 --exaggeration 0.95` -> re-synthesizes ONLY segment 2).



### Real End-to-End Hardware Smoke Test

```bash
# 1. Confirm consent guard blocks
.venv/Scripts/dubpipe.exe resume smoke_prd04_gemini --stop-after synthesize

# 2. Run with explicit consent
.venv/Scripts/dubpipe.exe resume smoke_prd04_gemini --confirm-consent --stop-after synthesize
.venv/Scripts/dubpipe.exe inspect smoke_prd04_gemini

```

Verify:

* Every `work/segs/seg_XXX_raw.wav` exists, has peak `<= -1.9 dBFS`, `internal_silence_ratio <= 0.42` *(recalibrated from `0.35` so intentional dramatic pauses pass while dead-air stalls still warn)*, and audible expressive Hindi speech.
* Editing segment 1's emotion/exaggeration (`dubpipe edit-segment smoke_prd04_gemini --seg 1 --exaggeration 0.90`) and running `dubpipe resume` regenerates **ONLY** `seg_001_raw.wav`.

---

## 6. Verification Gate (Definition of Done)

1. Core `.venv` still has ZERO PyTorch / TTS packages.
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 through PRD-05 tests.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. Real hardware smoke test passes on `benchmarks/input/test_reel.mp4` with verified headroom, silence ratio, consent guard, and single-segment regeneration.
5. `SYSTEM_STATE.md` is updated: `PRD-05` marked `[x] COMPLETED` with exact test count and real Stage 6 telemetry.