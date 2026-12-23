"""b4_translate_nllb.py — Convert & run NLLB-200-distilled-600M via CTranslate2 (.venvs/asr_nllb)."""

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
    MODELS_DIR,
    OUTPUT_DIR,
    TELEMETRY_DIR,
    add_torch_dll_dirs_windows,
    clear_cuda_cache,
    is_cuda_oom,
    read_json,
    track_stage,
    write_json,
)

MODEL_REPO = "facebook/nllb-200-distilled-600M"
CT2_MODEL_DIR = MODELS_DIR / "nllb-200-distilled-600M-ct2"
DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def _ensure_ct2_model() -> bool:
    """Return True if conversion was performed, False if cached model already existed."""
    model_bin = CT2_MODEL_DIR / "model.bin"
    if model_bin.is_file():
        print(f"[b4_translate_nllb] Using cached CT2 model at {CT2_MODEL_DIR}")
        return False

    CT2_MODEL_DIR.parent.mkdir(parents=True, exist_ok=True)
    scripts_dir = Path(sys.executable).parent
    converter = scripts_dir / ("ct2-transformers-converter.exe" if sys.platform == "win32" else "ct2-transformers-converter")
    converter_cmd = str(converter) if converter.is_file() else shutil.which("ct2-transformers-converter")
    if not converter_cmd:
        raise RuntimeError("ct2-transformers-converter not found in .venvs/asr_nllb")

    cmd = [
        converter_cmd,
        "--model",
        MODEL_REPO,
        "--quantization",
        "int8",
        "--output_dir",
        str(CT2_MODEL_DIR),
        "--force",
    ]
    print(f"[b4_translate_nllb] Converting {MODEL_REPO} to CT2 int8...")
    subprocess.run(cmd, check=True)
    return True


def _translate_texts(texts: list[str], device: str) -> list[str]:
    import ctranslate2
    import transformers

    compute_type = "int8_float16" if device == "cuda" else "int8"
    translator = ctranslate2.Translator(str(CT2_MODEL_DIR), device=device, compute_type=compute_type)
    tokenizer = transformers.AutoTokenizer.from_pretrained(MODEL_REPO, src_lang="eng_Latn")

    outputs: list[str] = []
    for text in texts:
        source_tokens = tokenizer.convert_ids_to_tokens(tokenizer.encode(text))
        results = translator.translate_batch([source_tokens], target_prefix=[["hin_Deva"]], beam_size=4)
        hyp = results[0].hypotheses[0]
        target_tokens = hyp[1:] if hyp and hyp[0] == "hin_Deva" else hyp
        hindi_text = tokenizer.decode(tokenizer.convert_tokens_to_ids(target_tokens), skip_special_tokens=True).strip()
        outputs.append(hindi_text)
    return outputs


def _assert_devanagari(items: list[tuple[str, str]]) -> None:
    for label, text in items:
        if not text:
            raise AssertionError(f"Empty Hindi translation for {label}")
        if not DEVANAGARI_RE.search(text):
            raise AssertionError(f"No Devanagari characters in translation for {label}: {text!r}")


def main() -> int:
    add_torch_dll_dirs_windows()
    import torch

    transcript_en_path = OUTPUT_DIR / "transcript_en.json"
    ab_en_path = OUTPUT_DIR / "ab_test_sentences.json"
    transcript_hi_path = OUTPUT_DIR / "transcript_hi.json"
    ab_hi_path = OUTPUT_DIR / "ab_test_sentences_hi.json"
    out_json = TELEMETRY_DIR / "b4_translate.json"

    with track_stage(
        stage="b4_translate_nllb",
        venv="asr_nllb",
        model_id=MODEL_REPO,
        output_json=out_json,
    ) as tel:
        if not transcript_en_path.is_file() or not ab_en_path.is_file():
            tel.status = "blocked"
            tel.error_message = "Missing transcript_en.json or ab_test_sentences.json from b3"
            return 2

        converted = _ensure_ct2_model()
        transcript_en = read_json(transcript_en_path)
        ab_en: list[dict[str, Any]] = read_json(ab_en_path)

        seg_texts = [seg["text"] for seg in transcript_en["segments"]]
        ab_texts = [item["text_en"] for item in ab_en]
        all_texts = seg_texts + ab_texts

        device = "cuda" if torch.cuda.is_available() else "cpu"
        translated_all: list[str]
        if device == "cuda":
            try:
                translated_all = _translate_texts(all_texts, "cuda")
                tel.device_used = "cuda"
            except Exception as exc:
                reason = f"NLLB CT2 CUDA failed ({'OOM' if is_cuda_oom(exc) else type(exc).__name__}): {exc}"
                warnings.warn(reason, RuntimeWarning)
                print(f"[b4_translate_nllb] WARNING: {reason}; falling back to CPU int8")
                clear_cuda_cache()
                tel.fallback_used = True
                tel.fallback_reason = reason
                translated_all = _translate_texts(all_texts, "cpu")
                tel.device_used = "cpu"
        else:
            tel.fallback_used = True
            tel.fallback_reason = "CUDA unavailable in .venvs/asr_nllb"
            translated_all = _translate_texts(all_texts, "cpu")
            tel.device_used = "cpu"

        seg_hi = translated_all[: len(seg_texts)]
        ab_hi = translated_all[len(seg_texts) :]

        _assert_devanagari(
            [(f"seg_{i + 1}", t) for i, t in enumerate(seg_hi)]
            + [(f"ab_{i + 1}", t) for i, t in enumerate(ab_hi)]
        )

        hi_segments = []
        for seg, hi_text in zip(transcript_en["segments"], seg_hi):
            hi_segments.append(
                {
                    "id": seg["id"],
                    "start_ms": seg["start_ms"],
                    "end_ms": seg["end_ms"],
                    "text_en": seg["text"],
                    "text_hi": hi_text,
                }
            )
        write_json(transcript_hi_path, {"model": MODEL_REPO, "src_lang": "eng_Latn", "tgt_lang": "hin_Deva", "segments": hi_segments})

        ab_hi_payload = []
        for item, hi_text in zip(ab_en, ab_hi):
            ab_hi_payload.append(
                {
                    "id": item["id"],
                    "text_en": item["text_en"],
                    "text_hi": hi_text,
                }
            )
        write_json(ab_hi_path, ab_hi_payload)

        tel.extra.update(
            {
                "ct2_converted_this_run": converted,
                "ct2_model_dir": str(CT2_MODEL_DIR),
                "compute_type": "int8_float16" if tel.device_used == "cuda" else "int8",
                "translated_segments": len(hi_segments),
                "translated_ab_sentences": len(ab_hi_payload),
                "license_note": "CC BY-NC 4.0 (non-commercial)",
            }
        )
        tel.status = "ok"
        print(
            f"[b4_translate_nllb] Done: {len(hi_segments)} segments + {len(ab_hi_payload)} A/B sentences on {tel.device_used}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
