"""Isolated .venvs/asr_nllb worker running NLLB-200-distilled-600M via CTranslate2."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from dubpipe_workers.telemetry_helper import (
    clear_cuda_memory,
    get_peak_ram_mb,
    get_peak_vram_mb,
    is_oom_error,
    parse_worker_args,
    read_request,
    write_response,
)


def _add_windows_dll_dirs() -> None:
    if os.name != "nt":
        return
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    for candidate in [site_packages / "torch" / "lib", *site_packages.glob("nvidia/*/bin")]:
        if candidate.is_dir():
            try:
                os.add_dll_directory(str(candidate))
            except OSError:
                pass


def _ensure_ct2_model(ct2_dir: Path, benchmark_ct2_dir: Path | None, nllb_model: str) -> bool:
    """Ensure model.bin exists locally, reusing PRD-00 cache if available."""
    model_bin = ct2_dir / "model.bin"
    if model_bin.is_file():
        return False

    if benchmark_ct2_dir is not None and (benchmark_ct2_dir / "model.bin").is_file():
        ct2_dir.mkdir(parents=True, exist_ok=True)
        for item in benchmark_ct2_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, ct2_dir / item.name)
        return False

    ct2_dir.parent.mkdir(parents=True, exist_ok=True)
    scripts_dir = Path(sys.executable).parent
    exe_name = (
        "ct2-transformers-converter.exe"
        if sys.platform == "win32"
        else "ct2-transformers-converter"
    )
    converter = scripts_dir / exe_name
    converter_cmd = (
        str(converter) if converter.is_file() else shutil.which("ct2-transformers-converter")
    )
    if not converter_cmd:
        raise RuntimeError("ct2-transformers-converter not found in .venvs/asr_nllb")

    subprocess.run(
        [
            converter_cmd,
            "--model",
            nllb_model,
            "--quantization",
            "int8",
            "--output_dir",
            str(ct2_dir),
            "--force",
        ],
        check=True,
    )
    return True


def _load_tokenizer(ct2_dir: Path, nllb_model: str, src_lang: str) -> Any:
    import transformers

    tok_dir = ct2_dir / "tokenizer"
    if tok_dir.is_dir() and any(tok_dir.iterdir()):
        return transformers.AutoTokenizer.from_pretrained(
            str(tok_dir), src_lang=src_lang, local_files_only=True
        )
    try:
        tokenizer = transformers.AutoTokenizer.from_pretrained(
            nllb_model, src_lang=src_lang, local_files_only=True
        )
    except Exception:
        tokenizer = transformers.AutoTokenizer.from_pretrained(nllb_model, src_lang=src_lang)
    tok_dir.mkdir(parents=True, exist_ok=True)
    tokenizer.save_pretrained(str(tok_dir))
    return tokenizer


def _translate_batch(
    *,
    texts: list[str],
    ct2_dir: Path,
    nllb_model: str,
    src_lang: str,
    tgt_lang: str,
    device: str,
    beam_size: int,
    batch_size: int,
) -> list[str]:
    import ctranslate2

    compute_type = "int8_float16" if device == "cuda" else "int8"
    translator = ctranslate2.Translator(str(ct2_dir), device=device, compute_type=compute_type)
    tokenizer = _load_tokenizer(ct2_dir, nllb_model, src_lang)

    outputs: list[str] = []
    try:
        for i in range(0, len(texts), batch_size):
            chunk = texts[i : i + batch_size]
            source_tokens = [tokenizer.convert_ids_to_tokens(tokenizer.encode(t)) for t in chunk]
            target_prefixes = [[tgt_lang] for _ in chunk]
            results = translator.translate_batch(
                source_tokens,
                target_prefix=target_prefixes,
                beam_size=beam_size,
            )
            for res in results:
                hyp = res.hypotheses[0]
                tgt_tokens = hyp[1:] if hyp and hyp[0] == tgt_lang else hyp
                decoded = tokenizer.decode(
                    tokenizer.convert_tokens_to_ids(tgt_tokens),
                    skip_special_tokens=True,
                ).strip()
                outputs.append(decoded)
    finally:
        del translator
        clear_cuda_memory()
    return outputs


def main() -> int:
    req_path, res_path = parse_worker_args()
    t0 = time.perf_counter()
    req = read_request(req_path)
    payload = req.get("payload") or {}
    device_pref = str(req.get("device", "auto"))

    texts: list[str] = list(payload.get("texts") or [])
    src_lang = str(payload["src_lang"])
    tgt_lang = str(payload["tgt_lang"])
    nllb_model = str(payload.get("nllb_model", "facebook/nllb-200-distilled-600M"))
    ct2_dir = Path(payload["ct2_model_dir"])
    bench_dir_raw = payload.get("benchmark_ct2_dir")
    bench_dir = Path(bench_dir_raw) if bench_dir_raw else None
    beam_size = int(payload.get("beam_size", 4))
    batch_size = max(1, int(payload.get("batch_size", 8)))

    _add_windows_dll_dirs()
    fallback_used = False
    fallback_reason: str | None = None
    device_used = "cpu"

    try:
        converted = _ensure_ct2_model(ct2_dir, bench_dir, nllb_model)
        import ctranslate2

        try_cuda = device_pref != "cpu" and ctranslate2.get_cuda_device_count() > 0
        translations: list[str] | None = None

        if try_cuda:
            try:
                translations = _translate_batch(
                    texts=texts,
                    ct2_dir=ct2_dir,
                    nllb_model=nllb_model,
                    src_lang=src_lang,
                    tgt_lang=tgt_lang,
                    device="cuda",
                    beam_size=beam_size,
                    batch_size=batch_size,
                )
                device_used = "cuda"
            except Exception as exc:
                err_low = str(exc).lower()
                if is_oom_error(exc) or any(k in err_low for k in ("cuda", "cublas", "cudnn")):
                    fallback_used = True
                    fallback_reason = f"CUDA NLLB failed ({type(exc).__name__}): {exc}"
                    sys.stderr.write(
                        f"[nllb_worker] WARNING: {fallback_reason}; falling back to CPU\n"
                    )
                    clear_cuda_memory()
                else:
                    raise

        if translations is None:
            if device_pref != "cpu" and not try_cuda and not fallback_reason:
                fallback_used = True
                fallback_reason = "CUDA unavailable for ctranslate2 in .venvs/asr_nllb"
            translations = _translate_batch(
                texts=texts,
                ct2_dir=ct2_dir,
                nllb_model=nllb_model,
                src_lang=src_lang,
                tgt_lang=tgt_lang,
                device="cpu",
                beam_size=beam_size,
                batch_size=batch_size,
            )
            device_used = "cpu"

        write_response(
            res_path,
            {
                "status": "ok",
                "device_used": device_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "peak_vram_mb": get_peak_vram_mb() if device_used == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {"ct2_model_dir": str(ct2_dir)},
                "payload": {
                    "model_used": nllb_model,
                    "converted_this_run": converted,
                    "translations": translations,
                },
                "error_message": None,
            },
        )
        return 0
    except Exception as exc:
        write_response(
            res_path,
            {
                "status": "error",
                "device_used": device_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "peak_vram_mb": get_peak_vram_mb() if device_used == "cuda" else None,
                "peak_ram_mb": get_peak_ram_mb(),
                "elapsed_sec": round(time.perf_counter() - t0, 2),
                "artifacts": {},
                "payload": {"model_used": nllb_model},
                "error_message": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
