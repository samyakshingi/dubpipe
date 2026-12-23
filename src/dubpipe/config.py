"""Configuration loader (Pydantic v2 + dotenv) and granular external API guards."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from dubpipe.exceptions import ExternalAPIBlockedError
from dubpipe.utils.paths import get_repo_root

if TYPE_CHECKING:
    from dubpipe.providers.base import ProviderDescriptor


class ExecutionConfig(BaseModel):
    allow_external_translation: bool = True
    allow_external_tts: bool = False
    offline_fallback_translator: str = "nllb_local"
    offline_fallback_tts: str = "indic_parler_local"
    worker_isolation: Literal["subprocess"] = "subprocess"
    device: Literal["auto", "cuda", "cpu"] = "auto"
    max_vram_gb: float = Field(default=4.0, gt=0)
    worker_timeout_sec: int = Field(default=1800, gt=0)
    workspaces_dir: str = "workspaces"
    outputs_dir: str = "outputs"
    venvs_dir: str = ".venvs"
    models_dir: str = "models"


class BinariesConfig(BaseModel):
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    rubberband: str = "rubberband"


class SeparationConfig(BaseModel):
    venv: str = "sep"
    model: str = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
    fallback_model: str = "htdemucs"
    fp16: bool = True
    max_bleed_ratio_warn: float = Field(default=0.15, ge=0.0, le=1.0)


class TranscriptionConfig(BaseModel):
    venv: str = "asr_nllb"
    model: str = "large-v3-turbo"
    compute_type: str = "int8"
    vad_filter: bool = True
    min_silence_ms: int = Field(default=250, ge=0)
    min_segment_sec: float = Field(default=2.0, gt=0)
    max_segment_sec: float = Field(default=8.0, gt=0)


class ReferenceClipConfig(BaseModel):
    target_min_sec: float = Field(default=6.0, gt=0)
    target_max_sec: float = Field(default=14.0, gt=0)
    require_complete_sentences: bool = True
    candidate_count: int = Field(default=5, ge=1)
    sample_rate: int = Field(default=24000, gt=0)
    target_peak_dbfs: float = Field(default=-3.0, le=0.0)


class TranslationConfig(BaseModel):
    provider: str = "gemini_api"
    style: Literal["light_hinglish", "conversational", "pure_native"] = "light_hinglish"
    gemini_model: str = "gemini-2.5-flash"
    gemini_api_key_env: str = "GEMINI_API_KEY"
    venv: str = "asr_nllb"
    nllb_model: str = "facebook/nllb-200-distilled-600M"
    ct2_model_dir: str = "models/nllb-200-distilled-600M-ct2"
    beam_size: int = Field(default=4, ge=1)
    glossary_dir: str = "configs/glossaries"


class TTSConfig(BaseModel):
    provider: str = "indic_parler_local"
    venv: str = "parler"
    parler_venv: str = "parler"
    chatterbox_venv: str = "chatterbox"
    indicf5_model: str = "ai4bharat/IndicF5"
    parler_model: str = "ai4bharat/indic-parler-tts"
    default_exaggeration: float = Field(default=0.70, ge=0.25, le=1.5)
    default_cfg_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    fallback_provider: str | None = "indic_parler_local"
    gemini_tts_model: str = "gemini-2.5-flash-preview-tts"
    gemini_tts_voice: str = "Charon"
    speechify_model: str = "simba-3.5"
    speechify_voice: str = "aadi"
    synthesis_strategy: Literal["segment_mode", "paragraph_mode"] = "segment_mode"
    paragraph_max_segments: int = Field(default=4, ge=2, le=8)
    paragraph_max_gap_ms: int = Field(default=500, ge=0)
    paragraph_max_slot_sec: float = Field(default=16.0, gt=0)
    trim_silence_db: float = -42.0
    max_internal_silence_ms: int = Field(default=450, ge=0)
    pad_silence_ms: int = Field(default=35, ge=0)
    target_peak_dbfs: float = Field(default=-2.0, le=0.0)
    max_clip_duration_sec: float = Field(default=25.0, gt=0)
    require_consent_flag: bool = True
    require_uniform_model: bool = False
    uniform_model_policy: Literal["pause_on_stepdown", "rerender_on_stepdown"] = "pause_on_stepdown"


class AlignmentConfig(BaseModel):
    solver: Literal["global_dp"] = "global_dp"
    min_stretch: float = Field(default=0.90, gt=0)
    max_stretch: float = Field(default=1.15, gt=0)
    overflow_policy: Literal["strict", "warn_and_relax"] = "warn_and_relax"
    emergency_max_stretch: float = Field(default=1.25, gt=0)
    allow_llm_overflow_rewrite: bool = True
    min_gap_ms: int = Field(default=50, ge=0)
    edge_fade_ms: int = Field(default=12, ge=0)
    target_lufs: float = -14.0
    true_peak_dbtp: float = -1.0
    bgm_duck_db: float = -3.0
    audio_bitrate: str = "192k"
    max_av_delta_ms: int = Field(default=20, ge=1)


class RotatorConfig(BaseModel):
    enabled: bool = True
    db_path: str = "state/api_key_rotator.db"
    max_inline_wait_seconds: int = Field(default=90, ge=0)
    key_lease_ttl_seconds: int = Field(default=180, ge=5)
    gemini_model_pool: list[str] = Field(default_factory=lambda: ["gemini-2.5-flash"])
    gemini_tts_model_pool: list[str] = Field(
        default_factory=lambda: ["gemini-2.5-flash-preview-tts"]
    )
    quota_groups: dict[str, str] = Field(default_factory=dict)


class OpenAIPluginConfig(BaseModel):
    model: str = "gpt-4o-mini"  # VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    timeout_sec: float = Field(default=75.0, gt=0)


class SarvamPluginConfig(BaseModel):
    model: str = "bulbul:v2"  # VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
    base_url: str = "https://api.sarvam.ai"
    api_key_env: str = "SARVAM_API_KEY"
    default_speaker: str = "anushka"
    timeout_sec: float = Field(default=90.0, gt=0)


class CartesiaPluginConfig(BaseModel):
    model: str = "sonic-multilingual"  # VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
    base_url: str = "https://api.cartesia.ai"
    api_key_env: str = "CARTESIA_API_KEY"
    api_version: str = "2024-06-10"
    default_voice_id: str = ""
    timeout_sec: float = Field(default=90.0, gt=0)


class ElevenLabsPluginConfig(BaseModel):
    model: str = "eleven_multilingual_v2"  # VERIFY AGAINST CURRENT VENDOR DOCS BEFORE LIVE BILLING
    base_url: str = "https://api.elevenlabs.io/v1"
    api_key_env: str = "ELEVENLABS_API_KEY"
    default_voice_id: str = ""
    timeout_sec: float = Field(default=90.0, gt=0)


class CloudProvidersConfig(BaseModel):
    """Non-secret configuration for optional opt-in cloud plugins (never stores raw keys)."""

    openai: OpenAIPluginConfig = Field(default_factory=OpenAIPluginConfig)
    sarvam: SarvamPluginConfig = Field(default_factory=SarvamPluginConfig)
    cartesia: CartesiaPluginConfig = Field(default_factory=CartesiaPluginConfig)
    elevenlabs: ElevenLabsPluginConfig = Field(default_factory=ElevenLabsPluginConfig)


class AppConfig(BaseModel):
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    binaries: BinariesConfig = Field(default_factory=BinariesConfig)
    separation: SeparationConfig = Field(default_factory=SeparationConfig)
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    reference_clip: ReferenceClipConfig = Field(default_factory=ReferenceClipConfig)
    translation: TranslationConfig = Field(default_factory=TranslationConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    alignment: AlignmentConfig = Field(default_factory=AlignmentConfig)
    rotator: RotatorConfig = Field(default_factory=RotatorConfig)
    cloud: CloudProvidersConfig = Field(default_factory=CloudProvidersConfig)


def load_config(
    path: Path | None = None,
    *,
    offline: bool = False,
    repo_root: Path | None = None,
) -> AppConfig:
    """Load YAML config, populate env via .env (non-overriding), and apply --offline overrides."""
    root = repo_root or get_repo_root()
    env_file = root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    cfg_path = path if path is not None else root / "configs" / "default.yaml"
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    config = AppConfig.model_validate(raw)

    # Apply optional rotator env overrides (explicit YAML pool/model stays first!)
    if max_wait := os.environ.get("MAX_INLINE_WAIT_SECONDS", "").strip():
        config.rotator.max_inline_wait_seconds = max(0, int(max_wait))
    if lease_ttl := os.environ.get("KEY_LEASE_TTL_SECONDS", "").strip():
        config.rotator.key_lease_ttl_seconds = max(5, int(lease_ttl))
    raw_yaml_rotator = raw.get("rotator") or {}
    if not raw_yaml_rotator.get("gemini_model_pool"):
        if gem_pool := os.environ.get("GEMINI_MODEL_POOL", "").strip():
            parsed = [m.strip() for m in gem_pool.split(",") if m.strip()]
            if parsed:
                config.rotator.gemini_model_pool = parsed
    if config.translation.gemini_model not in config.rotator.gemini_model_pool:
        config.rotator.gemini_model_pool = [
            config.translation.gemini_model,
            *config.rotator.gemini_model_pool,
        ]
    if not raw_yaml_rotator.get("gemini_tts_model_pool"):
        if tts_pool := os.environ.get("GEMINI_TTS_MODEL_POOL", "").strip():
            parsed = [m.strip() for m in tts_pool.split(",") if m.strip()]
            if parsed:
                config.rotator.gemini_tts_model_pool = parsed
    if config.tts.gemini_tts_model not in config.rotator.gemini_tts_model_pool:
        config.rotator.gemini_tts_model_pool = [
            config.tts.gemini_tts_model,
            *config.rotator.gemini_tts_model_pool,
        ]

    if offline:
        config.execution.allow_external_translation = False
        config.execution.allow_external_tts = False
        config.translation.provider = config.execution.offline_fallback_translator
        config.tts.provider = config.execution.offline_fallback_tts

    return config


def is_env_key_present(env_name: str) -> bool:
    """Return True if an environment variable is set and non-empty without exposing its value."""
    return bool(os.environ.get(env_name, "").strip())


def validate_provider_allowed(descriptor: ProviderDescriptor, config: AppConfig) -> None:
    """Enforce granular external API guards independently for translators and TTS."""
    if not descriptor.is_external:
        return
    if descriptor.kind == "translator" and not config.execution.allow_external_translation:
        raise ExternalAPIBlockedError(
            f"External translator '{descriptor.name}' is blocked by "
            "execution.allow_external_translation=False (or --offline)."
        )
    if descriptor.kind == "tts" and not config.execution.allow_external_tts:
        raise ExternalAPIBlockedError(
            f"External TTS provider '{descriptor.name}' is blocked by "
            "execution.allow_external_tts=False (or --offline)."
        )
