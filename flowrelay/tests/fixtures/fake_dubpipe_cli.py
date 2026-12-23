"""Offline fake DubPipe CLI fixture for testing FlowRelay subprocess client and queue."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _append_log(entry: dict) -> None:
    log_path = os.environ.get("FAKE_DUBPIPE_LOG_FILE")
    if not log_path:
        return
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _load_state() -> dict:
    sf = os.environ.get("FAKE_DUBPIPE_STATE_FILE")
    if not sf or not Path(sf).is_file():
        return {}
    return json.loads(Path(sf).read_text(encoding="utf-8"))


def _save_state(state: dict) -> None:
    sf = os.environ.get("FAKE_DUBPIPE_STATE_FILE")
    if sf:
        Path(sf).write_text(json.dumps(state), encoding="utf-8")


def _get_job_id(argv: list[str]) -> str:
    if "--job-id" in argv:
        idx = argv.index("--job-id")
        if idx + 1 < len(argv):
            return argv[idx + 1]
    if len(argv) >= 2:
        return argv[1]
    return "unknown_job"


def main() -> int:
    start_ts = time.monotonic()
    argv = sys.argv[1:]
    cmd = argv[0] if argv else ""
    mode = os.environ.get("FAKE_DUBPIPE_MODE", "ok")
    sleep_sec = float(os.environ.get("FAKE_DUBPIPE_SLEEP_SEC", "0"))
    ws_dir = Path(os.environ.get("FAKE_DUBPIPE_WS_DIR", "workspaces"))
    out_dir = Path(os.environ.get("FAKE_DUBPIPE_OUT_DIR", "outputs"))
    out_dir.mkdir(parents=True, exist_ok=True)

    state = _load_state()
    job_id = _get_job_id(argv)

    def _finish(rc: int) -> int:
        _append_log(
            {
                "cmd": cmd,
                "job_id": job_id,
                "argv": argv,
                "rc": rc,
                "start_ts": start_ts,
                "end_ts": time.monotonic(),
            }
        )
        return rc

    if mode == "hang":
        time.sleep(10.0)
        return _finish(0)

    if mode == "error_secret":
        sys.stderr.write(
            "API failure AIzaSyFAKE_SECRET_1234567890 Authorization: Bearer super_secret_token\n"
        )
        return _finish(1)

    if sleep_sec > 0 and cmd in ("run", "resume"):
        time.sleep(sleep_sec)

    if cmd == "run":
        jdir = ws_dir / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "manifest.json").write_text(json.dumps({"job_id": job_id}), encoding="utf-8")
        if mode == "pause_dub_once" and not state.get(f"dub_paused_{job_id}"):
            state[f"dub_paused_{job_id}"] = True
            _save_state(state)
            sys.stderr.write("Paused: daily quota exhausted\n")
            return _finish(75)
        (out_dir / f"{job_id}.mp4").write_bytes(b"FAKE_MP4_DATA_" + job_id.encode("utf-8"))
        sys.stdout.write(f"Job '{job_id}' completed.\n")
        return _finish(0)

    if cmd == "resume":
        jdir = ws_dir / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "manifest.json").write_text(json.dumps({"job_id": job_id}), encoding="utf-8")
        if mode == "exit_75":
            return _finish(75)
        (out_dir / f"{job_id}.mp4").write_bytes(b"FAKE_MP4_RESUMED_" + job_id.encode("utf-8"))
        sys.stdout.write(f"Job '{job_id}' resumed.\n")
        return _finish(0)

    if cmd == "inspect":
        out_mp4 = out_dir / f"{job_id}.mp4"
        is_paused = (
            mode == "pause_dub_once"
            and bool(state.get(f"dub_paused_{job_id}"))
            and not out_mp4.is_file()
        )
        payload = {
            "job_id": job_id,
            "schema_version": "2.1",
            "target_lang": "hi",
            "input_video": "raw.mp4",
            "output_video": str(out_mp4),
            "output_exists": out_mp4.is_file(),
            "stage_status": {
                "synthesize": "paused_no_keys" if is_paused else "completed",
                "mix_remux": "pending" if is_paused else "completed",
            },
            "is_paused_no_keys": is_paused,
            "pause_state": (
                {
                    "paused_stage": "synthesize",
                    "next_retry_at": os.environ.get(
                        "FAKE_RETRY_AT", "2020-01-01T00:00:00+00:00"
                    ),
                    "reason": "quota",
                }
                if is_paused
                else None
            ),
            "voice_used": "gemini_preset_fenrir",
            "genre_archetype": "mystery_suspense",
            "models_used": {"translate": "gemini-3.8-flash", "synthesize": "gemini-3.8-flash-tts"},
            "qc_passed": True,
            "qc_warning_count": 0,
            "qc_warnings": [],
            "social_caption_path": None,
            "segment_count": 2,
            "segments": [],
        }
        sys.stdout.write(json.dumps(payload))
        return _finish(0)

    if cmd == "caption":
        if mode == "exit_75" or (
            mode == "pause_caption_once" and not state.get(f"cap_paused_{job_id}")
        ):
            state[f"cap_paused_{job_id}"] = True
            _save_state(state)
            sys.stdout.write(
                json.dumps(
                    {
                        "status": "paused_no_keys",
                        "job_id": job_id,
                        "next_retry_at": os.environ.get(
                            "FAKE_RETRY_AT", "2020-01-01T00:00:00+00:00"
                        ),
                        "reason": "quota exhausted",
                    }
                )
            )
            return _finish(75)
        sys.stdout.write(
            json.dumps(
                {
                    "job_id": job_id,
                    "target_lang": "hi",
                    "headline": "Fake Viral Hook",
                    "caption": "Ye reel end tak dekho! Follow for part 2!",
                    "hashtags": ["#HinglishReels", "#StoryTime"],
                    "full_caption_text": "Ye reel end tak dekho!\n\n#HinglishReels #StoryTime",
                    "virality_score": 8.7,
                    "confidence_score": 0.94,
                    "model_used": "gemini-3.5-flash",
                    "generated_at_utc": "2026-12-23T00:00:00+00:00",
                }
            )
        )
        return _finish(0)

    if cmd == "apply-feedback":
        sys.stdout.write(
            json.dumps(
                {
                    "mode": "llm",
                    "voice_override": "Orus",
                    "segment_edits": [{"segment_id": 2, "new_target_text": "नया लाइन।"}],
                    "change_summary": "Switched to Orus and tightened segment 2.",
                    "stages_invalidated": ["synthesize", "align", "mix_remux"],
                    "model_used": "gemini-3.5-flash",
                }
            )
        )
        return _finish(0)

    sys.stderr.write(f"Unknown fake command: {cmd}\n")
    return _finish(2)


if __name__ == "__main__":
    raise SystemExit(main())
