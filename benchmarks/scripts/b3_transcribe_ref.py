"""b3_transcribe_ref.py — Transcribe English vocals with faster-whisper and pick ref clip (.venvs/asr_nllb)."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_telemetry import (
    OUTPUT_DIR,
    TELEMETRY_DIR,
    add_torch_dll_dirs_windows,
    clear_cuda_cache,
    inspect_audio_file,
    is_cuda_oom,
    reset_cuda_peak_stats,
    track_stage,
    write_json,
)

MODEL_ID = "large-v3-turbo"


def _word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9']+", text))


def _transcribe_with_device(vocals_wav: Path, device: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from faster_whisper import WhisperModel

    model = WhisperModel(MODEL_ID, device=device, compute_type="int8")
    segments_iter, info = model.transcribe(
        str(vocals_wav),
        language="en",
        vad_filter=True,
        word_timestamps=True,
    )
    segments: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments_iter):
        text = (seg.text or "").strip()
        if not text:
            continue
        words = []
        if seg.words:
            for w in seg.words:
                words.append(
                    {
                        "word": (w.word or "").strip(),
                        "start_ms": int(round(w.start * 1000)),
                        "end_ms": int(round(w.end * 1000)),
                        "probability": round(float(w.probability), 4),
                    }
                )
        segments.append(
            {
                "id": idx + 1,
                "start_ms": int(round(seg.start * 1000)),
                "end_ms": int(round(seg.end * 1000)),
                "text": text,
                "avg_logprob": round(float(seg.avg_logprob), 4),
                "no_speech_prob": round(float(seg.no_speech_prob), 4),
                "words": words,
            }
        )
    meta = {
        "language": info.language,
        "language_probability": round(float(info.language_probability), 4),
        "duration_sec": round(float(info.duration), 3),
    }
    return segments, meta


def _pick_reference_span(segments: list[dict[str, Any]]) -> tuple[int, int, str, str]:
    """Choose a clean contiguous span of 8-15 seconds with highest mean avg_logprob."""
    if not segments:
        raise RuntimeError("No speech segments found in vocals_raw.wav")

    best_score: tuple[int, float, float] | None = None
    best_span: tuple[int, int, str] | None = None

    for i in range(len(segments)):
        start_ms = segments[i]["start_ms"]
        texts: list[str] = []
        logprobs: list[float] = []
        for j in range(i, len(segments)):
            end_ms = segments[j]["end_ms"]
            dur_ms = end_ms - start_ms
            if dur_ms > 15000 and j > i:
                break
            # Prefer spans without huge internal silences (> 1.5s)
            if j > i and (segments[j]["start_ms"] - segments[j - 1]["end_ms"]) > 1500:
                break
            texts.append(segments[j]["text"])
            logprobs.append(segments[j]["avg_logprob"] - 0.5 * segments[j]["no_speech_prob"])
            if 8000 <= dur_ms <= 15000:
                mean_lp = sum(logprobs) / len(logprobs)
                # Prefer spans closer to 11.5s within the 8-15s window
                dist_penalty = -abs((dur_ms / 1000.0) - 11.5)
                score = (2, mean_lp, dist_penalty)
                if best_score is None or score > best_score:
                    best_score = score
                    best_span = (start_ms, end_ms, " ".join(texts).strip())
            elif best_span is None or (best_score is not None and best_score[0] < 2):
                # Fallback candidate if no 8-15s span exists
                if dur_ms <= 15000:
                    mean_lp = sum(logprobs) / len(logprobs)
                    # Favor longer duration up to 15s when under 8s
                    score = (1, float(dur_ms), mean_lp)
                    if best_score is None or score > best_score:
                        best_score = score
                        best_span = (start_ms, end_ms, " ".join(texts).strip())

    if best_span is None:
        first = segments[0]
        end_ms = min(first["end_ms"], first["start_ms"] + 15000)
        return first["start_ms"], end_ms, first["text"], "clamped_single_segment"

    s_ms, e_ms, txt = best_span
    note = "target_8_15s" if 8000 <= (e_ms - s_ms) <= 15000 else "fallback_span_outside_8_15s"
    return s_ms, e_ms, txt, note


def _select_ab_sentences(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select first 3 non-trivial English sentences (each 6-20 words)."""
    full_text = " ".join(seg["text"] for seg in segments).strip()
    raw_sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", full_text) if s.strip()]

    selected = [s for s in raw_sentences if 6 <= _word_count(s) <= 20][:3]
    if len(selected) < 3:
        # Relax to segments themselves if punctuation wasn't dense
        for seg in segments:
            candidate = seg["text"].strip()
            wc = _word_count(candidate)
            if 6 <= wc <= 20 and candidate not in selected:
                selected.append(candidate)
            if len(selected) == 3:
                break
    if len(selected) < 3:
        # Final relaxation: any non-trivial sentence >= 4 words, trimming long sentences
        for s in raw_sentences:
            if s in selected:
                continue
            words = s.split()
            if len(words) >= 4:
                if len(words) > 20:
                    s = " ".join(words[:20]).rstrip(",;:") + "."
                selected.append(s)
            if len(selected) == 3:
                break

    return [{"id": i + 1, "text_en": text, "word_count": _word_count(text)} for i, text in enumerate(selected[:3])]


def _extract_ref_wav(vocals_wav: Path, start_ms: int, end_ms: int, out_wav: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH; cannot slice voice_ref_en.wav")
    start_sec = max(0.0, start_ms / 1000.0)
    duration_sec = max(0.5, (end_ms - start_ms) / 1000.0)
    cmd = [
        ffmpeg,
        "-y",
        "-ss",
        f"{start_sec:.3f}",
        "-t",
        f"{duration_sec:.3f}",
        "-i",
        str(vocals_wav),
        "-ar",
        "24000",
        "-ac",
        "1",
        "-acodec",
        "pcm_s16le",
        str(out_wav),
    ]
    subprocess.run(cmd, check=True)


def main() -> int:
    add_torch_dll_dirs_windows()
    import torch

    vocals_wav = OUTPUT_DIR / "vocals_raw.wav"
    transcript_out = OUTPUT_DIR / "transcript_en.json"
    ref_wav_out = OUTPUT_DIR / "voice_ref_en.wav"
    ref_txt_out = OUTPUT_DIR / "voice_ref_en.txt"
    ab_out = OUTPUT_DIR / "ab_test_sentences.json"
    out_json = TELEMETRY_DIR / "b3_transcribe.json"

    with track_stage(
        stage="b3_transcribe_ref",
        venv="asr_nllb",
        model_id=f"faster-whisper/{MODEL_ID}",
        output_json=out_json,
    ) as tel:
        if not vocals_wav.is_file():
            tel.status = "blocked"
            tel.error_message = f"Missing vocals stem: {vocals_wav}"
            return 2

        device = "cuda" if torch.cuda.is_available() else "cpu"
        segments: list[dict[str, Any]]
        meta: dict[str, Any]

        if device == "cuda":
            try:
                reset_cuda_peak_stats()
                segments, meta = _transcribe_with_device(vocals_wav, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                reason = f"faster-whisper CUDA failed ({'OOM' if is_cuda_oom(exc) else type(exc).__name__}): {exc}"
                warnings.warn(reason, RuntimeWarning)
                print(f"[b3_transcribe_ref] WARNING: {reason}; falling back to CPU INT8")
                clear_cuda_cache()
                tel.fallback_used = True
                tel.fallback_reason = reason
                segments, meta = _transcribe_with_device(vocals_wav, "cpu")
                tel.device_used = "cpu"
        else:
            tel.fallback_used = True
            tel.fallback_reason = "CUDA unavailable in .venvs/asr_nllb"
            segments, meta = _transcribe_with_device(vocals_wav, "cpu")
            tel.device_used = "cpu"

        write_json(transcript_out, {"meta": meta, "segments": segments})

        start_ms, end_ms, ref_text, span_note = _pick_reference_span(segments)
        _extract_ref_wav(vocals_wav, start_ms, end_ms, ref_wav_out)
        ref_txt_out.write_text(ref_text + "\n", encoding="utf-8")

        ab_sentences = _select_ab_sentences(segments)
        write_json(ab_out, ab_sentences)
        if len(ab_sentences) < 3:
            warnings.warn(f"Only {len(ab_sentences)} A/B sentences extracted from transcript.", RuntimeWarning)

        tel.extra.update(
            {
                "segment_count": len(segments),
                "ref_span_ms": [start_ms, end_ms],
                "ref_span_duration_sec": round((end_ms - start_ms) / 1000.0, 3),
                "ref_span_note": span_note,
                "ab_sentence_count": len(ab_sentences),
                "language_meta": meta,
            }
        )
        tel.output_files = [inspect_audio_file(ref_wav_out)]
        tel.status = "ok"
        print(
            f"[b3_transcribe_ref] Done: {len(segments)} segments, "
            f"ref={(end_ms - start_ms) / 1000.0:.2f}s ({span_note}), "
            f"{len(ab_sentences)} A/B sentences, device={tel.device_used}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
