# PRD-03 (v2.1): Stage 3 (ASR + Prosody Profiling) and Stage 4 (Complete-Sentence Reference Voice Selector)

> **As-Built Status (`2026-12-22`): `[x] COMPLETED`**
> - Implemented as specified in `asr_worker.py`, `utterance_grouper.py`, `utils/prosody.py`, `s3_transcribe.py`, and `s4_ref_clip.py`, verified across `test_reel.MP4`, `test_reel2.MP4`, and `test_reel3.MP4`.
> - `manifest.segments[*].prosody.syllables_per_sec` now also drives Stage 5's empirical adaptive Hindi pacing rate (`estimate_reel_target_rate()` in `gemini_api.py`).

## 1. Objective
Implement Stages 3 and 4 of `dubpipe` and register them in `PipelineOrchestrator` so `dubpipe run <reel.mp4> --stop-after ref_clip` runs end-to-end completely offline, fixing the **mid-clause reference truncation** and **reference headroom** defects caught during `PRD-00`:

1. **Stage 3 — Isolated ASR, Sentence-Aware Utterance Grouping & Prosody Profiling (`s3_transcribe.py` + `dubpipe_workers/asr_worker.py`):**
   - Run `faster-whisper` (`large-v3-turbo`, `compute_type="int8"`, `vad_filter=True`, `word_timestamps=True`) inside `.venvs/asr_nllb` via `worker_runner.py` with automatic CUDA-to-CPU fallback and real VRAM/RAM telemetry.
   - Persist raw word-level ASR output to `work/asr_raw.json`.
   - Group words into natural, **sentence- and breath-bounded utterance segments** (`min_segment_sec` to `max_segment_sec`) in core `.venv`, prioritizing terminal punctuation (`.`, `?`, `!`) and pauses `>= min_silence_ms` so segments are complete thoughts for Stage 5 dubbing adaptation.
   - Compute per-segment acoustic prosody (`rms_dbfs`, `syllables_per_sec`, `f0_median_hz`, `pause_before_ms`, `pause_after_ms`) and attach ASR confidence (`asr_confidence`, `no_speech_prob`) so Stage 5's Gemini Dubbing Director can detect quiet/hushed vs. intense delivery.
   - Support human transcript review via `--stop-after transcribe` and `dubpipe edit-transcript`.
2. **Stage 4 — Complete-Sentence Multi-Candidate Reference Voice Selector (`s4_ref_clip.py`):**
   - Scan `work/vocals_raw.wav` using the transcribed segment timeline to generate up to `candidate_count` (default 5) clean candidate reference clips of `6.0–14.0` seconds each.
   - **Hard PRD-00 Fix (`require_complete_sentences: true`):** Enforce complete-sentence start and end boundaries (never slicing mid-clause like `"...tell her, it's"`), with clean micro-padding up to 80 ms inside adjacent silence so first/last phonemes are never clipped.
   - Score candidates using a deterministic composite rubric (SNR, zero clipping, pitch proximity to global narrator median F0, ASR confidence, lexical diversity, and ideal length).
   - Export candidates as **24 kHz mono PCM16 WAV** normalized strictly to `target_peak_dbfs` (`-3.0 dBFS`) headroom at `work/ref_candidates/cand_01..0N.wav`, copy the winner to `work/voice_ref.wav`, and store its exact verbatim `selected_transcript`.
   - Support manual override via `dubpipe select-ref <job_id> --candidate <1..N>`.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install `faster-whisper`, `ctranslate2`, or `torch` into core `.venv`. All Whisper inference MUST live exclusively in `src/dubpipe_workers/asr_worker.py` executed inside `.venvs/asr_nllb`.
- **DO NOT** implement Stage 5 (`s5_translate.py`, Gemini/NLLB), Stage 6 (`s6_synthesize.py`, TTS), or any translation/TTS providers in this PRD. Those belong to `PRD-04` and `PRD-05`.
- **DO NOT** implement speaker diarization—this pipeline is explicitly scoped to single-narrator reels.
- **DO NOT** allow `VoiceRefCandidate.transcript` to diverge from the exact audio words inside `[start_ms, end_ms]`. Verbatim audio-text alignment is mandatory for flow-matching TTS models like `IndicF5`.
- **DO NOT** export a reference clip hotter than `-3.0 dBFS` peak (hot reference clips induce metallic distortion and clipping in Chatterbox/IndicF5).

---

## 3. Files to Create / Modify (Exact Manifest)

### Create
```text
src/dubpipe_workers/asr_worker.py                # Isolated .venvs/asr_nllb worker for faster-whisper
src/dubpipe/pipeline/utterance_grouper.py        # Pure-Python sentence- & breath-bounded word grouper
src/dubpipe/utils/prosody.py                     # Pure-DSP F0 (librosa.yin), RMS, English syllables, SNR
src/dubpipe/pipeline/s3_transcribe.py            # Stage 3 handler: invokes asr_worker + grouper + prosody
src/dubpipe/pipeline/s4_ref_clip.py              # Stage 4 handler: complete-sentence scoring + 24kHz export
tests/test_utterance_grouper.py                  # Unit tests for sentence/pause/duration splitting
tests/test_prosody_and_ref_selector.py           # Unit tests for F0, SNR, complete-sentence rule & -3 dBFS cap
tests/test_s3_and_s4.py                          # Stage 3 & Stage 4 integration + CLI override tests

```

### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/models/manifest.py`: Add helper `mark_transcript_edited(manifest, segment_id, new_source_text)` and `select_ref_candidate(manifest, candidate_index_1based, job_dir)` (no breaking v2.1 schema changes).
* `src/dubpipe/pipeline/orchestrator.py`: Register `"transcribe"` and `"ref_clip"` in `get_default_stage_handlers()`.
* `src/dubpipe/cli.py`:
* Add `dubpipe edit-transcript <job_id> --seg <id> --text "<corrected English>" [--config ...]`
* Add `dubpipe select-ref <job_id> --candidate <1-based-index> [--config ...]`
* Enhance `dubpipe inspect <job_id>` to display transcribed segments (with low-confidence flags and prosody RMS/F0) plus ranked `voice_ref.candidates`.



---

## 4. Detailed Module & Contract Specifications

### 4.1 `src/dubpipe_workers/asr_worker.py` (Runs Inside `.venvs/asr_nllb`)

Executes via:

```bash
.venvs/asr_nllb/Scripts/python.exe -m dubpipe_workers.asr_worker --request <req.json> --response <res.json>

```

Reuse `dubpipe_workers.telemetry_helper` (from `PRD-02`) for CLI args, atomic JSON I/O, RAM/VRAM tracking, and `is_oom_error()`.

**Input `WorkerRequest.payload`:**

* `vocals_raw_wav`: absolute path to `work/vocals_raw.wav`
* `out_asr_raw_json`: absolute path to `work/asr_raw.json`
* `model`: `"large-v3-turbo"` (from `config.transcription.model`)
* `compute_type`: `"int8"` (from `config.transcription.compute_type`)
* `vad_filter`: `bool` (default `True`)
* `source_lang`: `"en"` (from `manifest.source_lang`)
* `models_dir`: absolute path to `models/faster_whisper` (`download_root`)

**Execution Logic & Fallback Chain:**

1. If `device_preference != "cpu"` and `ctranslate2.get_cuda_device_count() > 0`: try `device="cuda"`, `compute_type=compute_type` first.
2. On CUDA OOM / cuDNN / cuBLAS runtime error: log `fallback_used=True` with `fallback_reason`, release model + `gc.collect()`, and retry on `device="cpu"`, `compute_type="int8"`.
3. Call `model.transcribe(str(vocals_raw_wav), language=source_lang, vad_filter=vad_filter, word_timestamps=True, beam_size=5, condition_on_previous_text=True)`.
4. Materialize all segments into `out_asr_raw_json`:
* `language`, `language_probability`, `duration_sec`
* `raw_segments`: list of `{id, start_ms, end_ms, text, avg_logprob, no_speech_prob, words: [{word, start_ms, end_ms, probability}]}`
* Guard against `end_ms <= start_ms` (clamp `end_ms = start_ms + 20`) or missing words list.


5. Write `WorkerResponse` with `artifacts: {"asr_raw_json": str(out_asr_raw_json)}` and real RAM/VRAM/wall-time telemetry.

### 4.2 `src/dubpipe/pipeline/utterance_grouper.py` (Core `.venv` — Pure Python)

Converts `asr_raw.json` word tokens into clean, sentence-aware `Segment` objects:

* **Inputs:** `raw_segments: list[dict]`, `min_silence_ms: int = 250`, `min_segment_sec: float = 2.0`, `max_segment_sec: float = 8.0`.
* **Deterministic Grouping Rules (in priority order):**
1. Flatten all words chronologically while preserving parent segment `avg_logprob` and `no_speech_prob`.
2. Accumulate words into buffer (`buf_start_ms` to `buf_end_ms`):
* **Sentence boundary split (Highest Preference):** If current word ends with terminal punctuation (`.`, `?`, `!`, or `..."` / `?"` / `!"`) AND buffer duration `>= min_segment_sec * 1000`, close segment cleanly.
* **Hard split on very long pause:** If gap to next word `>= max(600, min_silence_ms * 2)`, ALWAYS close segment (even if shorter than `min_segment_sec`) so multi-second music/suspense breaks are preserved intact.
* **Pause split:** If gap to next word `>= min_silence_ms` AND buffer duration `>= min_segment_sec * 1000` AND (current word ends with clause/sentence punctuation OR buffer duration `>= max_segment_sec * 0.70 * 1000`), close segment. (Avoids splitting mid-clause on tiny 260 ms narrator breaths when a sentence finishes 1 second later!)
* **Max duration ceiling:** If adding the next word would exceed `max_segment_sec * 1000`, split at the best internal boundary in the second half of the buffer (priority: terminal punctuation > largest internal pause `>= 120 ms` > clause punctuation `,`, `;`, `:` > before the overflowing word).


3. **Post-pass micro-segment merge:** If a trailing orphan segment is `< 0.8 s` AND gap to neighbor `< 400 ms` AND merging stays `<= max_segment_sec + 1.5 s`, merge with the adjacent segment.
4. **Segment Metrics:** Assign 1-indexed `id`, normalized `source_text`, mean `asr_confidence`, max `no_speech_prob`, and guarantee strictly non-overlapping monotonic timestamps (`seg[i].end_ms <= seg[i+1].start_ms` and `end_ms > start_ms`).



### 4.3 `src/dubpipe/utils/prosody.py` (Core `.venv` — Zero PyTorch)

* `estimate_english_syllables(text: str) -> int`: deterministic English vowel-group heuristic (min 1 per alphabetic word).
* `estimate_f0_median_hz(mono_audio: np.ndarray, sr: int, fmin: float = 65.0, fmax: float = 400.0) -> float | None`: voiced-frame `librosa.yin` median F0 (`None` if silent or `< 150 ms`).
* `compute_segment_prosody(vocals_mono: np.ndarray, sr: int, segments: list[Segment]) -> tuple[list[Segment], float | None]`:
* Populates `seg.prosody` (`rms_dbfs`, `syllables_per_sec`, `f0_median_hz`, `pause_before_ms`, `pause_after_ms`) and returns `global_f0_hz`.


* `estimate_clip_snr_db(vocals_slice: np.ndarray, bgm_slice: np.ndarray | None, sr: int) -> tuple[float, bool]`:
* Returns `(snr_db, is_clipped)` where `is_clipped = bool(np.max(np.abs(vocals_slice)) >= 0.99)`.



### 4.4 `src/dubpipe/pipeline/s3_transcribe.py`

Signature: `run_transcribe(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify `manifest.artifacts.vocals_raw_wav` exists on disk.
2. Run `asr_worker` via `run_worker(venv_name=config.transcription.venv, worker_module="dubpipe_workers.asr_worker", ...)`.
3. Load `work/asr_raw.json`, run `group_words_into_utterances(...)`, raise `DubPipeError` if zero segments produced.
4. Load `vocals_raw.wav` once into mono `float32`, run `compute_segment_prosody(...)`.
5. Store `manifest.segments` and `manifest.telemetry["transcribe"]`.
6. Warn clearly on any low-confidence segments (`asr_confidence < -0.7` or `no_speech_prob > 0.5`).
7. Return updated `manifest`.

### 4.5 `src/dubpipe/pipeline/s4_ref_clip.py` (Updated v2.1 Complete-Sentence Selector)

Signature: `run_ref_clip(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify `work/vocals_raw.wav` exists and `len(manifest.segments) > 0`.
2. Load `vocals_raw.wav` (and `bgm_sfx.wav` if present) in `float32`. Compute `global_f0_hz` and global median `syllables_per_sec`.
3. **Complete-Sentence Boundary Helpers (PRD-00 Fix):**
* `ends_complete_sentence(text: str) -> bool`: True if `text.strip()` ends with `.`, `?`, `!`, `।` (optionally followed by closing quote `"` / `'`).
* `is_valid_span_start(idx: int, segments: list[Segment]) -> bool`: True if `idx == 0`, OR `ends_complete_sentence(segments[idx - 1].source_text)`, OR `(segments[idx].prosody.pause_before_ms or 0) >= 400`.
* `is_valid_span_end(idx: int, segments: list[Segment]) -> bool`: True if `ends_complete_sentence(segments[idx].source_text)`, OR `(segments[idx].prosody.pause_after_ms or 0) >= 400`, OR `idx == len(segments) - 1`.


4. **Tiered Sliding-Window Candidate Generation:**
* **Tier 1 (Strict — Preferred whenever `config.reference_clip.require_complete_sentences` is `True`):** Contiguous spans `[i..j]` where `is_valid_span_start(i)` AND `is_valid_span_end(j)`, duration in `[target_min_sec, target_max_sec]` (`6.0–14.0 s`), and no internal silence gap `> 1.5 s`.
* **Tier 2 (Duration-Relaxed Complete Sentences):** If Tier 1 finds zero spans, allow complete-sentence spans down to `4.0 s` or up to `16.0 s`.
* **Tier 3 (Pause-Only Fallback):** Only if Tiers 1–2 find zero spans (e.g., an unpunctuated transcript), allow spans bounded by pauses `>= 300 ms` and log an explicit warning. Never silently slice mid-clause when a complete-sentence span exists!
* **Micro-Padding:** Expand slice start/end outward by up to `min(80 ms, available_gap / 2)` so opening/closing consonants are never clipped while guaranteeing zero bleed from adjacent words.


5. **Composite Candidate Scoring (`0.0` to `100.0`):**
* **SNR & Cleanliness (30%):** Higher SNR + headroom; **hard penalty (-40 pts)** if `is_clipped`.
* **Pitch Proximity to Narrator Median F0 (20%):** Filters whispered intros / shouted hooks.
* **ASR Confidence (20%):** Mean `asr_confidence` and low `no_speech_prob` (critical for accurate `ref_text`).
* **Lexical / Phonetic Diversity (15%):** Unique normalized words & unique letters across the span.
* **Ideal Duration & Pacing (15%):** Peak score around `8.0–12.0 s` and normal narrator speaking rate.


6. **Non-Redundant Top-K Selection & Export (`24 kHz` Mono PCM16 at `-3.0 dBFS` Peak):**
* Pick up to `candidate_count` (5) candidates with `<= 70%` time overlap.
* For each candidate `cand_01..0K.wav`:
* Slice mono `float64`, apply 12 ms edge fade-in/out.
* **Strict Headroom Normalization:** Peak-normalize cleanly to `config.reference_clip.target_peak_dbfs` (`-3.0 dBFS` = `0.7079` linear peak; skip gain-up if silent, never exceed `-3.0 dBFS`).
* Resample cleanly to `24000 Hz` via `scipy.signal.resample_poly` and write `PCM_16` WAV atomically.


* Copy `cand_01.wav` to `work/voice_ref.wav`.


7. Populate `manifest.voice_ref` (`selected_path`, exact verbatim `selected_transcript`, `duration_ms`, `provider_voice_id=None`, `candidates`), record `manifest.telemetry["ref_clip"]`, and return `manifest`.

### 4.6 Manual Override Helpers (`manifest.py` & `cli.py`)

* `mark_transcript_edited(manifest, segment_id, new_source_text)`: updates `source_text`, sets `translation`/`tts`/`alignment`/`quality` to `"stale"` on that segment, rolls `translate`/`synthesize`/`align`/`mix_remux` stage statuses to `"stale"`, and marks `ref_clip` `"stale"` if the edited segment falls inside the selected reference window.
* `select_ref_candidate(manifest, candidate_index_1based, job_dir)`: copies selected candidate to `work/voice_ref.wav`, updates `selected_transcript` & `duration_ms`, resets `provider_voice_id = None`, and marks `synthesize`/`align`/`mix_remux` `"stale"`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v`)

1. `tests/test_utterance_grouper.py`:
* Tests sentence-terminal splitting (`.`, `?`, `!`), long-pause splitting (`>= 600 ms`), avoiding premature mid-clause splits on short 260 ms breaths, max-duration ceiling splits, orphan merge, and monotonic non-overlapping timestamps.


2. `tests/test_prosody_and_ref_selector.py`:
* Tests `estimate_english_syllables()`, `estimate_f0_median_hz()` (±5 Hz on synthetic harmonic waves), and `estimate_clip_snr_db()`.
* **PRD-00 Regression Test (Complete-Sentence Rule):** Construct a synthetic 24-second vocal WAV with 3 segments:
* Seg 1 (0–5s): `"In the quiet woods, nobody dared to speak."` (complete sentence)
* Seg 2 (5.3–10.5s): `"She looked up at the shadow and whispered."` (complete sentence)
* Seg 3 (10.7–14.5s): `"Wait, don't tell her, it's"` (mid-clause fragment — intentionally louder/higher SNR!)
* Assert Stage 4 picks `[Seg 1..Seg 2]` (`0–10.5s`, ending on `"whispered."`) and **rejects** any span ending mid-clause on `"it's"`.


* **Headroom Test:** Feed a hot `0.98` peak vocal WAV into Stage 4 -> assert exported `work/voice_ref.wav` is 24 kHz mono and has peak amplitude `<= -2.9 dBFS` (`<= 0.716`).


3. `tests/test_s3_and_s4.py`:
* Tests `run_transcribe()` with monkeypatched `run_worker` writing `asr_raw.json`.
* Tests `dubpipe edit-transcript` and `dubpipe select-ref` via `CliRunner` verifying atomic manifest writes and downstream stale invalidation.



### Real End-to-End Hardware Smoke Test

```bash
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang hi --job-id smoke_prd03 --stop-after ref_clip
.venv/Scripts/dubpipe.exe inspect smoke_prd03

```

Verify:

* `work/voice_ref.wav` is 24 kHz mono, peak `<= -2.9 dBFS`, and `manifest.voice_ref.selected_transcript` ends on a complete sentence (NOT mid-clause).
* `dubpipe resume smoke_prd03 --stop-after ref_clip` skips Stages 1–4 in `< 1 second`.

---

## 6. Verification Gate (Definition of Done)

1. Core `.venv` still has ZERO PyTorch / `faster-whisper` packages.
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 through PRD-03 tests.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. Real-reel smoke test passes on `benchmarks/input/test_reel.mp4` with verified complete-sentence `voice_ref.wav`.
5. `SYSTEM_STATE.md` is updated: `PRD-03` marked `[x] COMPLETED` with exact test count and real Stage 3–4 telemetry.