# PRD-02: Stage 1 (Ingest & Probe) and Stage 2 (Vocal Separation + Bleed Audit)

> **As-Built Status (`2026-12-22`): `[x] COMPLETED`**
> - Verified across `test_reel.MP4` (`bleed=0.0125`, `bgm_rms=-37.94 dBFS`), `test_reel2.MP4` (`bleed=0.0603`, `bgm_rms=-54.15 dBFS`), and `test_reel3.MP4` (`bleed=0.0`, `bgm_rms=-19.08 dBFS`) using `model_bs_roformer_ep_317_sdr_12.9755.ckpt`.
> - **Stage 8 interaction note:** `work/bgm_sfx.wav` itself remains untouched on disk; however, Stage 8 (`s8_mix_remux.py`) now enables an automatic `-24 dB` SFX-bed bleed gate at mix time strictly when `bgm_rms_dbfs < -45.0` (ultra-quiet SFX-only beds) so faint residual source-language whispers are muted while loud SFX spikes (`>= -42 dBFS`) and normal music beds stay untouched.

## 1. Objective
Implement the first two production pipeline stages in `dubpipe` and wire them into `PipelineOrchestrator` so `dubpipe run <reel.mp4> --stop-after separate` works end-to-end completely offline:
1. **Stage 1 — Ingest, Probe & Demux (`s1_ingest.py`):** Probe the input reel via `ffprobe`, validate that video and non-silent audio streams exist, extract lossless 48 kHz stereo PCM24 WAV (`work/source_audio.wav`) with zero video decoding (`-vn`), and measure source loudness (`audio_lufs`) and true peak.
2. **Stage 2 — Isolated Vocal Separation & Bleed Audit (`s2_separate.py` + `dubpipe_workers/separate_worker.py`):** Run `audio-separator` inside `.venvs/sep` via `worker_runner.py`, default to `model_bs_roformer_ep_317_sdr_12.9755.ckpt` (or whatever winning separation model was logged in `SYSTEM_STATE.md` during `PRD-00`), gracefully fall back on CUDA OOM to `htdemucs` / CPU with explicit telemetry logging, normalize outputs cleanly to `work/vocals_raw.wav` and `work/bgm_sfx.wav`, and run a pure-DSP separation quality & bleed audit in core `.venv`.
3. **Wire Stage Handlers:** Register `"ingest"` and `"separate"` as built-in default handlers in `PipelineOrchestrator` so `dubpipe run` and `dubpipe resume` execute Stages 1–2 seamlessly while keeping Stages 3–8 cleanly unregistered until `PRD-03`–`PRD-06`.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install PyTorch, ONNX Runtime, or `audio-separator` into core `.venv`. All neural separation code MUST live exclusively inside `src/dubpipe_workers/separate_worker.py` and run via `.venvs/sep`.
- **DO NOT** decode, re-encode, or modify the input video file. Stage 1 reads it strictly as read-only (`-vn`).
- **DO NOT** apply aggressive de-reverb, noise-gating, or spectral subtraction to `bgm_sfx.wav`. Preserve the separated instrumental stem untouched as the primary background source (per architectural review).
- **DO NOT** implement Stage 3 (`s3_transcribe.py`), Stage 4 (`s4_ref_clip.py`), or any ASR/translation/TTS workers in this PRD.
- **DO NOT** fake separated stems in production code if `audio-separator` fails. Errors must surface via `WorkerExecutionError`.
- **Prerequisite Check:** Read `SYSTEM_STATE.md` first. If `PRD-00` recorded a different best separation checkpoint or device constraint (e.g., `htdemucs` required on 4 GB VRAM), respect `configs/default.yaml` and log any default update in `SYSTEM_STATE.md`.

---

## 3. Files to Create / Modify (Exact Manifest)

### Create
```text
src/dubpipe/utils/audio.py                       # Pure NumPy/SciPy/pyloudnorm/soundfile DSP helpers
src/dubpipe/pipeline/s1_ingest.py                # Stage 1 handler: probe, validate, demux, LUFS
src/dubpipe/pipeline/s2_separate.py              # Stage 2 handler: invokes separate_worker + bleed audit
src/dubpipe_workers/telemetry_helper.py          # Lightweight stdlib+psutil(+optional torch) worker helper
src/dubpipe_workers/separate_worker.py           # Isolated .venvs/sep worker for audio-separator
tests/test_audio_utils.py                        # Unit tests for LUFS, silence validation, bleed metrics
tests/test_s1_ingest.py                          # Stage 1 tests using generated synthetic FFmpeg MP4 fixture
tests/test_s2_separate.py                        # Stage 2 orchestrator/contract + OOM-fallback logic tests

```

### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/models/manifest.py`: Add optional `SeparationMetrics` Pydantic model and `separation_metrics: SeparationMetrics | None = None` field to `JobManifest` (backward-compatible v2.0 extension).
* `src/dubpipe/pipeline/orchestrator.py`: Register `"ingest"` and `"separate"` in default stage handler map (`get_default_stage_handlers()`).
* `src/dubpipe/cli.py`: Ensure `dubpipe inspect <job_id>` displays `video_meta` and `separation_metrics` when populated.

---

## 4. Detailed Module & Contract Specifications

### 4.1 `src/dubpipe/models/manifest.py` (Addition)

Add `SeparationMetrics`:

```python
class SeparationMetrics(BaseModel):
    model_used: str
    source_duration_ms: int
    vocals_duration_ms: int
    bgm_duration_ms: int
    max_duration_drift_ms: int
    vocals_rms_dbfs: float
    bgm_rms_dbfs: float
    vocal_to_bgm_ratio_db: float
    residual_vocal_bleed_ratio: float   # 0.0 to 1.0 estimated speech-band leakage into bgm_sfx
    bleed_warning: bool
    warning_message: str | None = None

```

Add `separation_metrics: SeparationMetrics | None = None` to `JobManifest`.

### 4.2 `src/dubpipe/utils/audio.py` (Core `.venv` — Zero PyTorch)

Reusable DSP helpers built strictly on `numpy`, `scipy`, `soundfile`, and `pyloudnorm`:

* `measure_wav_stats(wav_path: Path) -> dict[str, Any]`:
* Reads audio with `soundfile.read(wav_path, dtype="float64", always_2d=True)`.
* Computes `duration_ms` (`round(frames / sr * 1000)`), `sample_rate`, `channels`, `rms_dbfs` (clamped at `-120.0` for digital silence), `peak_dbfs`, and `integrated_lufs` via `pyloudnorm.Meter(sr).integrated_loudness(data)` (if clip is too short for BS.1770 block size of 400 ms, gracefully set `integrated_lufs = None`).


* `assert_non_silent_audio(stats: dict[str, Any], min_rms_dbfs: float = -65.0) -> None`:
* Raises `DubPipeError` if `duration_ms <= 0` or `rms_dbfs < min_rms_dbfs` (catches muted reels early in Stage 1).


* `compute_separation_metrics(source_wav: Path, vocals_wav: Path, bgm_wav: Path, model_used: str, max_bleed_ratio_warn: float) -> SeparationMetrics`:
* Validates sample rate and computes `max_duration_drift_ms = max(abs(src - voc), abs(src - bgm))`.
* Computes `vocals_rms_dbfs`, `bgm_rms_dbfs`, and `vocal_to_bgm_ratio_db = round(vocals_rms_dbfs - bgm_rms_dbfs, 2)`.
* **Deterministic Speech-Band Bleed Heuristic (`residual_vocal_bleed_ratio`):**
1. Downmix `vocals_wav` and `bgm_wav` to mono, align to `min_len`.
2. Apply a 4th-order Butterworth bandpass filter (`scipy.signal.butter`) for human speech fundamentals/formants (**300 Hz – 3400 Hz**).
3. Compute short-time frame RMS envelopes (50 ms frames, 25 ms hop) for filtered vocals (`V`) and filtered BGM (`B`).
4. Identify active vocal frames (`V > percentile(V, 60)` and `V > 1e-4`).
5. Compute non-negative Pearson correlation (`max(0.0, corr(V_active, B_active))`) weighted by speech-band energy ratio in `bgm_wav`, clamped to `[0.0, 1.0]`. (Handles silent BGM or silent vocals cleanly without `NaN`.)


* Sets `bleed_warning = (residual_vocal_bleed_ratio > max_bleed_ratio_warn) or (max_duration_drift_ms > 50)` with a descriptive `warning_message`.



### 4.3 `src/dubpipe/pipeline/s1_ingest.py`

Signature: `run_ingest(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Validate `input_path = Path(manifest.input_video)` exists and is a readable file.
2. Call `run_ffprobe_json(input_path, config)`.
3. Parse streams explicitly:
* Locate first `codec_type == "video"` stream -> extract `video_codec`, `width`, `height`, `fps` (safely parse rational `avg_frame_rate` / `r_frame_rate` like `"30000/1001"` without `eval()`), and `duration_ms` (from stream duration or container `format.duration`).
* Locate first `codec_type == "audio"` stream -> if missing, raise `DubPipeError("Input reel has no audio stream")`. Extract `audio_codec`, `audio_sample_rate`, `audio_channels`.


4. Create `work_dir = job_dir / "work"` and extract uncompressed master WAV via `run_ffmpeg`:
```text
-y -i <input_video> -vn -acodec pcm_s24le -ar 48000 -ac 2 <work_dir/source_audio.wav>

```


5. Measure `source_audio.wav` with `measure_wav_stats()` and call `assert_non_silent_audio()`.
6. Populate:
* `manifest.video_meta` (including `audio_lufs` from `source_audio.wav`)
* `manifest.artifacts.source_audio_wav = "work/source_audio.wav"`
* `manifest.telemetry["ingest"] = StageTelemetry(stage="ingest", venv="core", model_id=None, device_used="cpu", elapsed_sec=..., timestamp_utc=...)`


7. Return updated `manifest`.

### 4.4 `src/dubpipe_workers/telemetry_helper.py`

A standalone helper (imports ONLY Python stdlib + `psutil` + lazy `torch` inside `try/except`) so every ML worker in PRDs 02–05 can share identical telemetry and JSON I/O without importing `dubpipe` core packages into `.venvs/*`:

* `parse_worker_args() -> tuple[Path, Path]` (`--request`, `--response`)
* `read_request(req_path: Path) -> dict[str, Any]`
* `write_response(res_path: Path, payload: dict[str, Any]) -> None` (atomic write via `.tmp` + `os.replace`)
* `get_peak_ram_mb() -> float` (uses `psutil.Process().memory_info()`, preferring `peak_wset` on Windows when available)
* `reset_cuda_peak() -> None` and `get_peak_vram_mb() -> float | None`
* `is_oom_error(exc: BaseException) -> bool`: detects `torch.cuda.OutOfMemoryError`, `"out of memory"`, `"CUDA error"`, or ONNX `BFCArena` / `Failed to allocate memory` errors.

### 4.5 `src/dubpipe_workers/separate_worker.py` (Runs Inside `.venvs/sep`)

Executes via:

```bash
.venvs/sep/Scripts/python.exe -m dubpipe_workers.separate_worker --request <req.json> --response <res.json>

```

**Input `WorkerRequest.payload`:**

* `source_audio_wav`: absolute path to `work/source_audio.wav`
* `out_vocals_wav`: absolute path to `work/vocals_raw.wav`
* `out_bgm_wav`: absolute path to `work/bgm_sfx.wav`
* `temp_dir`: absolute path to `work/sep_tmp`
* `model`: checkpoint filename (e.g., `model_bs_roformer_ep_317_sdr_12.9755.ckpt`)
* `fallback_model`: checkpoint filename (e.g., `htdemucs`)
* `models_dir`: absolute path to shared model cache (`models/audio_separator`) so weights are downloaded only once across all jobs
* `fp16`: bool

**Execution Logic & Fallback Chain:**

1. Inspect `audio_separator.separator.Separator` constructor signature defensively (different minor releases vary slightly on `use_autocast` vs `mdxc_params` / `demucs_params`; check verified signature in `.venvs/sep` before coding!).
2. Build an ordered attempt plan respecting `device_preference`:
* If `device_preference != "cpu"` and CUDA is available:
* Attempt 1: `(model, device="cuda")`
* Attempt 2 (on OOM/CUDA failure): `(fallback_model, device="cuda")`
* Attempt 3 (on OOM/CUDA failure): `(fallback_model, device="cpu")`


* If `device_preference == "cpu"` or CUDA unavailable:
* Attempt 1: `(model, device="cpu")`
* Attempt 2 (on failure): `(fallback_model, device="cpu")`




3. Between failed attempts, delete `Separator` reference, call `gc.collect()` and `torch.cuda.empty_cache()`, and record `fallback_used = True` + exact `fallback_reason`.
4. **Deterministic Stem Mapping (Anti-Hallucination Guard):**
* `Separator.separate()` returns a list of output filenames in `temp_dir`.
* Identify the vocal stem by case-insensitive substring match (`"(vocals)"` or `"vocals"` excluding `"no_vocals"` / `"no vocals"` / `"instrumental"`).
* Identify the background stem by case-insensitive substring match (`"(instrumental)"`, `"no_vocals"`, `"no vocals"`, or `"other"`).
* If `htdemucs` outputs 4 stems (`vocals`, `drums`, `bass`, `other`) instead of 2 stems, mix `drums + bass + other` cleanly in `float64` (checking clip headroom) to construct `out_bgm_wav` — or pass `output_single_stem` / 2-stem option if supported, verifying exact behavior in `.venvs/sep`!
* Write final `out_vocals_wav` and `out_bgm_wav` as **48 kHz stereo `PCM_24` WAV** (resampling cleanly if a model outputs 44.1 kHz, e.g., `htdemucs`, so Stage 2 outputs always match `source_audio.wav` sample rate!).
* Clean up `temp_dir` after verifying both output WAV files exist and are non-empty.


5. Write `WorkerResponse` JSON with real `device_used`, `fallback_used`, `fallback_reason`, `peak_vram_mb`, `peak_ram_mb`, `elapsed_sec`, `artifacts: {"vocals_raw_wav": ..., "bgm_sfx_wav": ...}`, and `payload: {"model_used": ...}`.

### 4.6 `src/dubpipe/pipeline/s2_separate.py`

Signature: `run_separate(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify `manifest.artifacts.source_audio_wav` exists on disk.
2. Construct `WorkerRequest` pointing to `work/source_audio.wav`, target paths `work/vocals_raw.wav` and `work/bgm_sfx.wav`, and shared `models/audio_separator` cache dir.
3. Execute `run_worker(venv_name=config.separation.venv, worker_module="dubpipe_workers.separate_worker", request=req, config=config)`.
4. Verify `work/vocals_raw.wav` and `work/bgm_sfx.wav` exist on disk.
5. Run `compute_separation_metrics(...)` from `utils/audio.py` against `source_audio.wav`, `vocals_raw.wav`, and `bgm_sfx.wav`.
6. Update `manifest`:
* `manifest.artifacts.vocals_raw_wav = "work/vocals_raw.wav"`
* `manifest.artifacts.bgm_sfx_wav = "work/bgm_sfx.wav"`
* `manifest.separation_metrics = metrics`
* `manifest.telemetry["separate"] = StageTelemetry(...)`


7. If `metrics.bleed_warning` is `True`, log a clear warning (do NOT crash the job; Stage 8 QC will also surface it).
8. Return updated `manifest`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v`)

1. `tests/test_audio_utils.py`:
* Synthetic sine wave (speech band 800 Hz) + low-frequency tone (100 Hz) WAVs generated via `numpy`/`soundfile` in `tmp_path`:
* Verify `measure_wav_stats()` returns exact duration, sample rate, channels, RMS, and valid LUFS.
* Verify `assert_non_silent_audio()` rejects an all-zero WAV with `DubPipeError`.
* Verify `compute_separation_metrics()` gives a **low bleed ratio (`< 0.10`)** on cleanly separated orthogonal signals and a **high bleed ratio (`> 0.50`, `bleed_warning=True`)** when vocals are leaked into the BGM stem.




2. `tests/test_s1_ingest.py`:
* Generate a tiny 2-second synthetic MP4 (color video + 440 Hz tone audio) in `tmp_path` using real `ffmpeg` CLI.
* Run `run_ingest()` -> verify `video_meta` fields (`duration_ms` ~2000, `width`, `height`, `fps`, `audio_lufs`), `work/source_audio.wav` is 48 kHz stereo PCM24, and source MP4 hash/mtime is completely untouched.
* Also generate a video-only MP4 (no audio stream) -> verify `run_ingest()` raises `DubPipeError`.


3. `tests/test_s2_separate.py`:
* Test `s2_separate.py` end-to-end by monkeypatching `run_worker` (or passing a test worker) that writes clean synthetic `vocals_raw.wav` and `bgm_sfx.wav` -> verify `manifest.artifacts`, `manifest.separation_metrics`, and `manifest.telemetry["separate"]` populate accurately.
* Test `separate_worker.py` pure helper functions (stem filename classification for RoFormer 2-stem and Demucs 4-stem outputs, `is_oom_error` detection, and fallback attempt ordering).



### Real End-to-End Hardware Smoke Test (Executed Against Real Reel)

Run against `benchmarks/input/test_reel.mp4` (if present):

```bash
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang hi --job-id smoke_prd02 --stop-after separate
.venv/Scripts/dubpipe.exe inspect smoke_prd02

```

Verify:

* `workspaces/smoke_prd02/manifest.json` has `stage_status.ingest == "completed"`, `stage_status.separate == "completed"`, `stage_status.transcribe == "pending"`.
* `workspaces/smoke_prd02/work/source_audio.wav`, `vocals_raw.wav`, and `bgm_sfx.wav` all exist at 48 kHz stereo with duration drift `<= 50 ms`.
* `telemetry.separate` logs real `device_used`, `peak_vram_mb`, `peak_ram_mb`, and `elapsed_sec`.
* Running `.venv/Scripts/dubpipe.exe resume smoke_prd02 --stop-after separate` completes in `< 1 second` without re-running Stages 1 or 2 (proving resumability).

---

## 6. Verification Gate (Definition of Done)

PRD-02 is complete ONLY when ALL of the following pass:

1. Core `.venv` still has ZERO PyTorch packages (`python -c "import torch"` fails with `ModuleNotFoundError`).
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 and PRD-02 tests.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. Real hardware smoke test (`dubpipe run ... --stop-after separate` + `dubpipe resume ... --stop-after separate`) succeeds on `benchmarks/input/test_reel.mp4` and produces valid `separation_metrics` and `telemetry.separate` in `manifest.json`.
5. `SYSTEM_STATE.md` is updated: `PRD-02` marked `[x] COMPLETED` with exact test count, real Stage 1 & Stage 2 telemetry, and `Next PRD to Execute` updated to `docs/prds/PRD-03_ASR_PROSODY_AND_REF_SELECTOR.md`.

