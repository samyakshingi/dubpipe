"""Typer CLI entrypoint for DubPipe (doctor, inspect, run, resume)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.table import Table

from dubpipe.api_key_rotator.db import RotatorDB
from dubpipe.api_key_rotator.env_sync import discover_provider_keys
from dubpipe.api_key_rotator.rotator import CyclicKeyRotator
from dubpipe.config import is_env_key_present, load_config
from dubpipe.exceptions import AllKeysExhaustedError, DubPipeError
from dubpipe.models.manifest import (
    STAGE_ORDER,
    JobManifest,
    StageName,
    load_manifest,
    mark_segment_edited,
    mark_transcript_edited,
    save_manifest,
    select_ref_candidate,
    set_voice_override,
)
from dubpipe.models.quality import QualityReport
from dubpipe.models.social import InspectSummary
from dubpipe.pipeline.captioner import generate_social_caption
from dubpipe.pipeline.feedback_applier import apply_user_feedback
from dubpipe.pipeline.orchestrator import PipelineOrchestrator
from dubpipe.pipeline.worker_runner import resolve_worker_python
from dubpipe.providers.tts.voice_catalog import validate_voice_or_raise
from dubpipe.quality.syllable_estimator import estimate_aksharas, estimate_duration_and_risk
from dubpipe.utils.ffmpeg import get_binary_version
from dubpipe.utils.paths import (
    get_manifest_path,
    get_repo_root,
    get_workspace_dir,
    make_job_id,
    resolve_project_path,
)

EXIT_PAUSED_NO_KEYS = 75

app = typer.Typer(
    name="dubpipe",
    help="Local-first, provider-agnostic single-narrator video dubbing pipeline.",
    no_args_is_help=True,
)
keys_app = typer.Typer(help="Inspect and manage cyclic API key rotation state.")
app.add_typer(keys_app, name="keys")
console = Console()


def _emit_pause_and_exit(
    exc: AllKeysExhaustedError,
    job_id: str,
    *,
    as_json: bool = False,
) -> NoReturn:
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "status": "paused_no_keys",
                    "job_id": job_id,
                    "provider": exc.provider,
                    "model_pool": exc.model_pool,
                    "next_retry_at": exc.earliest_recovery,
                    "last_key_id": exc.last_key_id,
                    "reason": str(exc),
                },
                ensure_ascii=False,
            )
        )
    else:
        console.print(
            f"[yellow]Paused (paused_no_keys):[/yellow] {exc}\n"
            f"Resume after {exc.earliest_recovery or 'adding keys'} with: "
            f"dubpipe resume {job_id} --confirm-consent"
        )
    raise typer.Exit(code=EXIT_PAUSED_NO_KEYS) from exc


def _build_inspect_summary(manifest: JobManifest, ws_dir: Path) -> InspectSummary:
    out_video = manifest.artifacts.output_video_mp4 or ""
    output_exists = False
    if out_video:
        out_path = Path(out_video)
        if out_path.is_absolute():
            output_exists = out_path.is_file()
        else:
            output_exists = (ws_dir / out_video).is_file() or resolve_project_path(
                out_video
            ).is_file()

    voice_used: str | None = None
    if manifest.voice_ref is not None and manifest.voice_ref.provider_voice_id:
        voice_used = manifest.voice_ref.provider_voice_id
    elif manifest.voice_casting is not None:
        synth_tel = manifest.telemetry.get("synthesize")
        if synth_tel and synth_tel.provider == "speechify_api":
            voice_used = manifest.voice_casting.speechify_voice
        else:
            voice_used = (
                manifest.voice_casting.gemini_voice or manifest.voice_casting.speechify_voice
            )

    qc_passed: bool | None = None
    qc_warnings: list[str] = []
    if manifest.artifacts.quality_report_json:
        qr_path = ws_dir / manifest.artifacts.quality_report_json
        if qr_path.is_file():
            qr = QualityReport.model_validate_json(qr_path.read_text(encoding="utf-8"))
            qc_passed = qr.overall_passed
            qc_warnings = [
                f"{chk.name}: {chk.message}" for chk in qr.checks if chk.status in ("warn", "fail")
            ]

    caption_file = ws_dir / "social_caption.json"
    models_used = {stage: tel.model_id for stage, tel in manifest.telemetry.items() if tel.model_id}
    return InspectSummary(
        job_id=manifest.job_id,
        schema_version=manifest.schema_version,
        target_lang=manifest.target_lang,
        input_video=manifest.input_video,
        output_video=out_video,
        output_exists=output_exists,
        stage_status={stage: manifest.stage_status.get(stage, "pending") for stage in STAGE_ORDER},
        is_paused_no_keys=(
            any(v == "paused_no_keys" for v in manifest.stage_status.values())
            or manifest.pause_state is not None
        ),
        pause_state=manifest.pause_state.model_dump() if manifest.pause_state is not None else None,
        voice_used=voice_used,
        genre_archetype=(
            manifest.voice_casting.genre_tone if manifest.voice_casting is not None else None
        ),
        models_used=models_used,
        qc_passed=qc_passed,
        qc_warning_count=len(qc_warnings),
        qc_warnings=qc_warnings,
        social_caption_path=str(caption_file.resolve()) if caption_file.is_file() else None,
        segment_count=len(manifest.segments),
        segments=[
            {
                "id": seg.id,
                "start_ms": seg.start_ms,
                "end_ms": seg.end_ms,
                "source_text": seg.source_text,
                "target_text": seg.target_text,
                "emotion": seg.acting.emotion,
                "tts_status": seg.status.tts,
                "manual_override": seg.manual_override,
            }
            for seg in manifest.segments
        ],
    )


def _parse_stage_name(raw: str | None) -> StageName | None:
    if raw is None:
        return None
    if raw not in STAGE_ORDER:
        raise typer.BadParameter(
            f"Unknown stage '{raw}'. Expected one of: {', '.join(STAGE_ORDER)}"
        )
    return raw  # type: ignore[return-value]


@app.command()
def doctor(
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Force air-gapped offline mode.")
    ] = False,
) -> None:
    """Audit binaries, isolated worker venvs, API key presence (masked), and active guards."""
    cfg = load_config(config, offline=offline)
    root = get_repo_root()

    bin_table = Table(title="System Binaries")
    bin_table.add_column("Binary")
    bin_table.add_column("Status")
    bin_table.add_column("Version")
    for label, name in (
        ("ffmpeg", cfg.binaries.ffmpeg),
        ("ffprobe", cfg.binaries.ffprobe),
        ("rubberband", cfg.binaries.rubberband),
    ):
        ver = get_binary_version(name)
        bin_table.add_row(label, "OK" if ver else "MISSING", ver or "-")
    console.print(bin_table)

    venv_table = Table(title="Isolated Worker Environments")
    venv_table.add_column("Venv")
    venv_table.add_column("Status")
    venv_table.add_column("Python Path")
    venv_names = sorted(
        {
            cfg.separation.venv,
            cfg.transcription.venv,
            cfg.translation.venv,
            cfg.tts.venv,
            cfg.tts.parler_venv,
            cfg.tts.chatterbox_venv,
            "indicf5",
        }
    )
    for vname in venv_names:
        try:
            exe = resolve_worker_python(vname, cfg.execution.venvs_dir, repo_root=root)
            venv_table.add_row(vname, "OK", str(exe))
        except DubPipeError:
            venv_table.add_row(vname, "MISSING", "-")
    console.print(venv_table)

    key_env = cfg.translation.gemini_api_key_env
    key_status = "PRESENT (masked)" if is_env_key_present(key_env) else "MISSING"
    gem_specs = discover_provider_keys("gemini", quota_groups=cfg.rotator.quota_groups)
    gem_aliases = ", ".join(s.key_alias for s in gem_specs) if gem_specs else "-"

    guard_table = Table(title="Active Providers & Guards")
    guard_table.add_column("Setting")
    guard_table.add_column("Value")
    guard_table.add_row("offline_mode", str(offline))
    guard_table.add_row("allow_external_translation", str(cfg.execution.allow_external_translation))
    guard_table.add_row("allow_external_tts", str(cfg.execution.allow_external_tts))
    guard_table.add_row("translation.provider", cfg.translation.provider)
    guard_table.add_row("translation.style", cfg.translation.style)
    guard_table.add_row("translation.gemini_model", cfg.translation.gemini_model)
    guard_table.add_row(f"env:{key_env}", key_status)
    guard_table.add_row("rotator.gemini_keys", f"{len(gem_specs)} ({gem_aliases})")
    guard_table.add_row("rotator.db_path", cfg.rotator.db_path)
    guard_table.add_row("tts.provider", cfg.tts.provider)
    guard_table.add_row("tts.fallback_provider", str(cfg.tts.fallback_provider))
    guard_table.add_row("tts.venv", cfg.tts.venv)
    guard_table.add_row("separation.model", cfg.separation.model)
    console.print(guard_table)


@app.command()
def inspect(
    job_id: Annotated[str, typer.Argument(help="Job ID under workspaces directory.")],
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit pure JSON InspectSummary with no ANSI codes.")
    ] = False,
) -> None:
    """Inspect a job manifest and its per-stage status."""
    cfg = load_config(config)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    try:
        manifest = load_manifest(get_manifest_path(ws_dir))
    except DubPipeError as exc:
        if json_output:
            typer.echo(json.dumps({"status": "error", "job_id": job_id, "error": str(exc)}))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(_build_inspect_summary(manifest, ws_dir).model_dump_json(indent=2))
        return

    console.print(f"Job ID: {manifest.job_id} (schema v{manifest.schema_version})")
    console.print(f"Input: {manifest.input_video}")
    console.print(
        f"Lang: {manifest.source_lang} -> {manifest.target_lang} | style={manifest.dubbing_style}"
    )
    console.print(
        f"Consent confirmed: {manifest.consent_confirmed} | segments: {len(manifest.segments)}"
    )

    if manifest.video_meta is not None:
        vm = manifest.video_meta
        lufs_str = f"{vm.audio_lufs:.2f} LUFS" if vm.audio_lufs is not None else "n/a"
        console.print(
            f"Video: {vm.width}x{vm.height} @ {vm.fps} fps ({vm.video_codec}), "
            f"{vm.duration_ms} ms | Audio: {vm.audio_codec} {vm.audio_sample_rate} Hz "
            f"{vm.audio_channels}ch ({lufs_str})"
        )

    if manifest.separation_metrics is not None:
        sm = manifest.separation_metrics
        warn_tag = f" [yellow]WARN: {sm.warning_message}[/yellow]" if sm.bleed_warning else " OK"
        console.print(
            f"Separation ({sm.model_used}): drift={sm.max_duration_drift_ms} ms, "
            f"voc={sm.vocals_rms_dbfs:.2f} dBFS, bgm={sm.bgm_rms_dbfs:.2f} dBFS, "
            f"v/b={sm.vocal_to_bgm_ratio_db:.2f} dB, "
            f"bleed={sm.residual_vocal_bleed_ratio:.3f}{warn_tag}"
        )

    stage_table = Table(title="Stage Status")
    stage_table.add_column("Stage")
    stage_table.add_column("Status")
    stage_table.add_column("Device")
    stage_table.add_column("VRAM (MB)")
    stage_table.add_column("RAM (MB)")
    stage_table.add_column("Elapsed (s)")
    for stage in STAGE_ORDER:
        tel = manifest.telemetry.get(stage)
        stage_table.add_row(
            stage,
            manifest.stage_status.get(stage, "pending"),
            tel.device_used if tel and tel.device_used else "-",
            f"{tel.peak_vram_mb:.1f}" if tel and tel.peak_vram_mb is not None else "-",
            f"{tel.peak_ram_mb:.1f}" if tel and tel.peak_ram_mb is not None else "-",
            f"{tel.elapsed_sec:.2f}" if tel else "-",
        )
    console.print(stage_table)

    if manifest.segments:
        has_translations = any(seg.target_text for seg in manifest.segments)
        has_tts = any(seg.actual_ms is not None or seg.tts_wav for seg in manifest.segments)
        seg_table = Table(title="Segments (ASR + Prosody + Translation + TTS)")
        seg_table.add_column("ID")
        seg_table.add_column("Window (ms)")
        seg_table.add_column("RMS")
        seg_table.add_column("F0")
        seg_table.add_column("Conf")
        seg_table.add_column("Source")
        if has_translations:
            seg_table.add_column("Target")
            seg_table.add_column("Acting")
            seg_table.add_column("Aksh")
        if has_tts:
            seg_table.add_column("TTS")
            seg_table.add_column("Actual/Ratio")
        if any(seg.solved_start_ms is not None for seg in manifest.segments):
            seg_table.add_column("Solved/Stretch")
        for seg in manifest.segments:
            rms_s = (
                f"{seg.prosody.rms_dbfs:.1f}"
                if seg.prosody and seg.prosody.rms_dbfs is not None
                else "-"
            )
            f0_s = (
                f"{seg.prosody.f0_median_hz:.0f}Hz"
                if seg.prosody and seg.prosody.f0_median_hz is not None
                else "-"
            )
            conf = seg.asr_confidence if seg.asr_confidence is not None else seg.avg_logprob
            flag = ""
            if (conf is not None and conf < -0.7) or (
                seg.no_speech_prob is not None and seg.no_speech_prob > 0.5
            ):
                flag = " [yellow]LOW[/yellow]"
            conf_s = f"{conf:.2f}{flag}" if conf is not None else "-"
            row = [
                str(seg.id),
                f"{seg.start_ms}-{seg.end_ms}",
                rms_s,
                f0_s,
                conf_s,
                seg.source_text[:60],
            ]
            if has_translations:
                ovr = " [cyan]*M*[/cyan]" if seg.manual_override else ""
                exag = (
                    f"{seg.acting.exaggeration:.2f}" if seg.acting.exaggeration is not None else "-"
                )
                aksh_val = seg.estimated_aksharas
                aksh_s = str(aksh_val) if aksh_val is not None else "-"
                if aksh_val is not None:
                    risk = estimate_duration_and_risk(
                        aksh_val, seg.end_ms - seg.start_ms, max_stretch=cfg.alignment.max_stretch
                    )
                    if risk["overflow_risk"]:
                        aksh_s += " [yellow]OVF[/yellow]"
                row.extend(
                    [
                        (seg.target_text or "-")[:60] + ovr,
                        f"{seg.acting.emotion} ({exag})",
                        aksh_s,
                    ]
                )
            if has_tts:
                slot_ms = max(1, seg.end_ms - seg.start_ms)
                act_s = (
                    f"{seg.actual_ms}ms ({seg.actual_ms / slot_ms:.2f}x)"
                    if seg.actual_ms is not None
                    else "-"
                )
                row.extend([seg.status.tts, act_s])
            if any(s.solved_start_ms is not None for s in manifest.segments):
                slv_s = (
                    f"{seg.solved_start_ms}ms ({seg.stretch_ratio:.2f}x)"
                    if seg.solved_start_ms is not None and seg.stretch_ratio is not None
                    else "-"
                )
                row.append(slv_s)
            seg_table.add_row(*row)
        console.print(seg_table)

    if manifest.artifacts.output_video_mp4:
        console.print(f"Output Video: {manifest.artifacts.output_video_mp4}")

    if manifest.artifacts.quality_report_json:
        qr_path = ws_dir / manifest.artifacts.quality_report_json
        if qr_path.is_file():
            qr = QualityReport.model_validate_json(qr_path.read_text(encoding="utf-8"))
            badge = "[green]PASS[/green]" if qr.overall_passed else "[red]FAIL[/red]"
            console.print(f"Quality Report: {badge} ({qr.summary})")
            qc_table = Table(title="QC Checks (12)")
            qc_table.add_column("Check")
            qc_table.add_column("Sev")
            qc_table.add_column("Status")
            qc_table.add_column("Detail")
            for chk in qr.checks:
                qc_table.add_row(chk.name, chk.severity, chk.status.upper(), chk.message[:72])
            console.print(qc_table)

    if manifest.voice_ref is not None:
        vr = manifest.voice_ref
        console.print(
            f"Voice Ref ({vr.tier_used or 'default'}): {vr.selected_path} "
            f"({vr.duration_ms} ms, peak={vr.peak_dbfs} dBFS)\n"
            f"  Transcript: {vr.selected_transcript}"
        )
        if vr.candidates:
            cand_table = Table(title="Reference Clip Candidates")
            cand_table.add_column("#")
            cand_table.add_column("Score")
            cand_table.add_column("Window (ms)")
            cand_table.add_column("SNR")
            cand_table.add_column("Peak")
            cand_table.add_column("Transcript")
            for cand in vr.candidates:
                cand_table.add_row(
                    str(cand.index),
                    f"{cand.score:.1f}",
                    f"{cand.start_ms}-{cand.end_ms}",
                    f"{cand.snr_db:.1f}dB" if cand.snr_db is not None else "-",
                    f"{cand.peak_dbfs:.2f}" if cand.peak_dbfs is not None else "-",
                    cand.transcript[:70],
                )
            console.print(cand_table)


@app.command()
def run(
    input_video: Annotated[Path, typer.Argument(help="Input video path.")],
    target_lang: Annotated[str, typer.Option("--target-lang", help="Target language code.")] = "hi",
    style: Annotated[str | None, typer.Option("--style", help="Dubbing style override.")] = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Force air-gapped offline mode.")
    ] = False,
    job_id: Annotated[str | None, typer.Option("--job-id", help="Explicit job identifier.")] = None,
    stop_after: Annotated[
        str | None, typer.Option("--stop-after", help="Stop after given stage.")
    ] = None,
    confirm_consent: Annotated[
        bool, typer.Option("--confirm-consent", help="Confirm voice cloning/synthesis consent.")
    ] = False,
    voice: Annotated[
        str | None, typer.Option("--voice", help="Pin an approved voice from voice_catalog.yaml.")
    ] = None,
    uniform_model: Annotated[
        bool | None,
        typer.Option(
            "--uniform-model/--allow-mixed-models",
            help="Require a single TTS model across the entire reel.",
        ),
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Create a job manifest and execute the pipeline."""
    cfg = load_config(config, offline=offline)
    if uniform_model is not None:
        cfg.tts.require_uniform_model = uniform_model
    canonical_voice: str | None = None
    if voice is not None:
        try:
            canonical_voice = validate_voice_or_raise(cfg.tts.provider, voice)
        except DubPipeError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=2) from exc

    stop_stage = _parse_stage_name(stop_after)
    resolved_video = input_video.resolve()
    jid = job_id or make_job_id(resolved_video)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), jid)

    manifest = JobManifest(
        job_id=jid,
        input_video=str(resolved_video),
        target_lang=target_lang,
        dubbing_style=style or cfg.translation.style,
        consent_confirmed=confirm_consent,
    )
    if canonical_voice is not None:
        set_voice_override(manifest, canonical_voice, cfg.tts.provider)
    save_manifest(manifest, get_manifest_path(ws_dir))

    orchestrator = PipelineOrchestrator(cfg)
    try:
        orchestrator.run(manifest, ws_dir, stop_after=stop_stage)
    except AllKeysExhaustedError as exc:
        _emit_pause_and_exit(exc, jid, as_json=False)
    except DubPipeError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"Job '{jid}' completed through '{stop_stage or STAGE_ORDER[-1]}'.")


@app.command()
def resume(
    job_id: Annotated[str, typer.Argument(help="Existing job ID to resume.")],
    offline: Annotated[
        bool, typer.Option("--offline", help="Force air-gapped offline mode.")
    ] = False,
    stop_after: Annotated[
        str | None, typer.Option("--stop-after", help="Stop after given stage.")
    ] = None,
    force_stage: Annotated[
        list[str] | None, typer.Option("--force-stage", help="Re-run specified stage(s).")
    ] = None,
    confirm_consent: Annotated[
        bool, typer.Option("--confirm-consent", help="Confirm voice cloning/synthesis consent.")
    ] = False,
    voice: Annotated[
        str | None, typer.Option("--voice", help="Pin an approved voice from voice_catalog.yaml.")
    ] = None,
    uniform_model: Annotated[
        bool | None,
        typer.Option(
            "--uniform-model/--allow-mixed-models",
            help="Require a single TTS model across the entire reel.",
        ),
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Resume a previously created job from its persisted manifest."""
    cfg = load_config(config, offline=offline)
    if uniform_model is not None:
        cfg.tts.require_uniform_model = uniform_model
    canonical_voice: str | None = None
    if voice is not None:
        try:
            canonical_voice = validate_voice_or_raise(cfg.tts.provider, voice)
        except DubPipeError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=2) from exc

    stop_stage = _parse_stage_name(stop_after)
    forced_set: set[StageName] = set()
    for raw_stage in force_stage or []:
        parsed = _parse_stage_name(raw_stage)
        if parsed is not None:
            forced_set.add(parsed)

    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    try:
        manifest = load_manifest(get_manifest_path(ws_dir))
        dirty = False
        if confirm_consent:
            manifest.consent_confirmed = True
            dirty = True
        if canonical_voice is not None:
            set_voice_override(manifest, canonical_voice, cfg.tts.provider)
            dirty = True
        if dirty:
            save_manifest(manifest, get_manifest_path(ws_dir))
        orchestrator = PipelineOrchestrator(cfg)
        orchestrator.run(manifest, ws_dir, stop_after=stop_stage, force_stages=forced_set)
    except AllKeysExhaustedError as exc:
        _emit_pause_and_exit(exc, job_id, as_json=False)
    except DubPipeError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"Job '{job_id}' resumed through '{stop_stage or STAGE_ORDER[-1]}'.")


@app.command("edit-transcript")
def edit_transcript(
    job_id: Annotated[str, typer.Argument(help="Existing job ID.")],
    seg: Annotated[int, typer.Option("--seg", help="1-based segment ID to edit.")],
    text: Annotated[str, typer.Option("--text", help="Corrected English source text.")],
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Correct a segment's English transcript and mark dependent downstream stages stale."""
    cfg = load_config(config)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    manifest_path = get_manifest_path(ws_dir)
    try:
        manifest = load_manifest(manifest_path)
        updated = mark_transcript_edited(manifest, seg, text)
        save_manifest(manifest, manifest_path)
    except DubPipeError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"Updated segment {updated.id}: {updated.source_text}")


@app.command("select-ref")
def select_ref(
    job_id: Annotated[str, typer.Argument(help="Existing job ID.")],
    candidate: Annotated[int, typer.Option("--candidate", help="1-based candidate index.")],
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Manually switch the selected reference clip candidate and stale downstream synthesis."""
    cfg = load_config(config)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    manifest_path = get_manifest_path(ws_dir)
    try:
        manifest = load_manifest(manifest_path)
        vr = select_ref_candidate(manifest, candidate, ws_dir)
        save_manifest(manifest, manifest_path)
    except DubPipeError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"Selected candidate #{candidate}: {vr.selected_path} ({vr.duration_ms} ms) — "
        f"{vr.selected_transcript}"
    )


@app.command("edit-segment")
def edit_segment(
    job_id: Annotated[str, typer.Argument(help="Existing job ID.")],
    seg: Annotated[int, typer.Option("--seg", help="1-based segment ID to edit.")],
    text: Annotated[
        str | None, typer.Option("--text", help="New target Hindi/Hinglish text.")
    ] = None,
    emotion: Annotated[str | None, typer.Option("--emotion", help="Acting emotion label.")] = None,
    exaggeration: Annotated[
        float | None, typer.Option("--exaggeration", help="TTS emotion intensity (0.25..1.5).")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Override a segment's target text and/or acting cues, marking downstream stages stale."""
    if text is None and emotion is None and exaggeration is None:
        console.print(
            "[red]Error:[/red] Provide at least one of --text, --emotion, --exaggeration."
        )
        raise typer.Exit(code=1)

    cfg = load_config(config)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    manifest_path = get_manifest_path(ws_dir)
    try:
        manifest = load_manifest(manifest_path)
        est_ak = estimate_aksharas(text, manifest.target_lang) if text is not None else None
        updated = mark_segment_edited(
            manifest,
            seg,
            text,
            emotion=emotion,
            exaggeration=exaggeration,
            estimated_aksharas=est_ak,
        )
        save_manifest(manifest, manifest_path)
    except DubPipeError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"Updated segment {updated.id} (manual_override={updated.manual_override}): "
        f"text={updated.target_text!r} emotion={updated.acting.emotion} "
        f"exaggeration={updated.acting.exaggeration}"
    )


@app.command("caption")
def caption_cmd(
    job_id: Annotated[str, typer.Argument(help="Existing job ID with Stage 5 target_text.")],
    brand_tone: Annotated[
        str | None, typer.Option("--brand-tone", help="Optional brand voice/tone prompt.")
    ] = None,
    max_hashtags: Annotated[
        int, typer.Option("--max-hashtags", help="Maximum number of normalized hashtags.")
    ] = 10,
    offline: Annotated[
        bool, typer.Option("--offline", help="Disable external Gemini API access.")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit pure JSON SocialCaption payload.")
    ] = False,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Generate and save social_caption.json via the shared Gemini api_key_rotator."""
    cfg = load_config(config, offline=offline)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    try:
        manifest = load_manifest(get_manifest_path(ws_dir))
        result = generate_social_caption(
            manifest,
            ws_dir,
            cfg,
            brand_tone=brand_tone,
            max_hashtags=max_hashtags,
        )
    except AllKeysExhaustedError as exc:
        _emit_pause_and_exit(exc, job_id, as_json=json_output)
    except DubPipeError as exc:
        if json_output:
            typer.echo(json.dumps({"status": "error", "job_id": job_id, "error": str(exc)}))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(result.model_dump_json(indent=2))
    else:
        console.print(f"[green]Saved social_caption.json[/green] ({result.model_used}):")
        console.print(f"Headline: {result.headline}")
        console.print(result.full_caption_text)


@app.command("apply-feedback")
def apply_feedback_cmd(
    job_id: Annotated[str, typer.Argument(help="Existing job ID to patch.")],
    note: Annotated[
        str, typer.Option("--note", help="Direct syntax ('2: text' / 'voice: Orus') or NL note.")
    ],
    offline: Annotated[
        bool, typer.Option("--offline", help="Disable external Gemini fallback.")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit pure JSON FeedbackPatch payload.")
    ] = False,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Apply direct or natural-language edits to a job manifest surgically."""
    cfg = load_config(config, offline=offline)
    ws_dir = get_workspace_dir(resolve_project_path(cfg.execution.workspaces_dir), job_id)
    try:
        manifest = load_manifest(get_manifest_path(ws_dir))
        patch = apply_user_feedback(manifest, ws_dir, note, cfg)
    except AllKeysExhaustedError as exc:
        _emit_pause_and_exit(exc, job_id, as_json=json_output)
    except DubPipeError as exc:
        if json_output:
            typer.echo(json.dumps({"status": "error", "job_id": job_id, "error": str(exc)}))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(patch.model_dump_json(indent=2))
    else:
        console.print(
            f"Applied feedback (mode={patch.mode}): {patch.change_summary} "
            f"| invalidated={patch.stages_invalidated}"
        )


@app.command("providers")
def list_providers_cmd(
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Preview air-gapped offline guard state.")
    ] = False,
) -> None:
    """List registered local and opt-in cloud providers with guard status and languages."""
    from dubpipe.config import validate_provider_allowed
    from dubpipe.exceptions import ExternalAPIBlockedError
    from dubpipe.providers.registry import create_default_registry

    cfg = load_config(config, offline=offline)
    reg = create_default_registry(cfg)
    table = Table(title="DubPipe Providers")
    for col in ("Name", "Kind", "Scope", "Active", "Status", "Languages", "License / Notes"):
        table.add_column(col)

    for desc in reg.list_providers():
        is_active = (
            desc.name == cfg.translation.provider
            if desc.kind == "translator"
            else desc.name == cfg.tts.provider
        )
        try:
            validate_provider_allowed(desc, cfg)
            status = "[green]allowed[/green]"
        except ExternalAPIBlockedError:
            status = "[yellow]blocked[/yellow]"
        table.add_row(
            desc.name,
            desc.kind,
            "cloud" if desc.is_external else "local",
            "yes" if is_active else "-",
            status,
            ",".join(desc.supported_langs),
            desc.license_note,
        )
    console.print(table)


@keys_app.command("status")
def keys_status(
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
    log_limit: Annotated[
        int, typer.Option("--logs", help="Number of recent usage log entries to show.")
    ] = 15,
) -> None:
    """Sync env keys (fingerprints only) and display key health, quotas, and active leases."""
    cfg = load_config(config)
    rotator = CyclicKeyRotator.from_config(cfg)
    snap = rotator.db.get_status_snapshot(log_limit=log_limit)

    key_table = Table(title=f"API Keys ({rotator.db.db_path})")
    key_table.add_column("ID")
    key_table.add_column("Provider")
    key_table.add_column("Alias")
    key_table.add_column("FP (SHA-256)")
    key_table.add_column("Quota Group")
    key_table.add_column("Status")
    key_table.add_column("Last Error")
    for k in snap.keys:
        key_table.add_row(
            str(k["id"]),
            str(k["provider"]),
            str(k["key_alias"]),
            str(k["fp_prefix"]),
            str(k["quota_group"] or "-"),
            str(k["status"]),
            str(k["last_error_code"] or "-"),
        )
    console.print(key_table)

    quota_table = Table(title="Per-Key / Per-Model Quotas")
    quota_table.add_column("Alias")
    quota_table.add_column("Model")
    quota_table.add_column("Status")
    quota_table.add_column("Req")
    quota_table.add_column("Tok")
    quota_table.add_column("Errs")
    quota_table.add_column("Cooldown / Reset (UTC)")
    for q in snap.quotas:
        until = q["cooldown_until"] or q["daily_reset_at"] or "-"
        quota_table.add_row(
            str(q["key_alias"]),
            str(q["model_name"]),
            str(q["status"]),
            str(q["requests_today"]),
            str(q["tokens_today"]),
            str(q["consecutive_errors"]),
            str(until)[:19],
        )
    console.print(quota_table)

    lease_table = Table(title="Active Leases")
    lease_table.add_column("Lease")
    lease_table.add_column("Alias")
    lease_table.add_column("Worker")
    lease_table.add_column("Model")
    lease_table.add_column("Expires (UTC)")
    for lease in snap.active_leases:
        lease_table.add_row(
            str(lease["lease_id"])[:10],
            str(lease["key_alias"]),
            str(lease["worker_id"]),
            str(lease["model_name"]),
            str(lease["expires_at"])[:19],
        )
    console.print(lease_table)

    if snap.recent_logs:
        log_table = Table(title="Recent Usage Logs")
        log_table.add_column("Time (UTC)")
        log_table.add_column("Alias")
        log_table.add_column("Job")
        log_table.add_column("Model")
        log_table.add_column("Outcome")
        log_table.add_column("HTTP")
        log_table.add_column("Latency")
        for row in snap.recent_logs:
            log_table.add_row(
                str(row["created_at"])[:19],
                str(row["key_alias"] or "-"),
                str(row["job_id"] or "-"),
                str(row["model_name"]),
                str(row["outcome"]),
                str(row["http_status"] or "-"),
                f"{row['latency_ms']}ms" if row["latency_ms"] is not None else "-",
            )
        console.print(log_table)


@keys_app.command("reset")
def keys_reset(
    alias_or_id: Annotated[str, typer.Argument(help="Key alias (e.g. GEMINI_API_KEY) or ID.")],
    model: Annotated[
        str | None, typer.Option("--model", help="Optional model bucket to reset only.")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", help="Path to YAML config file.")
    ] = None,
) -> None:
    """Manually reset an INVALID, BILLING_EXHAUSTED, EXHAUSTED, or COOLDOWN key back to ACTIVE."""
    cfg = load_config(config)
    db = RotatorDB(resolve_project_path(cfg.rotator.db_path))
    ok = db.reset_key(alias_or_id, model_name=model)
    if not ok:
        console.print(f"[red]Error:[/red] Key '{alias_or_id}' not found in '{db.db_path}'.")
        raise typer.Exit(code=1)
    scope_desc = f"model='{model}'" if model else "all buckets"
    console.print(f"Reset key '{alias_or_id}' ({scope_desc}) to ACTIVE.")
