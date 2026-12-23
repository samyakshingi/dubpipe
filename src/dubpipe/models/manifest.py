"""Canonical JobManifest (v2.1) with ActingDirection and atomic persistence."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from dubpipe.exceptions import ManifestError

StageName = Literal[
    "ingest",
    "separate",
    "transcribe",
    "ref_clip",
    "translate",
    "synthesize",
    "align",
    "mix_remux",
]

STAGE_ORDER: tuple[StageName, ...] = (
    "ingest",
    "separate",
    "transcribe",
    "ref_clip",
    "translate",
    "synthesize",
    "align",
    "mix_remux",
)

StageStatus = Literal[
    "pending",
    "running",
    "completed",
    "failed",
    "skipped",
    "stale",
    "partial",
    "paused_no_keys",
]
SegmentItemStatus = Literal["pending", "completed", "failed", "stale"]


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _default_stage_status() -> dict[StageName, StageStatus]:
    return {stage: "pending" for stage in STAGE_ORDER}


class ActingDirection(BaseModel):
    emotion: str = "natural"
    delivery_notes: str | None = None
    parler_caption: str | None = None
    tts_direction: str | None = None
    exaggeration: float | None = Field(default=None, ge=0.25, le=1.5)
    cfg_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    speaking_pace: Literal["slow", "normal", "fast"] = "normal"


class SegmentStatus(BaseModel):
    translation: SegmentItemStatus = "pending"
    tts: SegmentItemStatus = "pending"
    alignment: SegmentItemStatus = "pending"
    quality: SegmentItemStatus = "pending"


class ProsodyMetrics(BaseModel):
    rms_dbfs: float | None = None
    syllables_per_sec: float | None = None
    f0_median_hz: float | None = None
    pause_before_ms: int | None = None
    pause_after_ms: int | None = None
    pitch_mean_hz: float | None = None
    pitch_std_hz: float | None = None
    words_per_sec: float | None = None
    energy_label: Literal["low", "medium", "high"] | None = None


class Segment(BaseModel):
    id: int = Field(ge=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=1)
    source_text: str
    target_text: str | None = None
    avg_logprob: float | None = None
    asr_confidence: float | None = None
    no_speech_prob: float | None = None
    prosody: ProsodyMetrics | None = None
    acting: ActingDirection = Field(default_factory=ActingDirection)
    manual_override: bool = False
    estimated_aksharas: int | None = Field(default=None, ge=0)
    rewrite_attempts: int = Field(default=0, ge=0)
    tts_wav: str | None = None
    actual_ms: int | None = Field(default=None, ge=0)
    solved_start_ms: int | None = Field(default=None, ge=0)
    aligned_wav: str | None = None
    stretch_ratio: float | None = None
    status: SegmentStatus = Field(default_factory=SegmentStatus)

    @model_validator(mode="after")
    def _validate_bounds(self) -> Segment:
        if self.end_ms <= self.start_ms:
            raise ValueError(
                f"Segment {self.id}: end_ms ({self.end_ms}) must be > start_ms ({self.start_ms})"
            )
        return self


class VideoMeta(BaseModel):
    duration_ms: int = Field(ge=1)
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    audio_lufs: float | None = None


class SeparationMetrics(BaseModel):
    model_used: str
    source_duration_ms: int = Field(ge=0)
    vocals_duration_ms: int = Field(ge=0)
    bgm_duration_ms: int = Field(ge=0)
    max_duration_drift_ms: int = Field(ge=0)
    vocals_rms_dbfs: float
    bgm_rms_dbfs: float
    vocal_to_bgm_ratio_db: float
    residual_vocal_bleed_ratio: float = Field(ge=0.0, le=1.0)
    bleed_warning: bool
    warning_message: str | None = None


class AudioArtifacts(BaseModel):
    source_audio_wav: str | None = None
    vocals_raw_wav: str | None = None
    bgm_sfx_wav: str | None = None
    dubbed_track_wav: str | None = None
    final_mix_wav: str | None = None
    output_video_mp4: str | None = None
    quality_report_json: str | None = None


class VoiceRefCandidate(BaseModel):
    index: int = Field(default=1, ge=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=1)
    duration_ms: int = Field(default=0, ge=0)
    transcript: str
    score: float
    wav_path: str | None = None
    snr_db: float | None = None
    f0_median_hz: float | None = None
    peak_dbfs: float | None = None
    is_clipped: bool = False
    asr_confidence: float | None = None

    @model_validator(mode="after")
    def _validate_bounds(self) -> VoiceRefCandidate:
        if self.end_ms <= self.start_ms:
            raise ValueError("VoiceRefCandidate end_ms must be > start_ms")
        if self.duration_ms == 0:
            self.duration_ms = self.end_ms - self.start_ms
        return self


class VoiceRef(BaseModel):
    selected_path: str
    selected_transcript: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=1)
    duration_ms: int = Field(default=0, ge=0)
    sample_rate: int = 24000
    peak_dbfs: float | None = None
    provider_voice_id: str | None = None
    tier_used: str | None = None
    candidates: list[VoiceRefCandidate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _populate_duration(self) -> VoiceRef:
        if self.end_ms <= self.start_ms:
            raise ValueError("VoiceRef end_ms must be > start_ms")
        if self.duration_ms == 0:
            self.duration_ms = self.end_ms - self.start_ms
        return self


class StageTelemetry(BaseModel):
    stage: StageName
    worker_name: str | None = None
    venv: str | None = None
    provider: str | None = None
    model_id: str | None = None
    status: Literal["ok", "error", "blocked", "skipped"] = "ok"
    device_used: Literal["cuda", "cpu", "cloud"] | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None
    peak_vram_mb: float | None = None
    peak_ram_mb: float | None = None
    elapsed_sec: float = 0.0
    error_message: str | None = None
    timestamp_utc: str = Field(default_factory=_utc_now_iso)


class VoiceCasting(BaseModel):
    genre_tone: str | None = None
    gemini_voice: str | None = None
    speechify_voice: str | None = None
    reason: str | None = None
    manual_voice_override: bool = False


class PauseState(BaseModel):
    paused_stage: StageName | None = None
    next_retry_at: str | None = None
    last_key_id: int | None = None
    reason: str | None = None
    context_json: str | None = None


class JobManifest(BaseModel):
    schema_version: Literal["2.1"] = "2.1"
    job_id: str
    input_video: str
    source_lang: str = "en"
    target_lang: str = "hi"
    dubbing_style: str = "light_hinglish"
    consent_confirmed: bool = False
    created_at: str = Field(default_factory=_utc_now_iso)
    updated_at: str = Field(default_factory=_utc_now_iso)
    video_meta: VideoMeta | None = None
    separation_metrics: SeparationMetrics | None = None
    artifacts: AudioArtifacts = Field(default_factory=AudioArtifacts)
    voice_ref: VoiceRef | None = None
    voice_casting: VoiceCasting | None = None
    segments: list[Segment] = Field(default_factory=list)
    stage_status: dict[StageName, StageStatus] = Field(default_factory=_default_stage_status)
    telemetry: dict[StageName, StageTelemetry] = Field(default_factory=dict)
    pause_state: PauseState | None = None


def save_manifest(manifest: JobManifest, path: Path) -> Path:
    """Persist manifest atomically via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.updated_at = _utc_now_iso()
    payload = manifest.model_dump_json(indent=2) + "\n"
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    return path


def load_manifest(path: Path) -> JobManifest:
    """Load and validate a JobManifest JSON file."""
    if not path.is_file():
        raise ManifestError(f"Manifest file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return JobManifest.model_validate(raw)
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        raise ManifestError(f"Failed to load manifest '{path}': {exc}") from exc


def mark_segment_edited(
    manifest: JobManifest,
    segment_id: int,
    new_target_text: str | None = None,
    *,
    emotion: str | None = None,
    exaggeration: float | None = None,
    tts_direction: str | None = None,
    speaking_pace: Literal["slow", "normal", "fast"] | None = None,
    estimated_aksharas: int | None = None,
) -> Segment:
    """Update one segment's translation/acting and mark only its downstream states stale."""
    for seg in manifest.segments:
        if seg.id == segment_id:
            if new_target_text is not None:
                seg.target_text = new_target_text
            if emotion is not None:
                seg.acting.emotion = emotion
            if exaggeration is not None:
                if not (0.25 <= exaggeration <= 1.5):
                    raise ManifestError(
                        f"exaggeration ({exaggeration}) must be within [0.25, 1.5]."
                    )
                seg.acting.exaggeration = exaggeration
            if tts_direction is not None:
                seg.acting.tts_direction = tts_direction
            if speaking_pace is not None:
                seg.acting.speaking_pace = speaking_pace
            if estimated_aksharas is not None:
                seg.estimated_aksharas = estimated_aksharas
            seg.manual_override = True
            seg.status.translation = "completed"
            seg.status.tts = "stale"
            seg.status.alignment = "stale"
            seg.status.quality = "stale"
            for stage in ("synthesize", "align", "mix_remux"):
                if manifest.stage_status.get(stage) in ("completed", "failed", "partial"):
                    manifest.stage_status[stage] = "stale"
            manifest.updated_at = _utc_now_iso()
            return seg
    raise ManifestError(f"Segment id={segment_id} not found in manifest '{manifest.job_id}'")


def set_voice_override(
    manifest: JobManifest,
    voice_name: str,
    provider_name: str,
) -> VoiceCasting:
    """Validate and lock a manual voice override without invalidating Stage 5 translations."""
    from dubpipe.exceptions import DubPipeError
    from dubpipe.providers.tts.voice_catalog import (
        provider_family_for_tts,
        validate_voice_or_raise,
    )

    try:
        canonical = validate_voice_or_raise(provider_name, voice_name)
    except DubPipeError as exc:
        raise ManifestError(str(exc)) from exc

    family = provider_family_for_tts(provider_name)
    casting = manifest.voice_casting or VoiceCasting()
    if family == "gemini":
        casting.gemini_voice = canonical
    elif family == "speechify":
        casting.speechify_voice = canonical
    casting.manual_voice_override = True
    casting.reason = f"Manual voice override: {canonical}"
    manifest.voice_casting = casting

    if manifest.voice_ref is not None:
        manifest.voice_ref.provider_voice_id = None

    for stage in ("synthesize", "align", "mix_remux"):
        if manifest.stage_status.get(stage) in ("completed", "failed", "partial"):
            manifest.stage_status[stage] = "stale"
    manifest.updated_at = _utc_now_iso()
    return casting


def mark_transcript_edited(
    manifest: JobManifest,
    segment_id: int,
    new_source_text: str,
) -> Segment:
    """Update one segment's English transcript and roll downstream statuses to stale."""
    for seg in manifest.segments:
        if seg.id == segment_id:
            seg.source_text = new_source_text.strip()
            seg.status.translation = "stale"
            seg.status.tts = "stale"
            seg.status.alignment = "stale"
            seg.status.quality = "stale"
            for stage in ("translate", "synthesize", "align", "mix_remux"):
                if manifest.stage_status.get(stage) in ("completed", "failed"):
                    manifest.stage_status[stage] = "stale"
            if manifest.voice_ref is not None:
                ref_s = manifest.voice_ref.start_ms
                ref_e = manifest.voice_ref.end_ms
                if seg.end_ms > ref_s and seg.start_ms < ref_e:
                    if manifest.stage_status.get("ref_clip") in ("completed", "failed"):
                        manifest.stage_status["ref_clip"] = "stale"
            manifest.updated_at = _utc_now_iso()
            return seg
    raise ManifestError(f"Segment id={segment_id} not found in manifest '{manifest.job_id}'")


def select_ref_candidate(
    manifest: JobManifest,
    candidate_index_1based: int,
    job_dir: Path,
) -> VoiceRef:
    """Copy a ranked candidate WAV to work/voice_ref.wav and stale downstream synthesis stages."""
    import shutil

    if manifest.voice_ref is None or not manifest.voice_ref.candidates:
        raise ManifestError(f"Job '{manifest.job_id}' has no reference clip candidates.")
    if candidate_index_1based < 1 or candidate_index_1based > len(manifest.voice_ref.candidates):
        raise ManifestError(
            f"Candidate index {candidate_index_1based} out of range "
            f"(1..{len(manifest.voice_ref.candidates)})."
        )

    cand = manifest.voice_ref.candidates[candidate_index_1based - 1]
    if not cand.wav_path:
        raise ManifestError(f"Candidate {candidate_index_1based} has no wav_path.")
    src_wav = (job_dir / cand.wav_path).resolve()
    if not src_wav.is_file():
        raise ManifestError(f"Candidate WAV not found: '{src_wav}'")

    dst_wav = (job_dir / "work" / "voice_ref.wav").resolve()
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_wav, dst_wav)

    manifest.voice_ref.selected_path = "work/voice_ref.wav"
    manifest.voice_ref.selected_transcript = cand.transcript
    manifest.voice_ref.start_ms = cand.start_ms
    manifest.voice_ref.end_ms = cand.end_ms
    manifest.voice_ref.duration_ms = cand.end_ms - cand.start_ms
    manifest.voice_ref.peak_dbfs = cand.peak_dbfs
    manifest.voice_ref.provider_voice_id = None

    for stage in ("synthesize", "align", "mix_remux"):
        if manifest.stage_status.get(stage) in ("completed", "failed"):
            manifest.stage_status[stage] = "stale"
    manifest.updated_at = _utc_now_iso()
    return manifest.voice_ref
