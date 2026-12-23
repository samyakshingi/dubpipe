"""Resumable sequential PipelineOrchestrator over STAGE_ORDER."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from dubpipe.config import AppConfig
from dubpipe.exceptions import AllKeysExhaustedError, ConsentRequiredError, DubPipeError
from dubpipe.models.manifest import (
    STAGE_ORDER,
    JobManifest,
    StageName,
    save_manifest,
)
from dubpipe.pipeline.s1_ingest import run_ingest
from dubpipe.pipeline.s2_separate import run_separate
from dubpipe.pipeline.s3_transcribe import run_transcribe
from dubpipe.pipeline.s4_ref_clip import run_ref_clip
from dubpipe.pipeline.s5_translate import run_translate
from dubpipe.pipeline.s6_synthesize import run_synthesize
from dubpipe.pipeline.s7_align_match import run_align
from dubpipe.pipeline.s8_mix_remux import run_mix_remux
from dubpipe.utils.paths import get_manifest_path

StageHandler = Callable[[JobManifest, Path], None]


def get_default_stage_handlers(config: AppConfig) -> dict[StageName, StageHandler]:
    """Return built-in handlers for implemented pipeline stages."""

    def _ingest(manifest: JobManifest, workspace_dir: Path) -> None:
        run_ingest(manifest, workspace_dir, config)

    def _separate(manifest: JobManifest, workspace_dir: Path) -> None:
        run_separate(manifest, workspace_dir, config)

    def _transcribe(manifest: JobManifest, workspace_dir: Path) -> None:
        run_transcribe(manifest, workspace_dir, config)

    def _ref_clip(manifest: JobManifest, workspace_dir: Path) -> None:
        run_ref_clip(manifest, workspace_dir, config)

    def _translate(manifest: JobManifest, workspace_dir: Path) -> None:
        run_translate(manifest, workspace_dir, config)

    def _synthesize(manifest: JobManifest, workspace_dir: Path) -> None:
        run_synthesize(manifest, workspace_dir, config)

    def _align(manifest: JobManifest, workspace_dir: Path) -> None:
        run_align(manifest, workspace_dir, config)

    def _mix_remux(manifest: JobManifest, workspace_dir: Path) -> None:
        run_mix_remux(manifest, workspace_dir, config)

    return {
        "ingest": _ingest,
        "separate": _separate,
        "transcribe": _transcribe,
        "ref_clip": _ref_clip,
        "translate": _translate,
        "synthesize": _synthesize,
        "align": _align,
        "mix_remux": _mix_remux,
    }


class PipelineOrchestrator:
    """Executes pipeline stages sequentially with atomic manifest checkpoints."""

    def __init__(
        self,
        config: AppConfig,
        *,
        stage_handlers: Mapping[StageName, StageHandler] | None = None,
    ) -> None:
        self.config = config
        if stage_handlers is None:
            self._handlers: dict[StageName, StageHandler] = get_default_stage_handlers(config)
        else:
            self._handlers = dict(stage_handlers)

    def run(
        self,
        manifest: JobManifest,
        workspace_dir: Path,
        *,
        stop_after: StageName | None = None,
        force_stages: set[StageName] | None = None,
    ) -> JobManifest:
        if stop_after is not None and stop_after not in STAGE_ORDER:
            raise DubPipeError(f"Unknown stop_after stage: '{stop_after}'")

        workspace_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = get_manifest_path(workspace_dir)
        forced = force_stages or set()

        for stage in STAGE_ORDER:
            current_status = manifest.stage_status.get(stage, "pending")
            if current_status == "completed" and stage not in forced:
                if stop_after == stage:
                    break
                continue

            if (
                stage == "synthesize"
                and self.config.tts.require_consent_flag
                and not manifest.consent_confirmed
            ):
                raise ConsentRequiredError(
                    "Voice synthesis/cloning requires explicit consent. "
                    "Re-run with --confirm-consent or set manifest.consent_confirmed=true."
                )

            handler = self._handlers.get(stage)
            if handler is None:
                raise DubPipeError(
                    f"Stage '{stage}' handler is not registered yet "
                    "(real stage implementations arrive in PRD-02 through PRD-06)."
                )

            manifest.stage_status[stage] = "running"
            save_manifest(manifest, manifest_path)
            try:
                handler(manifest, workspace_dir)
            except AllKeysExhaustedError:
                manifest.stage_status[stage] = "paused_no_keys"
                save_manifest(manifest, manifest_path)
                raise
            except Exception:
                if manifest.stage_status.get(stage) not in ("partial", "paused_no_keys"):
                    manifest.stage_status[stage] = "failed"
                save_manifest(manifest, manifest_path)
                raise

            manifest.stage_status[stage] = "completed"
            if manifest.pause_state is not None and manifest.pause_state.paused_stage == stage:
                manifest.pause_state = None
            save_manifest(manifest, manifest_path)

            if stop_after == stage:
                break

        return manifest
