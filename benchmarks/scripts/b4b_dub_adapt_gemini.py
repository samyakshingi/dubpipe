"""b4b_dub_adapt_gemini.py — Opt-in Phase-0 cinematic Hinglish dubbing adaptation via Gemini API.

Reads GEMINI_API_KEY from environment or project .env (never prints or writes the key).
Leaves the offline NLLB-200 baseline (b4_translate_nllb.py) untouched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    OUTPUT_DIR,
    PROJECT_ROOT,
    TELEMETRY_DIR,
    inspect_audio_file,
    read_json,
    track_stage,
    write_json,
)

GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"]
DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def load_gemini_api_key() -> str | None:
    """Load GEMINI_API_KEY from env or .env without exposing its value."""
    val = os.environ.get("GEMINI_API_KEY", "").strip()
    if val:
        return val
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return None
    for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "GEMINI_API_KEY":
            cleaned = v.strip().strip('"').strip("'")
            return cleaned if cleaned else None
    return None


def _build_clean_ref_clip() -> tuple[Path, Path, str]:
    """Slice a clean, complete-sentence English reference clip (0.0s - 10.14s) with 60 Hz HPF."""
    vocals_wav = OUTPUT_DIR / "vocals_raw.wav"
    ref_wav = OUTPUT_DIR / "voice_ref_en_v2.wav"
    ref_txt = OUTPUT_DIR / "voice_ref_en_v2.txt"
    transcript = read_json(OUTPUT_DIR / "transcript_en.json")
    segs = transcript["segments"]

    # Pick complete sentences starting from segment 1 up to <= 12s ending with sentence punctuation
    chosen: list[dict[str, Any]] = []
    start_ms = int(segs[0]["start_ms"])
    for seg in segs:
        if (int(seg["end_ms"]) - start_ms) > 12000 and chosen:
            break
        chosen.append(seg)
        dur_ms = int(seg["end_ms"]) - start_ms
        if dur_ms >= 8000 and seg["text"].strip().endswith((".", "!", "?")):
            break

    if not chosen:
        raise RuntimeError("No segments available to build voice_ref_en_v2.wav")

    end_ms = int(chosen[-1]["end_ms"])
    # Include up to 120ms trailing air if safe before next segment
    next_idx = len(chosen)
    if next_idx < len(segs):
        gap_ms = int(segs[next_idx]["start_ms"]) - end_ms
        end_ms += min(120, max(0, gap_ms // 2))

    ref_text = " ".join(s["text"].strip() for s in chosen).strip()

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH")

    start_sec = max(0.0, start_ms / 1000.0)
    dur_sec = max(1.0, (end_ms - start_ms) / 1000.0)
    cmd = [
        ffmpeg,
        "-y",
        "-ss",
        f"{start_sec:.3f}",
        "-t",
        f"{dur_sec:.3f}",
        "-i",
        str(vocals_wav),
        "-af",
        "highpass=f=60,alimiter=limit=0.90",
        "-ar",
        "24000",
        "-ac",
        "1",
        "-acodec",
        "pcm_s16le",
        str(ref_wav),
    ]
    subprocess.run(cmd, check=True)
    ref_txt.write_text(ref_text + "\n", encoding="utf-8")
    return ref_wav, ref_txt, ref_text


def _gemini_generate_json(api_key: str, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str]:
    import time

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.4,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    data = json.dumps(payload).encode("utf-8")
    last_err = "No attempts made"
    for model_name in GEMINI_MODELS:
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
                text = body["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text), model_name
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")
                last_err = f"{model_name} HTTP {exc.code}: {err_body[:400]}"
                print(f"[b4b_gemini] WARNING: {last_err}")
                if exc.code in (429, 500, 503):
                    time.sleep(2.5 * (attempt + 1))
                    continue
                break
    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")


def main() -> int:
    out_json = TELEMETRY_DIR / "b4b_dub_adapt_gemini.json"
    transcript_en_path = OUTPUT_DIR / "transcript_en.json"
    ab_en_path = OUTPUT_DIR / "ab_test_sentences.json"
    full_out_path = OUTPUT_DIR / "transcript_hi_gemini.json"
    ab_out_path = OUTPUT_DIR / "ab_test_sentences_hi_gemini.json"

    with track_stage(
        stage="b4b_dub_adapt_gemini",
        venv="system",
        model_id=GEMINI_MODELS[0],
        output_json=out_json,
        poll_gpu=False,
    ) as tel:
        api_key = load_gemini_api_key()
        if not api_key:
            tel.status = "blocked"
            tel.error_message = "GEMINI_API_KEY missing in environment and .env"
            return 2

        ref_wav, ref_txt, ref_text = _build_clean_ref_clip()
        transcript_en = read_json(transcript_en_path)
        ab_en: list[dict[str, Any]] = read_json(ab_en_path)

        full_script_lines = []
        for s in transcript_en["segments"]:
            dur = (int(s["end_ms"]) - int(s["start_ms"])) / 1000.0
            full_script_lines.append(f"[{s['id']}] ({dur:.2f}s) {s['text']}")
        full_script_block = "\n".join(full_script_lines)

        ab_block = "\n".join(f"[{item['id']}] {item['text_en']}" for item in ab_en)

        prompt = f"""You are a veteran Bollywood and Netflix India dubbing director adapting an English suspense/mystery storytelling Instagram Reel into natural, punchy, cinematic spoken **Hindi with light Hinglish** (like top Hindi storytelling YouTube/Instagram creators and Netflix India dubs).

FULL ENGLISH STORY (read for plot, suspense, sarcasm, and emotional arc):
{full_script_block}

CRITICAL DUBBING RULES:
1. **Meaningful cinematic adaptation, NEVER word-for-word translation!** Translate idioms and punchlines naturally:
   - e.g. "a giant in the forest" -> "जंगल में एक विशाल दैत्य" / "राक्षस" (NOT bare "विशाल")
   - e.g. "hasn't moved an inch" -> "एक इंच भी नहीं हिला" (NOT "नहीं चला")
   - e.g. "knits me a sweater" -> "स्वेटर बुनती हैं" (NOT "बनाती")
   - e.g. "Follow for part two" -> "पार्ट टू के लिए फॉलो करो!" (NOT "पालन करें")
2. **Light Hinglish, written in Devanagari script ONLY** so Hindi TTS models pronounce English loanwords accurately without switching alphabets:
   - Keep everyday natural words like कॉफी, स्वेटर, क्रिसमस, डिनर, रेस्टोरेंट, साइन, कार, मार्च, सोफा, होमवर्क, ए-ग्रेड, फोन, कॉल, पार्ट टू, फॉलो, इंच, बूम — all written in Devanagari!
   - Do NOT put Latin/ASCII English words inside `text_hi`.
3. **Punctuation for natural human acting & breathing**:
   - Use Hindi purna viram `।` instead of ASCII `.` at sentence ends, commas `,` for short beats, `...` for suspenseful pauses, `!` and `?` for inflection.
4. **Match spoken pacing** so each dubbed line fits cleanly into roughly the same speaking duration as the English line.
5. **Direct the voice actor per line!** For the 3 A/B test lines below, provide:
   - `parler_description`: A concise English voice-direction prompt for `ai4bharat/indic-parler-tts` (use male speaker name "Aman", include pitch, emotion/expression, storytelling energy, pace, and "very clear, close-sounding studio recording with no background noise"). Avoid flat phrases like "balanced pitch" or "neutral".
   - `emotion_tag`: short mood label (e.g., "wry_suspense", "dry_humor", "deadpan_ironic").
   - `gemini_acting_note`: one-line Hindi/English acting direction for Gemini TTS (how to perform the line with feeling).
   - `exaggeration`: float between 0.55 and 0.78 for Chatterbox emotional intensity.
   - `roman_hinglish`: readable Roman Hinglish version so the human reviewer can quickly check naturalness.

Return:
1. `full_segments`: adapted `text_hi` for EVERY segment ID from 1 to {len(transcript_en["segments"])}.
2. `ab_lines`: adapted lines + voice directions for ONLY these 3 A/B test lines:
{ab_block}
"""

        schema: dict[str, Any] = {
            "type": "OBJECT",
            "properties": {
                "full_segments": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "INTEGER"},
                            "text_hi": {"type": "STRING"},
                        },
                        "required": ["id", "text_hi"],
                    },
                },
                "ab_lines": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "INTEGER"},
                            "text_en": {"type": "STRING"},
                            "text_hi": {"type": "STRING"},
                            "roman_hinglish": {"type": "STRING"},
                            "emotion_tag": {"type": "STRING"},
                            "parler_description": {"type": "STRING"},
                            "gemini_acting_note": {"type": "STRING"},
                            "exaggeration": {"type": "NUMBER"},
                        },
                        "required": [
                            "id",
                            "text_en",
                            "text_hi",
                            "roman_hinglish",
                            "emotion_tag",
                            "parler_description",
                            "gemini_acting_note",
                            "exaggeration",
                        ],
                    },
                },
            },
            "required": ["full_segments", "ab_lines"],
        }

        result, model_used = _gemini_generate_json(api_key, prompt, schema)
        tel.model_id = model_used
        if model_used != GEMINI_MODELS[0]:
            tel.fallback_used = True
            tel.fallback_reason = f"Primary model unavailable; used {model_used}"
        full_map = {int(item["id"]): item["text_hi"].strip() for item in result["full_segments"]}

        merged_segments = []
        for s in transcript_en["segments"]:
            sid = int(s["id"])
            hi = full_map.get(sid, "").strip()
            if not hi or not DEVANAGARI_RE.search(hi):
                raise AssertionError(f"Invalid Devanagari in full_segments id={sid}: {hi!r}")
            merged_segments.append(
                {
                    "id": sid,
                    "start_ms": s["start_ms"],
                    "end_ms": s["end_ms"],
                    "text_en": s["text"],
                    "text_hi": hi,
                }
            )

        ab_lines = result["ab_lines"]
        if len(ab_lines) != len(ab_en):
            raise AssertionError(f"Expected {len(ab_en)} ab_lines, got {len(ab_lines)}")
        for line in ab_lines:
            hi = line["text_hi"].strip()
            if not hi or not DEVANAGARI_RE.search(hi):
                raise AssertionError(f"Invalid Devanagari in ab_lines id={line['id']}: {hi!r}")
            line["text_hi"] = hi
            line["exaggeration"] = max(0.50, min(0.82, float(line["exaggeration"])))

        write_json(
            full_out_path,
            {
                "model": model_used,
                "style": "cinematic_light_hinglish_devanagari",
                "src_lang": "en",
                "tgt_lang": "hi-IN",
                "segments": merged_segments,
            },
        )
        write_json(ab_out_path, ab_lines)

        tel.device_used = "cpu"
        tel.output_files = [inspect_audio_file(ref_wav)]
        tel.extra.update(
            {
                "ref_v2_text": ref_text,
                "full_segment_count": len(merged_segments),
                "ab_line_count": len(ab_lines),
                "api_provider": "gemini_rest_opt_in",
            }
        )
        tel.status = "ok"

        print(f"[b4b_gemini] Clean ref clip: {ref_wav.name} ({inspect_audio_file(ref_wav)['duration_sec']}s)")
        print(f"[b4b_gemini] Ref text: {ref_text}")
        print("\n[b4b_gemini] Adapted A/B Lines:")
        for line in ab_lines:
            print(f"  [{line['id']}] ({line['emotion_tag']}, exag={line['exaggeration']:.2f})")
            print(f"      EN: {line['text_en']}")
            print(f"      HI: {line['text_hi']}")
            print(f"      RO: {line['roman_hinglish']}")
            print(f"      Parler: {line['parler_description']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
