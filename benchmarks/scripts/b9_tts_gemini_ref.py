"""b9_tts_gemini_ref.py — Optional Path D: Gemini TTS preset-voice expression ceiling (no voice cloning)."""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from b4b_dub_adapt_gemini import load_gemini_api_key
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    inspect_audio_file,
    read_json,
    track_stage,
)

GEMINI_TTS_MODELS = ["gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"]
VOICE_NAME = "Charon"
OUT_DIR_V2 = OUTPUT_DIR / "ab_audio_v2"


def _synthesize_line(api_key: str, text_hi: str, acting_note: str) -> tuple[bytes, str]:
    import time

    prompt = (
        f"Act this Hindi/Hinglish Instagram mystery-reel line naturally like a Netflix India dubbing actor. "
        f"Direction: {acting_note}. Speak ONLY the line below, nothing else:\n{text_hi}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": VOICE_NAME,
                    }
                }
            },
        },
    }
    data = json.dumps(payload).encode("utf-8")
    last_err = "No attempts"
    for model_name in GEMINI_TTS_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                part = body["candidates"][0]["content"]["parts"][0]["inlineData"]
                return base64.b64decode(part["data"]), model_name
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")
                last_err = f"{model_name} HTTP {exc.code}: {err_body[:400]}"
                print(f"[b9_gemini_tts] WARNING: {last_err}")
                if exc.code in (429, 500, 503):
                    time.sleep(2.5 * (attempt + 1))
                    continue
                break
    raise RuntimeError(f"All Gemini TTS models failed. Last error: {last_err}")


def _write_pcm16_wav(path: Path, pcm_bytes: bytes, sr: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm_bytes)


def main() -> int:
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi_gemini.json"
    combined_path = OUT_DIR_V2 / "path_d_gemini_tts_ref_combined.wav"
    out_json = TELEMETRY_DIR / "b9_path_d_gemini_tts_ref.json"

    with track_stage(
        stage="b9_tts_gemini_ref",
        venv="system",
        model_id=GEMINI_TTS_MODELS[0],
        output_json=out_json,
        poll_gpu=False,
    ) as tel:
        api_key = load_gemini_api_key()
        if not api_key:
            tel.status = "blocked"
            tel.error_message = "GEMINI_API_KEY missing"
            return 2
        if not ab_hi_path.is_file():
            tel.status = "blocked"
            tel.error_message = f"Missing {ab_hi_path}"
            return 2

        OUT_DIR_V2.mkdir(parents=True, exist_ok=True)
        ab_items: list[dict[str, Any]] = read_json(ab_hi_path)
        clip_paths: list[Path] = []
        pcm_parts: list[bytes] = []
        silence_260ms = b"\x00\x00" * int(24000 * 0.26)

        models_used: list[str] = []
        for idx, item in enumerate(ab_items):
            cid = int(item["id"])
            print(f"[b9_gemini_tts] Synthesizing ceiling ref {cid} (voice={VOICE_NAME}): {item['text_hi']}")
            pcm, model_used = _synthesize_line(api_key, item["text_hi"], item.get("gemini_acting_note", "natural storytelling"))
            models_used.append(model_used)
            out_path = OUT_DIR_V2 / f"path_d_gemini_tts_ref_{cid:02d}.wav"
            _write_pcm16_wav(out_path, pcm, sr=24000)
            clip_paths.append(out_path)
            pcm_parts.append(pcm)
            if idx < len(ab_items) - 1:
                pcm_parts.append(silence_260ms)

        _write_pcm16_wav(combined_path, b"".join(pcm_parts), sr=24000)
        tel.device_used = "cpu"
        tel.model_id = ",".join(sorted(set(models_used)))
        if any(m != GEMINI_TTS_MODELS[0] for m in models_used):
            tel.fallback_used = True
            tel.fallback_reason = f"Fallback TTS model used: {tel.model_id}"
        tel.extra.update({"voice_name": VOICE_NAME, "note": "Cloud preset-voice expression ceiling (no voice cloning)"})
        tel.output_files = [inspect_audio_file(p) for p in [*clip_paths, combined_path]]
        tel.status = "ok"
        print(f"[b9_gemini_tts] Done: {combined_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
