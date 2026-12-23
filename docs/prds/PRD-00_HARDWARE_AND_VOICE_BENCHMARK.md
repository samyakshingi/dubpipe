# PRD-00: Phase 0 — Single-Reel Hardware & Local Voice-Cloning Benchmark

> **As-Built Status (`2026-12-22`): `[x] COMPLETED` (superseded by v2 re-run findings)**
> - **Machine audited:** Windows 11, RTX 3050 Laptop GPU (4 GB VRAM), 15.69 GB RAM, Python `3.11.2`.
> - **Local fallback winner:** `indic_parler_local` (`ai4bharat/indic-parler-tts`, `bfloat16` with dynamic acting prompts — **without** `ChatterboxVC`). `IndicF5` and `ChatterboxVC` were retired after listening review (dead-air stalls, clipping, metallic timbre).
> - **Cloud expressiveness findings:** `gemini-2.5-flash` (Stage 5) and `gemini_tts_api` (`gemini-2.5-flash-preview-tts`, later upgraded to `gemini-3.8-flash-tts` best-first pool) were validated as the expressiveness ceiling (preset voices only, no cloning). See `SYSTEM_STATE.md` Sections 4–5 and `PRD-04`/`PRD-05`/`PRD-07` for full as-built details.

## 1. Objective
Prove end-to-end technical feasibility on the target local machine (**Windows 11, 4 GB VRAM NVIDIA GPU, 16 GB system RAM**) using **one real 30–60 second English single-narrator reel** before building the production `dubpipe` orchestrator.

Specifically, this PRD MUST:
1. Audit system binaries (`uv`, `ffmpeg`, `ffprobe`, `rubberband`, CUDA driver).
2. Provision isolated `uv` virtual environments with zero cross-package dependency conflicts.
3. Benchmark **real VRAM, system RAM, wall-clock time, and CPU-fallback behavior** across all local ML stages:
   - Vocal/BGM separation (`audio-separator` BS-RoFormer + `htdemucs` OOM fallback)
   - English ASR + word timestamps (`faster-whisper` `large-v3-turbo` INT8)
   - English-to-Hindi translation (`facebook/nllb-200-distilled-600M` via CTranslate2 INT8)
4. Run a **head-to-head A/B voice-cloning test** on the same 3 Hindi sentences using the extracted English narrator reference clip:
   - **Path A (Direct Cross-Lingual Cloning):** `ai4bharat/IndicF5`
   - **Path B (Decoupled Native TTS + Voice Conversion):** `ai4bharat/indic-parler-tts` (native Hindi) -> `chatterbox-tts` (`ChatterboxVC` timbre transfer)
5. Output clean listening clips (`path_a_indicf5_*.wav` and `path_b_parler_vc_*.wav`) and a consolidated `benchmarks/output/benchmark_summary.json` so the human owner can pick the winning local TTS path and lock it into `SYSTEM_STATE.md`.

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** create `src/dubpipe/`, `pyproject.toml`, `configs/default.yaml`, or any production CLI/orchestrator files in this PRD. Those belong to `PRD-01` onward.
- **DO NOT** call any external paid APIs (Gemini, OpenAI, Sarvam, Cartesia, ElevenLabs). Only free Hugging Face / GitHub model downloads are permitted.
- **DO NOT** fake, mock, or copy audio files if a model fails. If a model OOMs on CUDA, catch `torch.cuda.OutOfMemoryError` / `RuntimeError`, log `fallback_used: true`, retry on `cpu`, and record real CPU metrics. If a model still fails, record `status: "error"` with the exact traceback.
- **DO NOT** install `parler-tts` and `chatterbox-tts` into the same venv if `uv` reports any `torch`/`transformers` conflict—split them cleanly into `.venvs/parler` and `.venvs/chatterbox` (recommended by default below).

---

## 3. Prerequisites (Verify Before Writing Benchmark Scripts)
Place a real 30–60 second English single-narrator reel (with background music if typical of target reels) at:
```text
benchmarks/input/test_reel.mp4

```

If `benchmarks/input/test_reel.mp4` does not exist, STOP and notify the user to place a test reel before running benchmarks.

Also verify `HF_TOKEN` is set in the environment (or cached via `huggingface-cli login`) for gated access to `ai4bharat/IndicF5`. If `HF_TOKEN` is missing, still run all non-gated benchmarks (Steps 0–4 and Path B) and report Path A as `blocked_missing_hf_token` in `SYSTEM_STATE.md` rather than crashing the whole run.

---

## 4. Files to Create (Exact Manifest)

Create ONLY the following files under `benchmarks/`:

```text
benchmarks/
├── input/
│   └── .gitkeep                      # User places test_reel.mp4 here
├── scripts/
│   ├── common_telemetry.py           # Shared RAM/VRAM/timer/JSON telemetry helper
│   ├── b0_preflight_audit.py         # Audits OS, GPU, CUDA, uv, ffmpeg, ffprobe, rubberband, HF_TOKEN
│   ├── b1_demux.py                   # Extracts 48kHz stereo WAV from test_reel.mp4
│   ├── b2_separate.py                # Runs inside .venvs/sep (BS-RoFormer -> htdemucs/CPU fallback)
│   ├── b3_transcribe_ref.py          # Runs inside .venvs/asr_nllb (faster-whisper + 10-15s clean ref clip)
│   ├── b4_translate_nllb.py          # Runs inside .venvs/asr_nllb (converts & runs NLLB-200-600M CT2)
│   ├── b5_tts_path_a_indicf5.py      # Runs inside .venvs/indicf5 (IndicF5 direct cloning)
│   ├── b6_tts_path_b1_parler.py      # Runs inside .venvs/parler (Indic Parler-TTS native Hindi)
│   ├── b7_tts_path_b2_chatterbox.py  # Runs inside .venvs/chatterbox (ChatterboxVC timbre transfer)
│   └── run_all_benchmarks.py         # Sequential runner invoking each worker venv via subprocess
└── output/                           # Generated WAVs, JSONs, telemetry, summary (gitignored)

```

---

## 5. Isolated `uv` Worker Environments to Provision

Provision each worker environment cleanly via `uv venv` and verify imports immediately after installation. Use Windows CUDA wheels (`--index-url https://download.pytorch.org/whl/cu124` or matching local CUDA driver version detected in `b0_preflight_audit.py`).

| Venv Path | Python | Key Packages | Verification Import Check |
| --- | --- | --- | --- |
| `.venvs/sep` | 3.11 | `torch`, `torchaudio`, `audio-separator[gpu]`, `onnxruntime-gpu`, `psutil`, `soundfile` | `python -c "from audio_separator.separator import Separator; import torch; print(torch.cuda.is_available())"` |
| `.venvs/asr_nllb` | 3.11 | `torch`, `faster-whisper`, `ctranslate2`, `transformers>=4.40`, `sentencepiece`, `soundfile`, `numpy`, `psutil` | `python -c "import faster_whisper, ctranslate2, transformers; print('ok')"` |
| `.venvs/indicf5` | 3.10 | `torch`, `transformers==4.49.0`, `accelerate==0.33.0`, `soundfile`, `scipy`, `numpy<2`, `huggingface_hub`, `pydub`, `psutil`, `git+https://github.com/ai4bharat/IndicF5.git` | `python -c "import torch, transformers, f5_tts; print('ok')"` |
| `.venvs/parler` | 3.11 | `torch`, `torchaudio`, `transformers`, `accelerate`, `soundfile`, `psutil`, `git+https://github.com/huggingface/parler-tts.git` | `python -c "from parler_tts import ParlerTTSForConditionalGeneration; print('ok')"` |
| `.venvs/chatterbox` | 3.11 | `torch`, `torchaudio`, `chatterbox-tts`, `soundfile`, `psutil` | `python -c "from chatterbox.vc import ChatterboxVC; print('ok')"` |

> **Environment Hygiene Rule:** If `audio-separator[gpu]` fails to detect CUDA on Windows or OOMs immediately, verify `onnxruntime-gpu` + PyTorch CUDA versions match the local NVIDIA driver before falling back to CPU. Document the exact pinned versions installed in `benchmarks/output/env_versions.json`.

---

## 6. Detailed Script Specifications & Verified API Contracts

### `b0_preflight_audit.py`

* Run `nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader` (if present).
* Check `shutil.which` for `uv`, `ffmpeg`, `ffprobe`, `rubberband` (and `rubberband-r3`).
* Check existence of `benchmarks/input/test_reel.mp4` and probe its duration (`ffprobe`), video codec, FPS, audio sample rate, and channels.
* Check whether `HF_TOKEN` env var or `~/.cache/huggingface/token` exists (never print the token value!).
* Write `benchmarks/output/telemetry/b0_preflight.json`.

### `b1_demux.py`

* Extract lossless uncompressed audio from `benchmarks/input/test_reel.mp4` without decoding video:
```bash
ffmpeg -y -i benchmarks/input/test_reel.mp4 -vn -acodec pcm_s24le -ar 48000 -ac 2 benchmarks/output/source_audio.wav

```


* Record duration and file size in `benchmarks/output/telemetry/b1_demux.json`.

### `b2_separate.py` (runs in `.venvs/sep`)

* Use `audio_separator.separator.Separator` targeting `benchmarks/output/source_audio.wav`.
* Attempt 1 (CUDA): Load `model_bs_roformer_ep_317_sdr_12.9755.ckpt` with half precision / conservative batch size (`batch_size=1`) to stay under 4 GB VRAM.
* If CUDA OOMs: clear cache, log `fallback_used=True`, and retry with `htdemucs` on CUDA; if still OOM, retry on CPU.
* Save normalized outputs cleanly to:
* `benchmarks/output/vocals_raw.wav`
* `benchmarks/output/bgm_sfx.wav`


* Record `model_used`, `device_used`, `fallback_used`, `peak_vram_mb`, `peak_ram_mb`, and `elapsed_sec` in `benchmarks/output/telemetry/b2_separate.json`.

### `b3_transcribe_ref.py` (runs in `.venvs/asr_nllb`)

* Run `faster_whisper.WhisperModel("large-v3-turbo", device=device, compute_type="int8")` on `benchmarks/output/vocals_raw.wav` with `vad_filter=True`, `word_timestamps=True`, `language="en"`. (Auto-fallback to `device="cpu"`, `compute_type="int8"` if CUDA OOMs.)
* Save all transcribed segments (`id`, `start_ms`, `end_ms`, `text`, `avg_logprob`, `no_speech_prob`) to `benchmarks/output/transcript_en.json`.
* **Simple Phase-0 Reference Clip Selection:** Pick a clean contiguous speech span of **8–15 seconds** (concatenating consecutive high-confidence segments if needed, trimming long silences) from `vocals_raw.wav`, resample to **24 kHz mono PCM16 WAV** via FFmpeg, and save:
* `benchmarks/output/voice_ref_en.wav`
* `benchmarks/output/voice_ref_en.txt` (exact English transcript of the sliced clip — mandatory for `IndicF5`)


* Select the **first 3 non-trivial English sentences** (each 6–20 words) from `transcript_en.json` as the standardized A/B test set and save to `benchmarks/output/ab_test_sentences.json`.
* Record telemetry to `benchmarks/output/telemetry/b3_transcribe.json`.

### `b4_translate_nllb.py` (runs in `.venvs/asr_nllb`)

* One-time local CTranslate2 conversion (skip if `benchmarks/models/nllb-200-distilled-600M-ct2/model.bin` already exists):
```bash
ct2-transformers-converter --model facebook/nllb-200-distilled-600M --quantization int8 --output_dir benchmarks/models/nllb-200-distilled-600M-ct2 --force

```


* Load translator with verified CTranslate2 + Transformers API:
```python
import ctranslate2
import transformers

compute_type = "int8_float16" if device == "cuda" else "int8"
translator = ctranslate2.Translator(model_dir, device=device, compute_type=compute_type)
tokenizer = transformers.AutoTokenizer.from_pretrained(
    "facebook/nllb-200-distilled-600M", src_lang="eng_Latn"
)
source_tokens = tokenizer.convert_ids_to_tokens(tokenizer.encode(text))
results = translator.translate_batch([source_tokens], target_prefix=[["hin_Deva"]], beam_size=4)
target_tokens = results[0].hypotheses[0][1:]  # strip leading hin_Deva language token
hindi_text = tokenizer.decode(tokenizer.convert_tokens_to_ids(target_tokens), skip_special_tokens=True)

```


* Translate ALL segments in `transcript_en.json` AND the 3 sentences in `ab_test_sentences.json` (`eng_Latn` -> `hin_Deva`).
* Save to `benchmarks/output/transcript_hi.json` and `benchmarks/output/ab_test_sentences_hi.json`.
* Assert every Hindi output is non-empty and contains Devanagari characters (`\u0900-\u097F`).
* Record telemetry to `benchmarks/output/telemetry/b4_translate.json`.

### `b5_tts_path_a_indicf5.py` (runs in `.venvs/indicf5`)

* Load `ai4bharat/IndicF5` via verified API:
```python
from transformers import AutoModel
import numpy as np
import soundfile as sf

model = AutoModel.from_pretrained("ai4bharat/IndicF5", trust_remote_code=True)
# Move to cuda if available; on OOM catch and retry cleanly on cpu
audio = model(
    hindi_text,
    ref_audio_path="benchmarks/output/voice_ref_en.wav",
    ref_text=english_ref_text,
)
if isinstance(audio, np.ndarray) and audio.dtype == np.int16:
    audio = audio.astype(np.float32) / 32768.0
sf.write(out_path, audio, samplerate=24000)

```


* Synthesize the 3 Hindi sentences from `ab_test_sentences_hi.json` into:
* `benchmarks/output/ab_audio/path_a_indicf5_01.wav`
* `benchmarks/output/ab_audio/path_a_indicf5_02.wav`
* `benchmarks/output/ab_audio/path_a_indicf5_03.wav`


* Also generate a concatenated listening file `benchmarks/output/ab_audio/path_a_indicf5_combined.wav` (with 350 ms silence between clips).
* **Important Check:** Log whether CUDA succeeded or fell back to CPU, exact peak VRAM, and exact duration of each generated WAV. Save telemetry to `benchmarks/output/telemetry/b5_path_a_indicf5.json`.

### `b6_tts_path_b1_parler.py` (runs in `.venvs/parler`)

* Synthesize native Hindi speech using `ai4bharat/indic-parler-tts` via verified dual-tokenizer API:
```python
import torch
import soundfile as sf
from parler_tts import ParlerTTSForConditionalGeneration
from transformers import AutoTokenizer

repo = "ai4bharat/indic-parler-tts"
model = ParlerTTSForConditionalGeneration.from_pretrained(repo).to(device)
tokenizer = AutoTokenizer.from_pretrained(repo)
desc_tokenizer = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)

description = (
    "Rohit speaks at a moderate, natural pace in a clear, close-sounding studio recording "
    "with no background noise and balanced pitch."
)
desc_inputs = desc_tokenizer(description, return_tensors="pt").to(device)
prompt_inputs = tokenizer(hindi_text, return_tensors="pt").to(device)

with torch.no_grad():
    generation = model.generate(
        input_ids=desc_inputs.input_ids,
        attention_mask=desc_inputs.attention_mask,
        prompt_input_ids=prompt_inputs.input_ids,
        prompt_attention_mask=prompt_inputs.attention_mask,
    )
audio_arr = generation.cpu().numpy().squeeze()
sf.write(out_path, audio_arr, model.config.sampling_rate)

```


* Save intermediate native Hindi clips to `benchmarks/output/ab_audio/path_b1_parler_01..03.wav`.
* Record telemetry to `benchmarks/output/telemetry/b6_path_b1_parler.json`.

### `b7_tts_path_b2_chatterbox.py` (runs in `.venvs/chatterbox`)

* Transfer the English narrator's vocal timbre (`benchmarks/output/voice_ref_en.wav`) onto each native Hindi clip (`path_b1_parler_01..03.wav`) using `ChatterboxVC`:
```python
import torch
import torchaudio as ta
from chatterbox.vc import ChatterboxVC

vc = ChatterboxVC.from_pretrained(device)
wav = vc.generate(
    audio=source_hindi_wav,
    target_voice_path="benchmarks/output/voice_ref_en.wav",
)
ta.save(out_path, wav.cpu(), vc.sr)

```


* Save final voice-converted clips to:
* `benchmarks/output/ab_audio/path_b_parler_vc_01.wav`
* `benchmarks/output/ab_audio/path_b_parler_vc_02.wav`
* `benchmarks/output/ab_audio/path_b_parler_vc_03.wav`
* `benchmarks/output/ab_audio/path_b_parler_vc_combined.wav`


* Record telemetry to `benchmarks/output/telemetry/b7_path_b2_chatterbox.json`.

### `run_all_benchmarks.py`

* Sequentially invokes `b0` through `b7` using each worker's exact `.venvs/<name>/Scripts/python.exe` (via `subprocess.run`), waiting for each process to exit cleanly so 100% of GPU VRAM and host RAM is released between steps.
* Aggregates all `benchmarks/output/telemetry/*.json` files into `benchmarks/output/benchmark_summary.json` and prints a clean Markdown summary table to stdout.

---

## 7. Telemetry Measurement Specification (`common_telemetry.py`)

Every ML script (`b2` through `b7`) MUST wrap its model load + inference block using `common_telemetry.py` and record:

* `stage`: string
* `venv`: string
* `model_id`: string
* `status`: `"ok"` | `"error"` | `"blocked"`
* `device_used`: `"cuda"` | `"cpu"`
* `fallback_used`: `bool`
* `fallback_reason`: `str | null`
* `peak_vram_mb`: `round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)` (call `torch.cuda.reset_peak_memory_stats()` before loading model; `null` if CPU)
* `peak_ram_mb`: process peak RSS measured via `psutil.Process().memory_info()` (or `peak_wset` on Windows)
* `elapsed_sec`: `round(time.perf_counter() - t0, 2)`
* `output_files`: list of `{path, duration_sec, sample_rate, peak_dbfs}`
* `error_message`: `str | null`

---

## 8. Human Listening & Winner Selection Rubric (Required Before PRD-01)

After `run_all_benchmarks.py` finishes, the human owner listens to:

1. `benchmarks/output/vocals_raw.wav` & `benchmarks/output/bgm_sfx.wav` — Is English narration cleanly removed without destructive music artifacts?
2. `benchmarks/output/voice_ref_en.wav` — Is the extracted narrator reference clip clean and natural?
3. `benchmarks/output/ab_audio/path_a_indicf5_combined.wav` vs. `benchmarks/output/ab_audio/path_b_parler_vc_combined.wav`

Score both paths (1–5) on:

* **Hindi Pronunciation & Accent Naturalness** (does it sound like natural Hindi rather than broken English-accented phonetics?)
* **Voice Timbre Similarity** (does it sound convincingly like the original English narrator?)
* **Audio Cleanliness** (absence of buzzing, cut-off words, metallic ringing, or hallucinated syllables)
* **Hardware Feasibility** (fits on 4 GB VRAM or runs within acceptable CPU time)

Lock the winning path (`indicf5_local` OR `native_vc_local`) in `SYSTEM_STATE.md -> Section 2`.

---

## 9. Verification Gate (Definition of Done)

PRD-00 is complete ONLY when ALL of the following pass:

1. `python benchmarks/scripts/run_all_benchmarks.py` finishes and writes `benchmarks/output/benchmark_summary.json`.
2. `benchmarks/output/vocals_raw.wav`, `benchmarks/output/bgm_sfx.wav`, `benchmarks/output/voice_ref_en.wav`, `benchmarks/output/transcript_en.json`, and `benchmarks/output/transcript_hi.json` all exist and are non-empty.
3. All 3 sentences in `benchmarks/output/ab_test_sentences_hi.json` contain valid Devanagari Hindi generated offline by NLLB-200-600M CTranslate2.
4. At least one (ideally both) of `path_a_indicf5_combined.wav` and `path_b_parler_vc_combined.wav` exists with non-silent audible speech (peak amplitude above -30 dBFS and duration greater than 3 seconds).
5. `SYSTEM_STATE.md` is updated with:
* Section 4 (Machine & Tooling Audit checkboxes filled with real versions)
* Section 5 (Hardware Benchmark Telemetry table filled with real numbers from `benchmark_summary.json`)
* Section 3 (`PRD-00` marked `[x] COMPLETED` once the human confirms the winning TTS path in Section 2).

 