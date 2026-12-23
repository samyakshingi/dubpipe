"""Mock subprocess worker used strictly inside tests/test_worker_runner.py."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--response", required=True)
    args = parser.parse_args()

    req = json.loads(Path(args.request).read_text(encoding="utf-8"))
    mode = req.get("payload", {}).get("mode", "ok")
    res_path = Path(args.response)
    res_path.parent.mkdir(parents=True, exist_ok=True)

    if mode == "nonzero":
        sys.stderr.write("simulated worker crash\n")
        return 3

    if mode == "error":
        response = {
            "status": "error",
            "device_used": "cpu",
            "fallback_used": False,
            "fallback_reason": None,
            "peak_vram_mb": None,
            "peak_ram_mb": 42.0,
            "elapsed_sec": 0.01,
            "artifacts": {},
            "payload": {},
            "error_message": "simulated worker error status",
        }
        res_path.write_text(json.dumps(response, indent=2) + "\n", encoding="utf-8")
        return 0

    response = {
        "status": "ok",
        "device_used": "cpu",
        "fallback_used": True,
        "fallback_reason": "test fallback",
        "peak_vram_mb": None,
        "peak_ram_mb": 55.5,
        "elapsed_sec": 0.02,
        "artifacts": {"dummy_wav": str(Path(req["workspace_dir"]) / "out.wav")},
        "payload": {"echo": req.get("payload", {}), "job_id": req["job_id"]},
        "error_message": None,
    }
    res_path.write_text(json.dumps(response, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
