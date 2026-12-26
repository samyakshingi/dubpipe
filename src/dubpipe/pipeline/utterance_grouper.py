"""Pure-Python sentence- and breath-bounded word grouper for Stage 3."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from dubpipe.models.manifest import Segment

_TERMINAL_RE = re.compile(r"""[.?!।]["'”’\)\]]*$""")
_CLAUSE_RE = re.compile(r"""[,;:—–]["'”’\)\]]*$""")


@dataclass(frozen=True)
class _WordToken:
    word: str
    start_ms: int
    end_ms: int
    avg_logprob: float
    no_speech_prob: float


def _has_terminal_punct(text: str) -> bool:
    return bool(_TERMINAL_RE.search(text.strip()))


def _has_clause_punct(text: str) -> bool:
    return bool(_CLAUSE_RE.search(text.strip()))


def _normalize_text(words: list[_WordToken]) -> str:
    joined = " ".join(w.word.strip() for w in words if w.word.strip())
    return re.sub(r"\s+", " ", joined).strip()


def _flatten_words(raw_segments: list[dict[str, Any]]) -> list[_WordToken]:
    tokens: list[_WordToken] = []
    for seg in raw_segments:
        seg_lp = float(seg.get("avg_logprob", 0.0))
        seg_nsp = float(seg.get("no_speech_prob", 0.0))
        words = seg.get("words") or []
        if words:
            for w in words:
                txt = str(w.get("word", "")).strip()
                if not txt:
                    continue
                s_ms = max(0, int(w["start_ms"]))
                e_ms = max(s_ms + 20, int(w["end_ms"]))
                tokens.append(
                    _WordToken(
                        word=txt,
                        start_ms=s_ms,
                        end_ms=e_ms,
                        avg_logprob=seg_lp,
                        no_speech_prob=seg_nsp,
                    )
                )
        else:
            txt = str(seg.get("text", "")).strip()
            if txt:
                s_ms = max(0, int(seg["start_ms"]))
                e_ms = max(s_ms + 20, int(seg["end_ms"]))
                tokens.append(
                    _WordToken(
                        word=txt,
                        start_ms=s_ms,
                        end_ms=e_ms,
                        avg_logprob=seg_lp,
                        no_speech_prob=seg_nsp,
                    )
                )

    tokens.sort(key=lambda t: (t.start_ms, t.end_ms))
    return tokens


def _choose_ceiling_split_index(buf: list[_WordToken]) -> int:
    """Choose best split point (1..len(buf)-1) in the second half of an overflowing buffer."""
    n = len(buf)
    if n <= 1:
        return n
    half = max(1, n // 2)

    # Priority 1: terminal punctuation in second half
    for i in range(n - 1, half - 1, -1):
        if _has_terminal_punct(buf[i].word):
            return i + 1

    # Priority 2: largest internal pause >= 120 ms in second half
    best_gap = -1
    best_gap_idx: int | None = None
    for i in range(half, n):
        gap = buf[i].start_ms - buf[i - 1].end_ms
        if gap >= 120 and gap > best_gap:
            best_gap = gap
            best_gap_idx = i
    if best_gap_idx is not None:
        return best_gap_idx

    # Priority 3: clause punctuation in second half
    for i in range(n - 1, half - 1, -1):
        if _has_clause_punct(buf[i].word):
            return i + 1

    # Priority 4: close entire buffer before the overflowing word
    return n


def _norm_compare(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]+", "", text.lower()).strip()


def _has_impossible_repeat_loop(text: str) -> bool:
    """Detect a >=3-word phrase repeated consecutively >=2 times inside one segment."""
    words = _norm_compare(text).split()
    n = len(words)
    if n < 6:
        return False
    for phrase_len in range(3, n // 2 + 1):
        for start in range(0, n - 2 * phrase_len + 1):
            first = words[start : start + phrase_len]
            second = words[start + phrase_len : start + 2 * phrase_len]
            if first == second:
                return True
    return False


def _drop_whisper_hallucination_tail(segments: list[Segment]) -> list[Segment]:
    """Drop physically impossible trailing Whisper loop segments (>12.5 words/s repeated)."""
    cleaned = list(segments)
    while len(cleaned) >= 2:
        cur = cleaned[-1]
        prev = cleaned[-2]
        cur_words = _norm_compare(cur.source_text).split()
        dur_ms = max(0, cur.end_ms - cur.start_ms)
        too_fast = len(cur_words) >= 3 and dur_ms < len(cur_words) * 80
        same_as_prev = (
            bool(cur_words)
            and _norm_compare(cur.source_text) == _norm_compare(prev.source_text)
        )
        if too_fast and (same_as_prev or _has_impossible_repeat_loop(cur.source_text)):
            cleaned.pop()
            continue
        break
    return cleaned


def group_words_into_utterances(
    raw_segments: list[dict[str, Any]],
    *,
    min_silence_ms: int = 250,
    min_segment_sec: float = 2.0,
    max_segment_sec: float = 8.0,
) -> list[Segment]:
    """Group Whisper word timestamps into sentence- and breath-bounded Segment objects."""
    tokens = _flatten_words(raw_segments)
    if not tokens:
        return []

    min_ms = int(round(min_segment_sec * 1000))
    max_ms = int(round(max_segment_sec * 1000))
    hard_pause_ms = max(600, min_silence_ms * 2)
    soft_pause_dur_ms = int(round(max_ms * 0.70))

    groups: list[list[_WordToken]] = []
    buf: list[_WordToken] = []

    for idx, tok in enumerate(tokens):
        if buf and (tok.end_ms - buf[0].start_ms) > max_ms:
            split_at = _choose_ceiling_split_index(buf)
            if split_at >= len(buf):
                groups.append(buf)
                buf = [tok]
            else:
                groups.append(buf[:split_at])
                buf = buf[split_at:] + [tok]
        else:
            buf.append(tok)

        if idx == len(tokens) - 1:
            continue

        next_tok = tokens[idx + 1]
        gap_ms = next_tok.start_ms - tok.end_ms
        buf_dur_ms = buf[-1].end_ms - buf[0].start_ms

        # Rule 1: Complete sentence boundary >= min_segment_sec
        if _has_terminal_punct(tok.word) and buf_dur_ms >= min_ms:
            groups.append(buf)
            buf = []
            continue

        # Rule 2: Hard split on very long pause (preserves music/suspense breaks)
        if gap_ms >= hard_pause_ms:
            groups.append(buf)
            buf = []
            continue

        # Rule 3: Soft pause split only at clause/sentence punctuation or >= 70% max duration
        if (
            gap_ms >= min_silence_ms
            and buf_dur_ms >= min_ms
            and (
                _has_terminal_punct(tok.word)
                or _has_clause_punct(tok.word)
                or buf_dur_ms >= soft_pause_dur_ms
            )
        ):
            groups.append(buf)
            buf = []

    if buf:
        groups.append(buf)

    # Post-pass: merge short orphan segment (< 0.8s) if close (< 400 ms) and within ceiling + 1.5s
    orphan_limit_ms = max_ms + 1500
    merged: list[list[_WordToken]] = []
    for grp in groups:
        if not merged:
            merged.append(grp)
            continue
        prev = merged[-1]
        prev_dur = prev[-1].end_ms - prev[0].start_ms
        cur_dur = grp[-1].end_ms - grp[0].start_ms
        gap = grp[0].start_ms - prev[-1].end_ms
        combined_dur = grp[-1].end_ms - prev[0].start_ms
        if (cur_dur < 800 or prev_dur < 800) and gap < 400 and combined_dur <= orphan_limit_ms:
            merged[-1] = prev + grp
        else:
            merged.append(grp)

    segments: list[Segment] = []
    prev_end_ms = 0
    for idx, grp in enumerate(merged, start=1):
        start_ms = max(prev_end_ms, grp[0].start_ms)
        end_ms = max(start_ms + 20, grp[-1].end_ms)
        mean_lp = round(sum(w.avg_logprob for w in grp) / len(grp), 4)
        max_nsp = round(max(w.no_speech_prob for w in grp), 4)
        segments.append(
            Segment(
                id=idx,
                start_ms=start_ms,
                end_ms=end_ms,
                source_text=_normalize_text(grp),
                avg_logprob=mean_lp,
                asr_confidence=mean_lp,
                no_speech_prob=max_nsp,
            )
        )
        prev_end_ms = end_ms

    return _drop_whisper_hallucination_tail(segments)
