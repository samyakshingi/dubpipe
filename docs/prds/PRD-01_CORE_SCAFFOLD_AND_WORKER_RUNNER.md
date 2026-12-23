# PRD-01: Core Scaffold, Config, Manifest Schema (v2.1) & Subprocess Worker Runner

> **As-Built Status (`2026-12-22`): `[x] COMPLETED` (amended with Cyclic API Key Rotator & Auto Voice Casting)**
> - **Actual defaults in `configs/default.yaml`:** `tts.provider: indic_parler_local`, `tts.venv: parler`, `translation.gemini_model: gemini-2.5-flash` (expressive profiles use best-first `gemini-3.8-flash` pools), `allow_external_translation: true`, `allow_external_tts: false`.
> - **Added post-PRD-01:** `src/dubpipe/api_key_rotator/` (SQLite WAL multi-worker key rotator in `state/api_key_rotator.db`), `AllKeysExhaustedError` & `NonRetryablePayloadError` in `exceptions.py`, YAML model-pool precedence in `config.py`, `dubpipe keys status` / `dubpipe keys reset` CLI commands, and `JobManifest` v2.1 extensions (`StageStatus="paused_no_keys"`, `PauseState`, `VoiceCasting`, `ActingDirection.tts_direction`).

## 1. Objective
Build the lightweight, PyTorch-free core Python package (`dubpipe`) inside the main `.venv` (Python 3.11). This PRD establishes the updated v2.1 architectural foundation incorporating every PRD-00 lesson:
1. Project packaging (`pyproject.toml` including `python-dotenv` and `httpx` in core `.venv`, ZERO PyTorch) and `.gitignore` (explicitly ignoring `.env`, `.venvs/`, `workspaces/`, `outputs/`, `models/`).
2. Granular offline/hybrid configuration (`configs/default.yaml` + Pydantic loader): enables **free-tier Gemini translation (`allow_external_translation: true`)** while keeping **voice cloning strictly local (`allow_external_tts: false`)**, plus a one-flag `--offline` CLI override that forces 100% air-gapped execution (`nllb_local`).
3. Canonical, atomically persisted **`JobManifest` (v2.1)** with **stage-level and segment-level resumability**, consent tracking, hardware telemetry, and per-segment **`ActingDirection`** metadata (`emotion`, `parler_caption`, `exaggeration`, `cfg_weight`, `speaking_pace`) so Stage 5 can direct expressive local TTS in Stage 6.
4. Provider-agnostic `TranslatorProvider` and `TTSProvider` Protocols plus a config-driven `ProviderRegistry` enforcing granular external API guards.
5. Windows-safe **Subprocess Worker Runner** (`worker_runner.py`), resumable `PipelineOrchestrator`, FFmpeg/Rubber Band binary checks, and Typer CLI (`dubpipe doctor`, `dubpipe inspect`, `dubpipe run`, `dubpipe resume`).

---

## 2. Strict Scope & Non-Goals (Anti-Hallucination Boundaries)
- **DO NOT** install `torch`, `torchaudio`, `transformers`, `faster-whisper`, or `audio-separator` into core `.venv`. Core `.venv` MUST remain lightweight and CPU-only.
- **DO NOT** implement real ML logic for Stages 1–8 (`s1_ingest.py` through `s8_mix_remux.py`) or real providers (`gemini_api.py`, `nllb_local.py`, `chatterbox_multilingual_local.py`, etc.). Those belong to `PRD-02` through `PRD-07`.
- **DO NOT** place mock/stub workers inside `src/`. All mock workers and fake providers MUST live strictly inside `tests/`.
- **DO NOT** commit or print any values from `.env`.
- **Prerequisite Check:** Read `SYSTEM_STATE.md -> Section 2` before writing `configs/default.yaml` to set `tts.provider` to whichever local path won PRD-00 (`chatterbox_multilingual_local`, `indicf5_local`, or `native_vc_local`). If PRD-00 re-run is still in progress, default to `chatterbox_multilingual_local` with a `# Confirm from SYSTEM_STATE.md after PRD-00` comment.

---

## 3. Files to Create (Exact Manifest)

```text
dubpipe/
├── .gitignore
├── .env.example                      # Documents GEMINI_API_KEY= (never real secrets!)
├── pyproject.toml
├── configs/
│   └── default.yaml
├── src/
│   ├── dubpipe/
│   │   ├── __init__.py
│   │   ├── cli.py
│   │   ├── config.py
│   │   ├── exceptions.py
│   │   ├── models/
│   │   │   ├── __init__.py
│   │   │   ├── manifest.py
│   │   │   ├── quality.py
│   │   │   └── worker_io.py
│   │   ├── providers/
│   │   │   ├── __init__.py
│   │   │   ├── base.py
│   │   │   └── registry.py
│   │   ├── pipeline/
│   │   │   ├── __init__.py
│   │   │   ├── orchestrator.py
│   │   │   └── worker_runner.py
│   │   └── utils/
│   │       ├── __init__.py
│   │       ├── ffmpeg.py
│   │       └── paths.py
│   └── dubpipe_workers/
│       └── __init__.py
└── tests/
    ├── __init__.py
    ├── fixtures/
    │   └── mock_worker.py
    ├── test_config_and_guard.py
    ├── test_manifest.py
    ├── test_provider_registry.py
    ├── test_worker_runner.py
    └── test_orchestrator_cli.py

```

---

## 4. Core Environment Setup (`pyproject.toml`)

Create `.venv` using `uv venv --python 3.11 .venv` and install editable package `uv pip install --python .venv/Scripts/python.exe -e ".[dev]"`.

Required dependencies in `pyproject.toml`:

* **Runtime:** `typer>=0.12.0`, `pydantic>=2.7.0`, `pyyaml>=6.0.1`, `python-dotenv>=1.0.1`, `httpx>=0.27.0`, `psutil>=5.9.8`, `numpy>=1.26.0`, `scipy>=1.13.0`, `soundfile>=0.12.1`, `pyloudnorm>=0.1.1`, `librosa>=0.10.2`, `pyrubberband>=0.4.0`, `rich>=13.7.0`
* **Dev:** `pytest>=8.2.0`, `ruff>=0.5.0`
* **Entry point:** `dubpipe = "dubpipe.cli:app"`
* **Package discovery:** `packages = ["src/dubpipe"]`.

---

## 5. Detailed Module & Contract Specifications

### 5.1 `configs/default.yaml` (Updated v2.1)

```yaml
execution:
  allow_external_translation: true    # Allows free-tier Gemini dubbing adaptation via GEMINI_API_KEY in .env
  allow_external_tts: false           # Hard guard: keeps voice cloning 100% local unless explicitly opted in
  offline_fallback_translator: nllb_local
  worker_isolation: subprocess
  device: auto                        # auto | cuda | cpu
  max_vram_gb: 4.0
  worker_timeout_sec: 1800
  workspaces_dir: workspaces
  outputs_dir: outputs
  venvs_dir: .venvs
  models_dir: models

binaries:
  ffmpeg: ffmpeg
  ffprobe: ffprobe
  rubberband: rubberband

separation:
  venv: sep
  model: model_bs_roformer_ep_317_sdr_12.9755.ckpt
  fallback_model: htdemucs
  fp16: true
  max_bleed_ratio_warn: 0.15

transcription:
  venv: asr_nllb
  model: large-v3-turbo
  compute_type: int8
  vad_filter: true
  min_silence_ms: 250
  min_segment_sec: 2.0
  max_segment_sec: 8.0

reference_clip:
  target_min_sec: 6.0
  target_max_sec: 14.0
  require_complete_sentences: true    # Prevents PRD-00 mid-clause reference truncation
  candidate_count: 5
  sample_rate: 24000
  target_peak_dbfs: -3.0

translation:
  provider: gemini_api                # Primary: gemini_api (light Hinglish + acting direction); Offline: nllb_local
  style: light_hinglish               # light_hinglish | conversational | pure_native
  gemini_model: gemini-2.5-flash      # Verified live in PRD-00; configurable (e.g., gemini-3.5-flash-lite, gemini-3.8-flash)
  gemini_api_key_env: GEMINI_API_KEY
  venv: asr_nllb                      # Used only when provider == nllb_local
  nllb_model: facebook/nllb-200-distilled-600M
  ct2_model_dir: models/nllb-200-distilled-600M-ct2
  beam_size: 4
  glossary_dir: configs/glossaries

tts:
  provider: indic_parler_local        # Locked from PRD-00 (bfloat16 + acting prompts, no ChatterboxVC)
  venv: parler                        # parler | chatterbox | indicf5
  parler_venv: parler
  chatterbox_venv: chatterbox
  indicf5_model: ai4bharat/IndicF5
  parler_model: ai4bharat/indic-parler-tts
  default_exaggeration: 0.70                # ChatterboxMultilingualTTS emotion intensity (0.25-2.0)
  default_cfg_weight: 0.0                   # 0.0 suppresses English accent bleed in cross-lingual Hindi
  synthesis_strategy: segment_mode          # segment_mode | paragraph_mode
  trim_silence_db: -42.0
  max_internal_silence_ms: 450              # Compresses excessive internal TTS dead air (PRD-00 fix)
  pad_silence_ms: 35
  target_peak_dbfs: -2.0                    # Prevents ChatterboxVC +0.07 dBFS clipping (PRD-00 fix)
  max_clip_duration_sec: 25.0
  require_consent_flag: true

alignment:
  solver: global_dp
  min_stretch: 0.90
  max_stretch: 1.15
  overflow_policy: warn_and_relax           # strict | warn_and_relax
  emergency_max_stretch: 1.25
  allow_llm_overflow_rewrite: true          # Optional 1-pass Gemini shortening when LP overflows
  min_gap_ms: 50
  edge_fade_ms: 12
  target_lufs: -14.0
  true_peak_dbtp: -1.0
  bgm_duck_db: -3.0
  audio_bitrate: 192k
  max_av_delta_ms: 20

```

### 5.2 `src/dubpipe/exceptions.py`

Define explicit domain exceptions:

* `DubPipeError(Exception)`
* `ExternalAPIBlockedError(DubPipeError)`
* `MissingAPIKeyError(DubPipeError)`
* `ConsentRequiredError(DubPipeError)`
* `MissingBinaryError(DubPipeError)`
* `WorkerEnvironmentError(DubPipeError)`
* `WorkerExecutionError(DubPipeError)` (stores `worker_name`, `returncode`, `stderr_tail`, `response`)
* `ManifestError(DubPipeError)`

### 5.3 `src/dubpipe/config.py`

* On `load_config(path: Path | None = None, offline: bool = False) -> AppConfig`:
1. Call `dotenv.load_dotenv(repo_root / ".env", override=False)` so `.env` populates `GEMINI_API_KEY` automatically without clobbering explicit shell env vars.
2. Parse YAML into Pydantic v2 `AppConfig`.
3. If `offline=True`: force `allow_external_translation = False`, `allow_external_tts = False`, and switch `translation.provider = execution.offline_fallback_translator` (`"nllb_local"`).


* `validate_provider_allowed(descriptor: ProviderDescriptor, config: AppConfig) -> None`:
* If `not descriptor.is_external`: always allow.
* If `descriptor.kind == "translator"` and `not config.execution.allow_external_translation`: raise `ExternalAPIBlockedError`.
* If `descriptor.kind == "tts"` and `not config.execution.allow_external_tts`: raise `ExternalAPIBlockedError`.



### 5.4 `src/dubpipe/models/manifest.py` (v2.1 Schema with `ActingDirection`)

Include all v2.0 models (`StageName`, `STAGE_ORDER`, `StageStatus`, `SegmentItemStatus`, `SegmentStatus`, `VideoMeta`, `AudioArtifacts`, `VoiceRefCandidate`, `VoiceRef`, `ProsodyMetrics`, `StageTelemetry`, `JobManifest`) PLUS the new v2.1 acting/tuning contract on every `Segment`:

```python
class ActingDirection(BaseModel):
    emotion: str = "natural"                         # e.g., suspenseful, hushed_tension, urgent, warm
    delivery_notes: str | None = None                # Short human-readable acting note
    parler_caption: str | None = None                # Per-line expressive caption for Indic Parler-TTS
    tts_direction: str | None = None                 # Playable close-mic acting direction for cloud TTS
    exaggeration: float | None = Field(default=None, ge=0.25, le=1.5)  # ChatterboxMultilingualTTS
    cfg_weight: float | None = Field(default=None, ge=0.0, le=1.0)     # ChatterboxMultilingualTTS
    speaking_pace: Literal["slow", "normal", "fast"] = "normal"

```

Add `acting: ActingDirection = Field(default_factory=ActingDirection)` and `rewrite_attempts: int = 0` to `Segment`, and `schema_version: Literal["2.1"] = "2.1"` + `dubbing_style: str = "light_hinglish"` to `JobManifest`.

Include atomic persistence helpers (`save_manifest`, `load_manifest` using `.tmp` + `os.fsync` + `os.replace`) and `mark_segment_edited(manifest, segment_id, new_target_text)` (updates ONLY that segment's `tts`/`alignment`/`quality` to `"stale"`).

### 5.5 `src/dubpipe/models/quality.py` & `worker_io.py`

* `QualityCheckItem` & `QualityReport` (`job_id`, `overall_passed`, `checks`, `summary`).
* `WorkerRequest` & `WorkerResponse` matching `AGENTS.md` Section 5.

### 5.6 `src/dubpipe/providers/base.py` & `registry.py`

* `ProviderDescriptor`: `name`, `kind` (`"translator" | "tts"`), `is_external: bool`, `supported_langs: tuple[str, ...]`, `license_note: str`.
* `TranslationResult` (Pydantic): `segment_id: int`, `target_text: str`, `acting: ActingDirection = Field(default_factory=ActingDirection)`.
* `TranslatorProvider(Protocol)`:
* `descriptor: ProviderDescriptor`
* `def translate_segments(self, segments: list[Segment], source_lang: str, target_lang: str, workspace_dir: Path, style: str = "light_hinglish") -> list[TranslationResult]: ...`


* `TTSProvider(Protocol)`:
* `descriptor: ProviderDescriptor`
* `def prepare_voice(self, ref_audio: Path, ref_text: str | None, workspace_dir: Path) -> str: ...`
* `def synthesize_segment(self, text: str, voice_id: str, language: str, out_wav: Path, workspace_dir: Path, acting: ActingDirection | None = None) -> int: ...`


* `ProviderRegistry`: enforces `validate_provider_allowed(descriptor, config)` BEFORE instantiating any provider.

### 5.7 `src/dubpipe/pipeline/worker_runner.py` & `orchestrator.py`

* `resolve_worker_python(venv_name, venvs_dir)` (Windows `.venvs/<name>/Scripts/python.exe`, POSIX `bin/python`).
* `run_worker(...)`: writes request JSON under `workspace_dir / "worker_io"`, prepends `<repo_root>/src` to `PYTHONPATH`, invokes isolated worker subprocess, parses `WorkerResponse`.
* `PipelineOrchestrator`: sequential `STAGE_ORDER` runner with `--stop-after`, `--force-stage`, atomic manifest checkpoints, and strict `ConsentRequiredError` check before `synthesize`.

### 5.8 `src/dubpipe/utils/ffmpeg.py`, `paths.py`, and `cli.py`

* `check_binary`, `run_ffmpeg`, `run_ffprobe_json` (strictly list-args, no `shell=True`).
* Typer CLI commands:
* `dubpipe doctor [--config ...] [--offline]` (reports binary status, `.venvs/*` existence, whether `GEMINI_API_KEY` is present in env without printing its value, and active provider guards)
* `dubpipe inspect <job_id>`
* `dubpipe run <input_video> --target-lang hi [--style light_hinglish] [--offline] [--job-id ...] [--stop-after ...] [--confirm-consent] [--config ...]`
* `dubpipe resume <job_id> [--offline] [--stop-after ...] [--force-stage ...] [--confirm-consent] [--config ...]`



---

## 6. Unit Test Requirements (`tests/`)

All 5 test suites MUST run 100% offline in `< 5 seconds` inside `.venv` with zero GPU or network calls:

1. `test_config_and_guard.py`: loads `configs/default.yaml`; verifies `allow_external_translation=True`, `allow_external_tts=False`; verifies `load_config(offline=True)` flips both to `False` and selects `nllb_local`; verifies `validate_provider_allowed` blocks cloud TTS when `allow_external_tts=False` and blocks cloud translator when `offline=True`.
2. `test_manifest.py`: round-trip atomic save/load of `JobManifest` v2.1 including `ActingDirection` bounds (`exaggeration` in `[0.25, 1.5]`, `cfg_weight` in `[0.0, 1.0]`); rejects `end_ms <= start_ms`; verifies `mark_segment_edited()` only invalidates the edited segment.
3. `test_provider_registry.py`: verifies granular guards allow external translator while blocking external TTS under default config, and block both under `--offline`.
4. `test_worker_runner.py`: tests real subprocess JSON round-trip using `tests/fixtures/mock_worker.py` + missing venv `WorkerEnvironmentError` + failure `WorkerExecutionError`.
5. `test_orchestrator_cli.py`: tests `--stop-after`, resumability, `ConsentRequiredError`, and `dubpipe doctor` / `inspect` via `CliRunner`.

---

## 7. Verification Gate (Definition of Done)

1. Core `.venv` installs cleanly via `uv` and has ZERO PyTorch packages (`python -c "import torch"` fails with `ModuleNotFoundError`).
2. `.venv/Scripts/pytest.exe -v` passes 100% of all 5 test files.
3. `.venv/Scripts/ruff.exe check src tests` passes with zero errors.
4. `.venv/Scripts/dubpipe.exe doctor` runs cleanly and masks any API keys.
5. `SYSTEM_STATE.md` is updated: `PRD-01` marked `[x] COMPLETED` with test count and date.