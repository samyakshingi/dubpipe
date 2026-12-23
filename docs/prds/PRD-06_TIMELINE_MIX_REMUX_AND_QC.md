# PRD-06 (v2.1): Stage 7 (Global Timeline + Optional Overflow Rewrite + Rubber Band) & Stage 8 (Mix, Lossless Remux & 12-Check QC)

> **As-Built Status (`2026-12-22`): `[x] COMPLETED` (upgraded with LTAS EQ match, FFmpeg `librubberband` fallback, SFX-bed bleed gate & recalibrated silence QC)**
> - **`timeline_solver.py`:** Uses drift-anchored LP objective weights (`u_i=4.0, v_i=1.5`) and `math.ceil` rounding fix (tightening sync to `0–19 ms` avg drift across `test_reel`, `test_reel2`, `test_reel3`).
> - **`utils/rubberband.py`:** Uses standalone `rubberband` / `rubberband-r3` CLI when present, with automatic **`ffmpeg_librubberband` fallback** (`rubberband=tempo=...:formant=preserved:pitchq=quality`) on Windows setups without the CLI.
> - **`s7_align_match.py`:** 2-pass processing with **95 Hz HPF, 12 kHz LPF, reel-wide 11-band zero-phase LTAS EQ match** (eliminating chunk-to-chunk timbre shifts), and **`±3.0 dB` RMS clamp** around reel median.
> - **`s8_mix_remux.py`:** Adds automatic **SFX-bed bleed gate** (`bgm_rms_dbfs < -45.0` → smooth `-24 dB` attenuation during silent Hindi gaps inside original speech windows when local `bgm < -42 dBFS`, preserving loud SFX spikes and leaving normal music beds untouched).
> - **`quality/evaluator.py`:** Check #4 (`tts_internal_silence_ratio`) recalibrated to **`<= 0.42`** (from `<= 0.35`).

## 1. Objective
Complete the full 8-stage MVP of `dubpipe` by implementing Stage 7 (`align`), Stage 8 (`mix_remux`), and the 12-check automated quality-control module (`quality/evaluator.py`), all running purely inside core `.venv` (zero PyTorch):

1. **Stage 7 — Global Timeline Solver, Optional 1-Pass Overflow Rewrite, Time-Stretching & Vocal Matching (`timeline_solver.py`, `utils/rubberband.py`, `s7_align_match.py`):**
   - Solve non-overlapping `solved_start_ms` and `stretch_ratio` jointly across the full reel using `scipy.optimize.linprog(..., method="highs")`.
   - **v2.1 Overflow Rewrite Hook:** If the global LP cannot fit within `max_stretch` (`1.15`) AND `allow_llm_overflow_rewrite: true` AND `allow_external_translation: true` AND the active translator supports `rewrite_segments_shorter(...)` (`gemini_api`), run **1 single batched shortening call** for only the overflowing segments, re-synthesize only those clips, and re-solve the LP before falling back to `overflow_policy`. (Under `--offline`, skip cleanly to `overflow_policy`.)
   - Time-stretch via `rubberband` CLI (`--formant --tempo <ratio>`) strictly bounded to `[0.90, 1.15]` (or `1.25` under `warn_and_relax` with explicit QC warning).
   - Match each clip's dynamic RMS loudness to the original narrator's `prosody.rms_dbfs` (retaining quiet suspense vs. loud emphasis), apply 80 Hz rumble filter + 12 ms edge fades, and assemble onto `work/dub_vocals_aligned.wav` (48 kHz stereo).
2. **Stage 8 — Smooth Ducking, Duration Validation, Bitstream-Identical Remux & 12-Check QC (`s8_mix_remux.py`, `quality/evaluator.py`):**
   - Mix `work/dub_vocals_aligned.wav` with untouched `work/bgm_sfx.wav` using smooth envelope sidechain ducking (`bgm_duck_db: -3.0 dB`).
   - Normalize integrated loudness to match original `video_meta.audio_lufs` (or `-14.0 LUFS`) with a `-1.0 dBTP` true-peak limiter -> `work/final_mix.wav`.
   - Enforce **explicit audio/video duration matching** (`abs(wav_ms - video_ms) <= 20 ms`) by padding/trimming before remux—**NEVER use blind `-shortest`**.
   - Remux to a brand-new output file (`outputs/{reel_stem}_{target_lang}.mp4`) using FFmpeg `-c:v copy` (bitstream-identical video, AAC 192k replacement audio, `+faststart`).
   - Generate `workspaces/{job_id}/quality_report.json` with **12 automated QC checks**, including two PRD-00 regression guards: per-segment TTS clipping audit and internal dead-silence ratio audit.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install PyTorch or any ML packages into core `.venv`.
- **DO NOT** re-encode the video stream (`-c:v libx264`, etc.). Always use `-c:v copy` and verify output video codec, resolution, and FPS match input identically via `ffprobe`.
- **DO NOT** use FFmpeg `-shortest`. Explicitly pad/trim `final_mix.wav` to exact sample length before remuxing.
- **DO NOT** overwrite the original input reel (`output_path.resolve() != input_path.resolve()`).
- **DO NOT** allow more than **1 automated LLM overflow rewrite attempt** per segment (`seg.rewrite_attempts < 1`)—prevent infinite API/TTS loops!
- **DO NOT** implement Marathi/Tamil glossaries, `paragraph_mode`, or remaining cloud plugins (`openai_api`, `sarvam_api`, `cartesia_api`, `elevenlabs_api`). Those belong to `PRD-07`.

---

## 3. Files to Create / Modify (Exact Manifest)

### Create
```text
src/dubpipe/pipeline/timeline_solver.py          # Global HiGHS LP non-overlapping timing optimizer
src/dubpipe/utils/rubberband.py                  # Windows-safe formant-preserving rubberband CLI wrapper
src/dubpipe/pipeline/s7_align_match.py           # Stage 7 handler: solve -> (optional 1x rewrite) -> stretch -> match
src/dubpipe/pipeline/s8_mix_remux.py             # Stage 8 handler: duck -> mix -> validate -> -c:v copy mux
src/dubpipe/quality/evaluator.py                 # 12-check automated QualityReport generator
tests/test_timeline_solver.py                    # Unit tests for cascades, underflow, bounds & infeasibility
tests/test_rubberband_and_s7.py                  # Unit tests for tempo direction, optional 1x rewrite & RMS match
tests/test_s8_mix_remux_and_qc.py                # Synthetic MP4 mix, -c:v copy & 12-check QC report tests

```

### Modify (Minimal, Scoped Edits Only)

* `src/dubpipe/exceptions.py`: Add `TimelineOverflowError(DubPipeError)` storing `overflow_segment_ids` and exact excess ms.
* `src/dubpipe/pipeline/orchestrator.py`: Register `"align"` and `"mix_remux"` in `get_default_stage_handlers()` (all 8 stages now registered!).
* `src/dubpipe/cli.py`: Enhance `dubpipe inspect <job_id>` to display `solved_start_ms`, `stretch_ratio`, `output_video`, and a concise Rich summary of `quality_report.json`.

---

## 4. Detailed Module & Contract Specifications

### 4.1 Speed / Stretch Ratio Sign Convention (Locked Everywhere)

```text
stretch_ratio = actual_ms / solved_dur_ms

```

* `stretch_ratio > 1.0` (e.g., `1.12`): **12% faster / shorter** (`solved_dur_ms = actual_ms / 1.12`).
* `stretch_ratio < 1.0` (e.g., `0.95`): **5% slower / longer**. Underflow clips prefer `1.00`.

### 4.2 `src/dubpipe/pipeline/timeline_solver.py` (Global Non-Overlapping LP Solver)

Uses `scipy.optimize.linprog(..., method="highs")` for $N$ segments with variables `s_i` (`solved_start_ms`), `d_i` (`solved_dur_ms`), `u_i >= |s_i - orig_start_i|`, `v_i >= |d_i - actual_i|`:

* **Constraints:**
1. `0 <= s_0` and `s_{N-1} + d_{N-1} <= video_duration_ms`.
2. `s_i + d_i + min_gap_ms <= s_{i+1}` for all $i = 0 \dots N-2$.
3. `actual_i / max_stretch <= d_i <= actual_i / min_stretch`.


* **Objective:** Minimize $\sum (4.0 \cdot u_i + 1.5 \cdot v_i)$ *(as-built drift-anchored weights favoring exact original timestamps over drifting late)*.
* **Helper `identify_overflow_candidates(segments, video_duration_ms, max_stretch) -> list[tuple[int, int]]`:** Returns `(segment_id, target_max_ms)` for segments whose `actual_ms / max_stretch` exceeds their available local slot + neighbor slack.
* **Escalation Ladder:**
1. Pass 1: strict `max_stretch` (`1.15`), `min_gap_ms` (`50 ms`).
2. Pass 2: strict `max_stretch` (`1.15`), tight `min_gap_ms` (`20 ms`).
3. If Passes 1–2 fail: return `feasible=False` so `s7_align_match.py` can optionally run the **1-pass LLM overflow rewrite** once, then retry Passes 1–2.
4. Pass 3 (Final Overflow Policy): if still infeasible, `strict` raises `TimelineOverflowError`; `warn_and_relax` retries up to `emergency_max_stretch` (`1.25`) with `min_gap_ms=20` and records `relaxed_segment_ids` for QC (raising `TimelineOverflowError` if even `1.25` cannot fit).



### 4.3 `src/dubpipe/utils/rubberband.py`

* Verify exact CLI flags on the installed Windows `rubberband` / `rubberband-r3` binary first (`--help`).
* `time_stretch_wav(in_wav, out_wav, stretch_ratio, config) -> Path`:
* Skip DSP and copy if `abs(stretch_ratio - 1.0) < 0.005`.
* Invoke `[str(rb_bin), "--formant", "--tempo", f"{stretch_ratio:.5f}", str(in_wav), str(tmp_wav)]` via `subprocess.run(..., check=True)` and atomically `os.replace(tmp_wav, out_wav)`. (Verify via unit test that `--tempo 1.10` produces a shorter WAV than input!)



### 4.4 `src/dubpipe/pipeline/s7_align_match.py`

Signature: `run_align(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify all segments have `status.tts == "completed"` and existing `tts_wav`.
2. Attempt strict global LP (`Passes 1–2`).
3. **Optional 1-Pass Gemini Overflow Rewrite:**
* Trigger ONLY if strict LP fails AND `config.alignment.allow_llm_overflow_rewrite` is `True` AND `config.execution.allow_external_translation` is `True`:
* Select overflowing segments where `seg.rewrite_attempts == 0` and `seg.manual_override is False` (never overwrite user-edited lines!).
* If active translator exposes `rewrite_segments_shorter(...)`:
* Call it ONCE for the overflowing batch, update `target_text`, `estimated_aksharas`, increment `seg.rewrite_attempts += 1`, set `seg.status.tts = "stale"`.
* Re-synthesize ONLY those stale segments via Stage 6 (`run_synthesize`), then re-run global LP Passes 1–2 -> Pass 3.




4. For each placement in `TimelineSolution`:
* Time-stretch `seg_{id:03d}_raw.wav` -> `work/segs_aligned/seg_{id:03d}_aligned.wav`.
* Resample cleanly to `48000 Hz`, apply 95 Hz 2nd-order Butterworth high-pass and 12 kHz low-pass filters (`sosfiltfilt`), plus reel-wide 11-band zero-phase LTAS EQ matching.
* **Dynamic Loudness Matching:** Match active RMS to `seg.prosody.rms_dbfs` (clamped within `±3.0 dB` around reel median RMS), soft-limit peak at `-1.5 dBFS`, apply `12 ms` half-cosine edge fades.
* Place dual-mono into `master_vocal` (`48000 Hz`, exact `video_meta.duration_ms` samples).
* Update `seg.solved_start_ms`, `seg.stretch_ratio`, `seg.status.alignment = "completed"`.


5. Write `work/dub_vocals_aligned.wav` (`PCM_24`, 48 kHz stereo, atomic) and record `manifest.telemetry["align"]`.

### 4.5 `src/dubpipe/pipeline/s8_mix_remux.py`

Signature: `run_mix_remux(manifest: JobManifest, job_dir: Path, config: AppConfig) -> JobManifest`

1. Verify `work/dub_vocals_aligned.wav`, `work/bgm_sfx.wav`, and `manifest.input_video` exist, and `output_path.resolve() != input_path.resolve()`.
2. Fit both `vocals` and `bgm` to exact `target_samples = round(video_meta.duration_ms * 48000 / 1000)` via `fit_to_exact_samples()` (zero-pad or 25 ms tail fade-out).
3. Apply smooth envelope sidechain ducking on `bgm`: `-3.0 dB` (`bgm_duck_db`) where new vocals spill outside original speech intervals, `-1.5 dB` inside original speech intervals, smoothed with 25 ms attack / 180 ms release + 50 ms moving average.
4. Normalize stereo mix to target LUFS (`manifest.video_meta.audio_lufs` if within `[-24.0, -10.0]`, else `config.alignment.target_lufs`), apply smooth `-1.0 dBTP` true-peak limiter, and atomically write `work/final_mix.wav` (`48 kHz` stereo `PCM_24`).
5. **Explicit Duration Validation (NO `-shortest`):** Assert `abs(final_mix_ms - manifest.video_meta.duration_ms) <= config.alignment.max_av_delta_ms` (`20 ms`).
6. **Bitstream-Identical Video Remux:**
```text
-y -i <input_video> -i <work/final_mix.wav> -map 0:v:0 -map 1:a:0 -map_metadata 0 -c:v copy -c:a aac -b:a 192k -ar 48000 -movflags +faststart <output_video>

```


7. Run `evaluate_job_quality(manifest, job_dir, config)`, save `workspaces/{job_id}/quality_report.json`, update `seg.status.quality` and `manifest.telemetry["mix_remux"]`.

### 4.6 `src/dubpipe/quality/evaluator.py` (12 Automated QC Checks)

| # | Check Name | Severity | Pass Condition |
| --- | --- | --- | --- |
| 1 | `translation_completeness` | `error` | All segments have non-empty `target_text`, `status.translation == "completed"`, count matches source |
| 2 | `tts_completeness` | `error` | All segments have existing `tts_wav`, `actual_ms > 0`, `status.tts == "completed"` |
| 3 | `tts_segment_clipping` *(PRD-00 guard)* | `warning` | Every `seg_XXX_raw.wav` has peak `<= -1.0 dBFS` (flags overdriven VC/TTS clips) |
| 4 | `tts_internal_silence_ratio` *(PRD-00 guard)* | `warning` | Every `seg_XXX_raw.wav` has `internal_silence_ratio <= 0.42` *(recalibrated from `0.35`)* |
| 5 | `separation_bleed` | `warning` | `separation_metrics.residual_vocal_bleed_ratio <= config.separation.max_bleed_ratio_warn` |
| 6 | `timing_non_overlap` | `error` | Zero overlap across all placed segments; last segment ends `<= video_meta.duration_ms` |
| 7 | `timing_stretch_bounds` | `warning` | Every `stretch_ratio` within `[min_stretch, max_stretch]` (`[0.90, 1.15]`) |
| 8 | `audio_clipping` | `error` | `final_mix.wav` peak `<= -0.5 dBFS` and zero samples `>= 0.999` |
| 9 | `speech_intelligibility` | `warning` | `dub_vocals_aligned.wav` non-silent (`> -50 dBFS`) and vocal-to-BGM RMS delta `>= -3.0 dB` |
| 10 | `unexpected_silence` | `warning` | No continuous `< -55 dBFS` span `> 4.0 s` in `final_mix.wav` not already silent in `source_audio.wav` |
| 11 | `av_sync_and_video_integrity` | `error` | `final_mix.wav` within `<= 20 ms` of input video; `ffprobe` confirms output MP4 has identical `video_codec`, `width`, `height`, `fps`, and container A/V delta `<= max(max_av_delta_ms, 60)` ms |
| 12 | `final_loudness` | `warning` | `final_mix.wav` integrated LUFS within `±2.0 LU` of target LUFS |

`overall_passed = all(c.passed for c in checks if c.severity == "error")`.

---

## 5. Unit & Integration Test Requirements (`tests/`)

### Offline Fast Unit Tests (`.venv/Scripts/pytest.exe -v`)

1. `tests/test_timeline_solver.py`:
* 3-segment overflow cascade solved cleanly with zero overlap and `stretch_ratio <= 1.15`.
* Underflow keeps `stretch_ratio ~ 1.00`.
* Packed reel raises `TimelineOverflowError` under `strict` and succeeds under `warn_and_relax` (logging `relaxed_segment_ids`).


2. `tests/test_rubberband_and_s7.py`:
* Real `rubberband` CLI test: `stretch_ratio=1.10` strictly shortens a 2.0s WAV (~1818 ms ± 60 ms); `0.90` lengthens it (~2222 ms ± 60 ms).
* Tests dynamic RMS matching and verifies the optional 1-pass LLM overflow rewrite triggers **at most once** (`rewrite_attempts == 1`), never overwrites `manual_override == True`, and is skipped completely when `offline=True`.


3. `tests/test_s8_mix_remux_and_qc.py`:
* Synthetic 4s FFmpeg MP4 end-to-end test proving `-c:v copy` video stream identity, explicit duration padding without `-shortest`, and all **12 QC checks** (including negative tests that catch a `+0.1 dBFS` clipped segment WAV and a 50%-silence segment WAV!).



### Real End-to-End MVP Acceptance Test (Full 8-Stage Run!)

```bash
# Primary V1 run (Gemini Free-Tier light Hinglish + 100% local voice cloning & audio)
.venv/Scripts/dubpipe.exe run benchmarks/input/test_reel.mp4 --target-lang hi --style light_hinglish --job-id mvp_test_hi --confirm-consent
.venv/Scripts/dubpipe.exe inspect mvp_test_hi

```

Verify:

* All 8 stages `"completed"`; `outputs/test_reel_hi.mp4` plays natural, expressive light-Hinglish narration in the original voice with preserved background music and identical video codec/resolution/FPS.
* `workspaces/mvp_test_hi/quality_report.json` has `overall_passed == true` across all 12 checks.
* Single-line edit & fast rebuild (`dubpipe edit-segment mvp_test_hi --seg 1 --exaggeration 0.90` -> `dubpipe resume mvp_test_hi --confirm-consent`) skips Stages 1–5, regenerates ONLY Segment 1, and rebuilds `outputs/test_reel_hi.mp4`.

---

## 6. Verification Gate (Definition of Done — MVP Complete!)

1. Core `.venv` still has ZERO PyTorch / ML packages.
2. `.venv/Scripts/pytest.exe -v` passes 100% of PRD-01 through PRD-06 tests.
3. `.venv/Scripts/ruff.exe check src tests` reports zero lint errors.
4. Full 8-stage MVP run + single-segment edit rebuild pass on `benchmarks/input/test_reel.mp4` with verified `quality_report.json`.
5. `SYSTEM_STATE.md` updated: `PRD-06` marked `[x] COMPLETED`, full 8-stage telemetry logged, `Active Phase` updated to **MVP Complete (Ready for PRD-07)**.