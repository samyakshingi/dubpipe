"""Unit tests for scene-grouped paragraph chunking and akshara-guided RMS valley slicing."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import soundfile as sf

from dubpipe.models.manifest import ActingDirection, Segment
from dubpipe.pipeline.paragraph_chunker import build_paragraph_chunks, split_paragraph_wav
from dubpipe.providers.base import TTSSegmentRequest


def _req(seg: Segment) -> TTSSegmentRequest:
    return TTSSegmentRequest(
        segment_id=seg.id,
        text=seg.target_text or "",
        out_wav=f"seg_{seg.id:03d}_raw.wav",
        cache_hash=f"h{seg.id}",
        acting=seg.acting,
    )


def test_build_paragraph_chunks_respects_caps_gaps_and_contiguity() -> None:
    segs = [
        Segment(id=1, start_ms=0, end_ms=2000, source_text="A", target_text="एक दो।"),
        Segment(id=2, start_ms=2200, end_ms=4200, source_text="B", target_text="तीन चार।"),
        Segment(id=3, start_ms=4400, end_ms=6400, source_text="C", target_text="पांच छह।"),
        Segment(id=4, start_ms=6600, end_ms=8600, source_text="D", target_text="सात आठ।"),
        Segment(id=5, start_ms=8800, end_ms=10800, source_text="E", target_text="नौ दस।"),
        # Long gap > 500 ms breaks chunk
        Segment(id=6, start_ms=12000, end_ms=14000, source_text="F", target_text="ग्यारह बारह।"),
        # Drastic whisper -> shout shift across > 200 ms gap breaks chunk
        Segment(
            id=7,
            start_ms=14300,
            end_ms=16300,
            source_text="G",
            target_text="तेरह चौदह।",
            acting=ActingDirection(emotion="whisper_dread", tts_direction="quiet breathless"),
        ),
        Segment(
            id=8,
            start_ms=16600,
            end_ms=18600,
            source_text="H",
            target_text="पंद्रह सोलह।",
            acting=ActingDirection(emotion="excited_shout", tts_direction="loud excited burst"),
        ),
    ]
    by_id = {s.id: s for s in segs}
    chunks = build_paragraph_chunks(
        [_req(s) for s in segs],
        by_id,
        ordered_segment_ids=[s.id for s in segs],
        max_segments=4,
        max_gap_ms=500,
        max_slot_sec=16.0,
    )
    grouped_ids = [[r.segment_id for r in c.requests] for c in chunks]
    assert grouped_ids == [[1, 2, 3, 4], [5], [6, 7], [8]]

    # Non-contiguous pending requests must not merge across a skipped completed segment
    non_contig = build_paragraph_chunks(
        [_req(segs[0]), _req(segs[2])],
        by_id,
        ordered_segment_ids=[s.id for s in segs],
    )
    assert [[r.segment_id for r in c.requests] for c in non_contig] == [[1], [3]]


def test_split_paragraph_wav_finds_valleys_and_rejects_unpaused_tone(tmp_path: Path) -> None:
    sr = 24000

    def _tone(dur_sec: float, amp: float = 0.4) -> np.ndarray:
        t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
        return amp * np.sin(2.0 * np.pi * 220.0 * t)

    def _silence(dur_sec: float) -> np.ndarray:
        return np.zeros(int(round(sr * dur_sec)), dtype=np.float64)

    # Three 1.0 s tones separated by 0.35 s clean pauses
    wav_ok = tmp_path / "three_tones.wav"
    audio = np.concatenate(
        [_tone(1.0), _silence(0.35), _tone(1.0), _silence(0.35), _tone(1.0)],
        axis=0,
    )
    sf.write(str(wav_ok), audio, sr, subtype="PCM_24")

    segs = [
        Segment(id=1, start_ms=0, end_ms=1000, source_text="One", target_text="कमल नयन।"),
        Segment(id=2, start_ms=1350, end_ms=2350, source_text="Two", target_text="सरस गगन।"),
        Segment(id=3, start_ms=2700, end_ms=3700, source_text="Three", target_text="चमक दमक।"),
    ]
    res = split_paragraph_wav(wav_ok, segs, "hi")
    assert res is not None
    slices, out_sr = res
    assert out_sr == sr
    assert len(slices) == 3
    # Each slice should be close to 1.0 s + half adjacent pause (~1.175 s to 1.35 s)
    for slc in slices:
        dur_ms = (slc.size / out_sr) * 1000.0
        assert 1050.0 <= dur_ms <= 1450.0

    # Continuous unpaused tone must return None so Stage 6 falls back to segment_mode
    wav_flat = tmp_path / "continuous.wav"
    sf.write(str(wav_flat), _tone(3.0), sr, subtype="PCM_24")
    assert split_paragraph_wav(wav_flat, segs, "hi") is None


def test_split_paragraph_wav_handles_asymmetric_dramatic_pauses(tmp_path: Path) -> None:
    sr = 24000

    def _tone(dur_sec: float, amp: float = 0.4) -> np.ndarray:
        t = np.linspace(0.0, dur_sec, int(round(sr * dur_sec)), endpoint=False)
        return amp * np.sin(2.0 * np.pi * 220.0 * t)

    def _silence(dur_sec: float) -> np.ndarray:
        return np.zeros(int(round(sr * dur_sec)), dtype=np.float64)

    # Regression test mirroring Chunk 6: huge 3.1 s and 2.35 s inter-line pauses
    # plus short 0.25 s intra-line breath pauses
    audio = np.concatenate(
        [
            _tone(0.8),
            _silence(0.25),
            _tone(1.1),
            _silence(3.1),
            _tone(1.7),
            _silence(0.25),
            _tone(1.8),
            _silence(2.35),
            _tone(1.2),
            _silence(0.25),
            _tone(1.0),
        ],
        axis=0,
    )
    wav_asym = tmp_path / "asym.wav"
    sf.write(str(wav_asym), audio, sr, subtype="PCM_24")
    segs = [
        Segment(id=1, start_ms=0, end_ms=2000, source_text="A", target_text="कमल नयन।"),
        Segment(
            id=2,
            start_ms=2200,
            end_ms=5500,
            source_text="B",
            target_text="जंगल में बहुत देर से एक अजीब सी आवाज़ आई थी।",
        ),
        Segment(id=3, start_ms=5700, end_ms=8000, source_text="C", target_text="चमक दमक रमन।"),
    ]
    res = split_paragraph_wav(wav_asym, segs, "hi")
    assert res is not None
    slices, out_sr = res
    assert len(slices) == 3
    # Every slice must have real speech (peak > -20 dBFS), never just silence
    for slc in slices:
        peak_db = 20.0 * np.log10(max(1e-9, float(np.max(np.abs(slc)))))
        assert peak_db > -20.0
    # Relative active durations should roughly match 1.9s, 3.5s, 2.2s
    assert (slices[1].size / out_sr) > (slices[0].size / out_sr)
    assert (slices[1].size / out_sr) > (slices[2].size / out_sr)

    # Skipped-line regression: too many aksharas crammed into tiny speech slice returns None
    skipped_segs = [
        Segment(
            id=1,
            start_ms=0,
            end_ms=2000,
            source_text="A",
            target_text="कमल नयन।",
        ),
        Segment(
            id=2,
            start_ms=2200,
            end_ms=5500,
            source_text="B",
            target_text=(
                "जंगल में बहुत देर से एक बेहद डरावनी और अजीब सी गहरी आवाज़ लगातार गूँज रही थी "
                "जिसे सुनकर पूरा का पूरा गाँव काँप उठा था।"
            ),
        ),
        Segment(
            id=3,
            start_ms=5700,
            end_ms=8000,
            source_text="C",
            target_text=(
                "हमने तुरंत सारी खिड़कियाँ और दरवाज़े बंद कर दिए और चुपचाप नीचे बैठकर बाहर की "
                "अजीब डरावनी आवाज़ को ध्यान से सुना लेकिन फिर भी कोई जवाब नहीं मिला।"
            ),
        ),
    ]
    assert split_paragraph_wav(wav_asym, skipped_segs, "hi") is None
