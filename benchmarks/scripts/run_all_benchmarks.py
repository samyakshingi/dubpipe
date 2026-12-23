"""run_all_benchmarks.py — Sequential subprocess runner for PRD-00 benchmarks."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    TEST_REEL_PATH,
    ensure_output_dirs,
    get_worker_python,
    read_json,
    write_json,
)

STEPS: list[dict[str, Any]] = [
    {"id": "b0", "script": "b0_preflight_audit.py", "venv": None, "json": "b0_preflight.json", "depends_on": []},
    {"id": "b1", "script": "b1_demux.py", "venv": None, "json": "b1_demux.json", "depends_on": ["b0"]},
    {"id": "b2", "script": "b2_separate.py", "venv": "sep", "json": "b2_separate.json", "depends_on": ["b1"]},
    {"id": "b3", "script": "b3_transcribe_ref.py", "venv": "asr_nllb", "json": "b3_transcribe.json", "depends_on": ["b2"]},
    {"id": "b4", "script": "b4_translate_nllb.py", "venv": "asr_nllb", "json": "b4_translate.json", "depends_on": ["b3"]},
    {"id": "b5", "script": "b5_tts_path_a_indicf5.py", "venv": "indicf5", "json": "b5_path_a_indicf5.json", "depends_on": ["b3", "b4"]},
    {"id": "b6", "script": "b6_tts_path_b1_parler.py", "venv": "parler", "json": "b6_path_b1_parler.json", "depends_on": ["b4"]},
    {"id": "b7", "script": "b7_tts_path_b2_chatterbox.py", "venv": "chatterbox", "json": "b7_path_b2_chatterbox.json", "depends_on": ["b3", "b6"]},
]


def _format_val(val: Any) -> str:
    if val is None or val == "":
        return "-"
    return str(val)


def _print_markdown_summary(summary: dict[str, Any]) -> None:
    print("\n## PRD-00 Benchmark Summary")
    print("| Stage | Venv | Status | Device | Fallback | Peak VRAM (MB) | Peak RAM (MB) | Wall Time (s) | Notes |")
    print("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for stage_data in summary["stages"]:
        extra = stage_data.get("extra") or {}
        notes_parts = []
        if stage_data.get("fallback_reason"):
            notes_parts.append(str(stage_data["fallback_reason"])[:80])
        if stage_data.get("error_message"):
            notes_parts.append(str(stage_data["error_message"]).splitlines()[0][:80])
        if extra.get("peak_gpu_used_nvidia_smi_mb") and stage_data.get("peak_vram_mb") in (None, 0, 0.0):
            notes_parts.append(f"nvidia-smi={extra['peak_gpu_used_nvidia_smi_mb']}MB")
        notes = "; ".join(notes_parts) if notes_parts else "-"
        print(
            f"| {stage_data.get('stage', '-')} "
            f"| {stage_data.get('venv', '-')} "
            f"| {stage_data.get('status', '-')} "
            f"| {_format_val(stage_data.get('device_used'))} "
            f"| {_format_val(stage_data.get('fallback_used'))} "
            f"| {_format_val(stage_data.get('peak_vram_mb'))} "
            f"| {_format_val(stage_data.get('peak_ram_mb'))} "
            f"| {_format_val(stage_data.get('elapsed_sec'))} "
            f"| {notes} |"
        )
    print(f"\nTotal wall time: {summary['total_elapsed_sec']}s")
    print(f"Summary JSON: {OUTPUT_DIR / 'benchmark_summary.json'}")


def _aggregate_summary(statuses: dict[str, str], total_elapsed_sec: float) -> dict[str, Any]:
    stages: list[dict[str, Any]] = []
    for step in STEPS:
        tel_path = TELEMETRY_DIR / step["json"]
        if tel_path.is_file():
            stages.append(read_json(tel_path))
        else:
            stages.append(
                {
                    "stage": step["script"].removesuffix(".py"),
                    "venv": step["venv"] or "system",
                    "status": statuses.get(step["id"], "skipped"),
                    "device_used": None,
                    "fallback_used": False,
                    "fallback_reason": None,
                    "peak_vram_mb": None,
                    "peak_ram_mb": None,
                    "elapsed_sec": None,
                    "output_files": [],
                    "error_message": "Telemetry file not produced",
                }
            )
    env_versions_path = OUTPUT_DIR / "env_versions.json"
    summary: dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "input_reel": str(TEST_REEL_PATH),
        "input_reel_exists": TEST_REEL_PATH.is_file(),
        "total_elapsed_sec": round(total_elapsed_sec, 2),
        "env_versions_file": str(env_versions_path) if env_versions_path.is_file() else None,
        "stages": stages,
    }
    write_json(OUTPUT_DIR / "benchmark_summary.json", summary)
    return summary


def main() -> int:
    ensure_output_dirs()
    t_total = time.perf_counter()
    statuses: dict[str, str] = {}

    for step in STEPS:
        step_id = step["id"]
        deps = step["depends_on"]
        blocked_deps = [d for d in deps if statuses.get(d) != "ok"]
        if blocked_deps:
            print(f"[runner] Skipping {step_id} ({step['script']}) — unmet dependencies: {blocked_deps}")
            statuses[step_id] = "skipped"
            continue

        if step_id == "b1" and not TEST_REEL_PATH.is_file():
            print(f"[runner] ERROR: Missing {TEST_REEL_PATH}. Place a 30-60s English reel there and re-run.")
            statuses[step_id] = "blocked"
            continue

        python_exe = Path(sys.executable) if step["venv"] is None else get_worker_python(step["venv"])
        script_path = SCRIPTS_DIR / step["script"]
        tel_path = TELEMETRY_DIR / step["json"]

        if not python_exe.is_file():
            msg = f"Worker python not found: {python_exe}"
            print(f"[runner] ERROR: {msg}")
            write_json(
                tel_path,
                {
                    "stage": step["script"].removesuffix(".py"),
                    "venv": step["venv"] or "system",
                    "model_id": "missing_venv",
                    "status": "error",
                    "device_used": None,
                    "fallback_used": False,
                    "fallback_reason": None,
                    "peak_vram_mb": None,
                    "peak_ram_mb": None,
                    "elapsed_sec": 0.0,
                    "output_files": [],
                    "error_message": msg,
                },
            )
            statuses[step_id] = "error"
            continue

        print(f"\n[runner] === Running {step_id}: {step['script']} (venv={step['venv'] or 'system'}) ===")
        proc = subprocess.run([str(python_exe), str(script_path)], check=False)

        if tel_path.is_file():
            data = read_json(tel_path)
            statuses[step_id] = data.get("status", "ok" if proc.returncode == 0 else "error")
        else:
            statuses[step_id] = "ok" if proc.returncode == 0 else "error"
            if proc.returncode != 0:
                write_json(
                    tel_path,
                    {
                        "stage": step["script"].removesuffix(".py"),
                        "venv": step["venv"] or "system",
                        "model_id": "unknown",
                        "status": "error",
                        "device_used": None,
                        "fallback_used": False,
                        "fallback_reason": None,
                        "peak_vram_mb": None,
                        "peak_ram_mb": None,
                        "elapsed_sec": 0.0,
                        "output_files": [],
                        "error_message": f"Process exited with code {proc.returncode} without writing telemetry JSON.",
                    },
                )

        print(f"[runner] {step_id} finished: exit={proc.returncode}, status={statuses[step_id]}")

    summary = _aggregate_summary(statuses, time.perf_counter() - t_total)
    _print_markdown_summary(summary)

    # Exit non-zero if reel missing or core pipeline failed (b5 blocked is expected when HF_TOKEN missing)
    if not TEST_REEL_PATH.is_file():
        return 2
    core_ok = all(statuses.get(s) == "ok" for s in ("b0", "b1", "b2", "b3", "b4"))
    any_tts_ok = statuses.get("b5") == "ok" or statuses.get("b7") == "ok"
    return 0 if (core_ok and any_tts_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
