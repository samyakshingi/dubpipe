"""Unit tests for sentence- and breath-bounded word grouping."""

from __future__ import annotations

from typing import Any

from dubpipe.pipeline.utterance_grouper import group_words_into_utterances


def _words_from_list(items: list[tuple[str, int, int]]) -> list[dict[str, Any]]:
    return [{"word": w, "start_ms": s, "end_ms": e, "probability": 0.99} for w, s, e in items]


def _raw_seg(words: list[dict[str, Any]], lp: float = -0.1, nsp: float = 0.0) -> dict[str, Any]:
    return {
        "id": 1,
        "start_ms": words[0]["start_ms"],
        "end_ms": words[-1]["end_ms"],
        "text": " ".join(w["word"] for w in words),
        "avg_logprob": lp,
        "no_speech_prob": nsp,
        "words": words,
    }


def test_sentence_terminal_split_and_monotonic_bounds() -> None:
    words = _words_from_list(
        [
            ("In", 0, 200),
            ("this", 220, 480),
            ("quiet", 500, 900),
            ("town,", 920, 1300),
            ("nobody", 1320, 1750),
            ("ever", 1770, 2050),
            ("lies.", 2070, 2400),
            ("Really?", 2550, 3100),
            ("Nobody", 3200, 3600),
            ("in", 3620, 3780),
            ("forty", 3800, 4150),
            ("years", 4170, 4550),
            ("dared!", 4570, 5000),
        ]
    )
    segs = group_words_into_utterances([_raw_seg(words)], min_segment_sec=2.0, max_segment_sec=8.0)
    assert len(segs) == 2
    assert segs[0].source_text.endswith("lies.")
    assert segs[1].source_text.startswith("Really?")
    assert segs[0].end_ms <= segs[1].start_ms
    assert all(s.end_ms > s.start_ms for s in segs)


def test_avoids_mid_clause_split_on_short_260ms_breath() -> None:
    words = _words_from_list(
        [
            ("Every", 0, 400),
            ("single", 420, 800),
            ("winter", 820, 1300),
            ("night", 1320, 1700),
            ("she", 1720, 2100),  # 2.1s reached, NO punctuation
            ("knits", 2360, 2750),  # 260 ms breath gap
            ("me", 2770, 2950),
            ("a", 2970, 3100),
            ("sweater.", 3120, 3600),
        ]
    )
    segs = group_words_into_utterances(
        [_raw_seg(words)],
        min_silence_ms=250,
        min_segment_sec=2.0,
        max_segment_sec=8.0,
    )
    assert len(segs) == 1
    assert segs[0].source_text == "Every single winter night she knits me a sweater."


def test_hard_split_on_long_pause() -> None:
    words = _words_from_list(
        [
            ("Boom.", 0, 500),
            ("Silence", 1250, 1800),  # 750 ms pause >= 600 ms hard split
            ("fell", 1820, 2200),
            ("fast.", 2220, 2700),
        ]
    )
    segs = group_words_into_utterances(
        [_raw_seg(words)],
        min_silence_ms=250,
        min_segment_sec=2.0,
        max_segment_sec=8.0,
    )
    # Note: orphan merge checks gap < 400 ms, so 750 ms gap MUST stay split
    assert len(segs) == 2
    assert segs[0].source_text == "Boom."
    assert segs[1].source_text == "Silence fell fast."


def test_max_duration_ceiling_splits_at_clause_punct() -> None:
    words = _words_from_list(
        [
            ("When", 0, 800),
            ("the", 850, 1400),
            ("giant", 1450, 2200),
            ("stepped", 2250, 3000),
            ("closer,", 3050, 3900),
            ("every", 4000, 4800),
            ("window", 4850, 5700),
            ("shook", 5750, 6600),
            ("violently", 6650, 7600),
            ("all", 7650, 8400),
            ("night", 8450, 9100),
            ("long.", 9150, 9700),
        ]
    )
    segs = group_words_into_utterances([_raw_seg(words)], min_segment_sec=2.0, max_segment_sec=6.0)
    assert len(segs) >= 2
    assert segs[0].source_text.endswith("closer,")
    for a, b in zip(segs, segs[1:], strict=False):
        assert a.end_ms <= b.start_ms


def test_orphan_trailing_segment_merges_when_close() -> None:
    words = _words_from_list(
        [
            ("Nobody", 0, 600),
            ("ever", 620, 1200),
            ("dared", 1220, 1800),
            ("to", 1820, 2100),
            ("lie.", 2120, 2500),
            ("Ever.", 2650, 3100),  # 450 ms orphan, 150 ms gap -> merge
        ]
    )
    segs = group_words_into_utterances([_raw_seg(words)], min_segment_sec=2.0, max_segment_sec=8.0)
    assert len(segs) == 1
    assert segs[0].source_text == "Nobody ever dared to lie. Ever."


def test_drops_impossible_whisper_hallucination_tail_keeps_real_speech() -> None:
    raw = [
        _raw_seg(
            [
                {"word": "Somebody", "start_ms": 1000, "end_ms": 1500},
                {"word": "starts", "start_ms": 1550, "end_ms": 1950},
                {"word": "lowering", "start_ms": 2000, "end_ms": 2500},
                {"word": "the", "start_ms": 2550, "end_ms": 2700},
                {"word": "ladder.", "start_ms": 2750, "end_ms": 3300},
            ]
        ),
        _raw_seg(
            [
                {
                    "word": "The little girl looks at her. The little girl looks at her.",
                    "start_ms": 4000,
                    "end_ms": 4240,
                }
            ]
        ),
        _raw_seg(
            [
                {
                    "word": "The little girl looks at her. The little girl looks at her.",
                    "start_ms": 4900,
                    "end_ms": 5040,
                }
            ]
        ),
    ]
    segs = group_words_into_utterances(raw, min_segment_sec=2.0, max_segment_sec=8.0)
    assert len(segs) == 1
    assert segs[0].source_text == "Somebody starts lowering the ladder."

    # Normal-paced intentional repetition must NOT be dropped.
    legit = [
        _raw_seg(
            [
                {"word": "Do", "start_ms": 0, "end_ms": 250},
                {"word": "not", "start_ms": 300, "end_ms": 600},
                {"word": "open", "start_ms": 650, "end_ms": 1050},
                {"word": "it.", "start_ms": 1100, "end_ms": 1400},
            ]
        ),
        _raw_seg(
            [
                {"word": "Do", "start_ms": 2200, "end_ms": 2450},
                {"word": "not", "start_ms": 2500, "end_ms": 2800},
                {"word": "open", "start_ms": 2850, "end_ms": 3250},
                {"word": "it.", "start_ms": 3300, "end_ms": 3600},
            ]
        ),
    ]
    legit_segs = group_words_into_utterances(legit, min_segment_sec=1.0, max_segment_sec=8.0)
    assert len(legit_segs) == 2
