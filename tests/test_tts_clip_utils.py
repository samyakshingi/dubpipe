"""Unit tests for TTS clip post-processing, silence compression, limiting, and hash caching."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.models.manifest import ActingDirection
from dubpipe.providers.tts.clip_utils import (
    compute_tts_cache_hash,
    postprocess_and_validate_clip,
)
from dubpipe_workers.parler_worker import resolve_parler_caption, split_long_text


def _tone(dur_sec: float, sr: int = 24000, amp: float = 0.4, freq: float = 440.0) -> np.ndarray:
    t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float64)


def test_internal_silence_compression_regression(tmp_path: Path) -> None:
    sr = 24000
    wav = np.concatenate(
        [
            np.zeros(int(sr * 0.8), dtype=np.float64),
            _tone(1.0, sr, amp=0.4),
            np.zeros(int(sr * 2.0), dtype=np.float64),
            _tone(1.0, sr, amp=0.4),
            np.zeros(int(sr * 0.9), dtype=np.float64),
        ]
    )
    assert abs((wav.size / sr) - 5.7) < 0.01

    wav_path = tmp_path / "seg_001_raw.wav"
    meta_path = tmp_path / "seg_001_raw.meta.json"
    sf.write(str(wav_path), wav, sr, subtype="PCM_24")

    meta = postprocess_and_validate_clip(
        wav_path,
        meta_path,
        trim_silence_db=-42.0,
        max_internal_silence_ms=450,
        pad_silence_ms=35,
        target_peak_dbfs=-2.0,
    )
    actual_sec = meta["actual_ms"] / 1000.0
    # Expected ~ 0.035 + 1.0 + 0.30 + 1.0 + 0.035 = 2.37s (allow 20 ms frame rounding)
    assert 2.28 <= actual_sec <= 2.48
    assert meta["internal_silence_ratio"] < 0.25


def test_anti_clipping_soft_limiter_regression(tmp_path: Path) -> None:
    sr = 24000
    hot = _tone(1.0, sr, amp=1.06)  # +0.5 dBFS
    wav_path = tmp_path / "hot.wav"
    meta_path = tmp_path / "hot.meta.json"
    sf.write(str(wav_path), hot, sr, subtype="FLOAT")

    meta = postprocess_and_validate_clip(wav_path, meta_path, target_peak_dbfs=-2.0)
    data, _ = sf.read(str(wav_path), dtype="float64")
    assert np.all(np.isfinite(data))
    peak_lin = float(np.max(np.abs(data)))
    peak_dbfs = 20.0 * math.log10(peak_lin)
    assert peak_lin <= 0.804
    assert peak_dbfs <= -1.9
    assert meta["peak_dbfs"] <= -1.9


def test_acting_aware_cache_hash_changes_on_acting_edits() -> None:
    base = ActingDirection(emotion="suspenseful", parler_caption="Aman tense.", exaggeration=0.65)
    same = ActingDirection(emotion="suspenseful", parler_caption="Aman tense.", exaggeration=0.65)
    diff_exag = ActingDirection(
        emotion="suspenseful", parler_caption="Aman tense.", exaggeration=0.90
    )
    diff_cap = ActingDirection(
        emotion="suspenseful", parler_caption="Aman hushed whisper.", exaggeration=0.65
    )

    h_base = compute_tts_cache_hash(
        provider_name="indic_parler_local",
        model_id="ai4bharat/indic-parler-tts",
        voice_id="v1",
        language="hi",
        target_text="नमस्ते दुनिया।",
        acting=base,
    )
    h_same = compute_tts_cache_hash(
        provider_name="indic_parler_local",
        model_id="ai4bharat/indic-parler-tts",
        voice_id="v1",
        language="hi",
        target_text="नमस्ते दुनिया।",
        acting=same,
    )
    h_exag = compute_tts_cache_hash(
        provider_name="indic_parler_local",
        model_id="ai4bharat/indic-parler-tts",
        voice_id="v1",
        language="hi",
        target_text="नमस्ते दुनिया।",
        acting=diff_exag,
    )
    h_cap = compute_tts_cache_hash(
        provider_name="indic_parler_local",
        model_id="ai4bharat/indic-parler-tts",
        voice_id="v1",
        language="hi",
        target_text="नमस्ते दुनिया।",
        acting=diff_cap,
    )
    assert h_base == h_same
    assert h_base != h_exag
    assert h_base != h_cap


def test_parler_worker_pure_helpers() -> None:
    long_line = (
        "पिछले चालीस सालों से इस शहर के जंगल में एक विशाल दैत्य खड़ा है, "
        "और जब भी कोई झूठ बोलता है तो वो एक कदम आगे बढ़ जाता है, "
        "इसीलिए यहाँ हर कोई सिर्फ सच बोलता है चाहे कितना भी कड़वा लगे।"
    )
    chunks = split_long_text(long_line, max_chars=90)
    assert len(chunks) >= 2
    assert all(len(c) <= 90 for c in chunks)

    cap_m = resolve_parler_caption({"emotion": "tense", "speaking_pace": "slow"}, 125.0)
    assert cap_m.startswith("Aman ")
    cap_f = resolve_parler_caption({"parler_caption": "Aman narrating with warmth."}, 190.0)
    assert cap_f.startswith("Divya ")
