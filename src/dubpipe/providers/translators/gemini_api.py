"""Primary V1 TranslatorProvider: Gemini Flash Dubbing Adapter & Acting Director."""

from __future__ import annotations

import base64
import json
import logging
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

from dubpipe.api_key_rotator.models import (
    CallSuccess,
    CheckpointCallback,
    KeyLease,
    ProviderCallError,
)
from dubpipe.api_key_rotator.rotator import CyclicKeyRotator
from dubpipe.config import AppConfig
from dubpipe.exceptions import (
    AllKeysExhaustedError,
    DubPipeError,
    NonRetryablePayloadError,
)
from dubpipe.models.manifest import ActingDirection, Segment, VoiceCasting
from dubpipe.providers.base import ProviderDescriptor, TranslationResult
from dubpipe.providers.cloud_base import HttpTransport, HttpxTransport, require_env_key
from dubpipe.providers.translators.glossary import (
    load_glossary,
    sanitize_target_tts_text,
    validate_target_script,
)
from dubpipe.providers.tts.voice_catalog import (
    format_voice_catalog_for_prompt,
    validate_voice_choice,
)
from dubpipe.quality.syllable_estimator import estimate_aksharas
from dubpipe.utils.paths import resolve_project_path

logger = logging.getLogger(__name__)

GEMINI_DESCRIPTOR = ProviderDescriptor(
    name="gemini_api",
    kind="translator",
    is_external=True,
    supported_langs=("hi", "mr", "ta", "te", "bn", "gu", "kn", "ml", "pa", "or", "ur"),
    license_note=(
        "Google Gemini Developer API (Free Tier / Pay-as-you-go; verify active model quota "
        "in AI Studio)"
    ),
)

_LANG_NAMES: dict[str, str] = {
    "hi": "Hindi",
    "mr": "Marathi",
    "ta": "Tamil",
    "te": "Telugu",
    "bn": "Bengali",
    "gu": "Gujarati",
    "kn": "Kannada",
    "ml": "Malayalam",
    "pa": "Punjabi",
    "or": "Odia",
    "ur": "Urdu",
}


class _GeminiDubbingItem(BaseModel):
    segment_id: int
    target_text: str
    emotion: str
    delivery_notes: str
    parler_caption: str
    tts_direction: str = ""
    exaggeration: float = Field(ge=0.45, le=0.95)
    cfg_weight: float = Field(default=0.0, ge=0.0, le=0.25)
    speaking_pace: Literal["slow", "normal", "fast"]


class _GeminiDubbingResponse(BaseModel):
    reel_genre_tone: str
    recommended_gemini_voice: str | None = None
    recommended_speechify_voice: str | None = None
    voice_selection_reason: str | None = None
    segments: list[_GeminiDubbingItem]


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def estimate_reel_target_rate(segments: list[Segment]) -> float:
    """Adapt Stage 5 Hindi akshara/sec budget to source narrator pacing.

    Empirical calibration across test_reel (dramatic suspense, src median 4.66 syl/s ->
    5.86-6.31 ak/s) vs test_reel2 (brisk explainer, src median 4.95 syl/s -> 7.82 ak/s).
    """
    sps_vals = [
        float(s.prosody.syllables_per_sec)
        for s in segments
        if s.prosody is not None and s.prosody.syllables_per_sec is not None
    ]
    if sps_vals:
        med = sorted(sps_vals)[len(sps_vals) // 2]
        if med >= 4.8:
            return 7.2
    return 5.9


def _slot_akshara_budget(slot_ms: int, aksharas_per_sec: float = 5.9) -> int:
    """Compute target spoken aksharas fitting comfortably inside `slot_ms`."""
    return max(2, round((max(slot_ms, 200) / 1000.0) * aksharas_per_sec))


def _load_genre_style_guide_summary() -> str:
    """Load concise 11-video genre/code-mix rules from configs/style_guides/hinglish_genres.yaml."""
    path = resolve_project_path("configs/style_guides/hinglish_genres.yaml")
    if not path.is_file():
        return ""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        genres = raw.get("genres") or {}
        if not isinstance(genres, dict) or not genres:
            return ""
        lines: list[str] = []
        for gkey, gval in genres.items():
            if not isinstance(gval, dict):
                continue
            mix = gval.get("english_mix_pct") or [0, 0]
            mix_s = f"{mix[0]}-{mix[1]}%" if isinstance(mix, list) and len(mix) == 2 else ""
            hook = str(gval.get("hook_pattern") or "").strip()
            cta = str(gval.get("cta_pattern") or "").strip()
            lines.append(f"   - {gkey} (English mix {mix_s}): {hook} CTA: {cta}")
        anti = raw.get("global_rules", {}).get("anti_patterns", {})
        banned_c = anti.get("broken_contractions") or []
        banned_s = anti.get("forced_shuddh_hindi") or []
        ban_note = ""
        if banned_c or banned_s:
            ban_note = f"   - BANNED WORDS: {', '.join([*banned_c, *banned_s])}.\n"
        if not lines:
            return ""
        return (
            "   GENRE CALIBRATION (match the reel's genre from the 11-video ref guide):\n"
            + "\n".join(lines)
            + "\n"
            + ban_note
        )
    except (OSError, yaml.YAMLError):
        return ""


def _style_instructions(style: str, lang_name: str, target_lang: str = "hi") -> str:
    if target_lang == "mr":
        if style in ("light_hinglish", "conversational"):
            return (
                "Use crisp, natural conversational Pune/Mumbai Marathi creator storytelling "
                "(everyday English nouns like एल्गोरिदम, स्टार्टअप, व्हिडिओ, हॅबिट्स, पार्ट टू, "
                "फॉलो, कॉफी written phonetically in Devanagari script ONLY — ZERO raw Latin "
                "letters in target_text). Avoid stiff textbook words ('कलनविधी', 'सुसंगतता', "
                "'अधिसूचना'). End declarative lines with Devanagari danda `।`."
            )
        return "Use clean, natural formal Marathi vocabulary written strictly in Devanagari script."
    if target_lang == "ta":
        if style in ("light_hinglish", "conversational"):
            return (
                "Use crisp, natural conversational spoken Tamil storytelling (everyday English "
                "nouns like அல்காரிதம், ஸ்டார்ட்அப், வீடியோ, டோபமைன், ஃபாலோ, பார்ட் டூ, "
                "காபி written phonetically in Tamil script ONLY — ZERO raw Latin letters in "
                "target_text). Use standard `.`, `?`, `!` punctuation (never Devanagari `।`)."
            )
        return "Use clean, natural formal Tamil vocabulary written strictly in Tamil script."
    if style == "light_hinglish":
        guide = _load_genre_style_guide_summary()
        return (
            f"Use crisp, witty, modern Indian creator {lang_name} + Hinglish modeled on "
            "viral Indian storytelling reels (match the genre's natural English mix — "
            "~35-40% for 'What if' explainers, ~25-35% for finance thrillers, ~0-10% for "
            "classic folklore/fables — NEVER force English slang into period stories or "
            "clunky shuddh Hindi into modern reels). Keep everyday English nouns/adjectives "
            "natural (जायंट, टाउन, डाइनर, कॉफ़ी, ग्रैंडमा, स्वेटर, ऑनेस्टी, थैंक यू, हाइड एंड सीक, "
            "होमवर्क, टीचर, विंडो, शिप, मीटिंग, मेयर, ग्राउंड, फ़ोन, बूम, बैकयार्ड, रूफ़, स्क्रीन, "
            "कॉलिंग बडी, पार्ट टू, फ़ॉलो). Write phonetically in native Devanagari script ONLY — "
            "ZERO raw Latin/English letters in target_text.\n"
            + guide
            + "   - Keep setup/callback pairs intact and never split a tight clause across a hard "
            "segment pause."
        )
    if style == "conversational":
        return (
            f"Use clean everyday spoken {lang_name} with minimal English loanwords, written "
            "strictly in native script."
        )
    return f"Use formal, natural native {lang_name} vocabulary, written strictly in native script."


def _build_system_prompt(
    target_lang: str,
    style: str,
    *,
    shorten_mode: bool = False,
    has_audio: bool = False,
) -> str:
    lang_name = _LANG_NAMES.get(target_lang, target_lang)
    audio_rule = (
        "LISTEN CAREFULLY to the attached original narrator audio track (vocals only) and mirror "
        "every real vocal cue — whispers, breath catches, fear, tension, excitement, sarcasm, "
        "comedic smirks, sudden pauses, and volume drops/swells — rather than guessing from text "
        "alone. "
        if has_audio
        else ""
    )
    base = (
        f"You are a veteran Bollywood and Netflix India dubbing director adapting an English "
        f"single-narrator reel into punchy, expressive spoken {lang_name}.\n"
        "RULES:\n"
        "1. NEVER translate word-for-word. Adapt idioms, hooks, and punchlines naturally "
        "(e.g., 'I got an A' -> 'मेरा ए ग्रेड आया', 'Follow for part two' -> "
        "'पार्ट टू के लिए फॉलो करो।', 'hasn't moved an inch' -> 'एक इंच भी नहीं हिला').\n"
        f"2. {_style_instructions(style, lang_name, target_lang)}\n"
        "3. CRITICAL VISUAL-CUT SYNC: Every line MUST aim tightly near its `target_akshara_budget` "
        "(target 0.85-0.98x slot fill — NOT bloated AND NOT half-empty with awkward dead air!). "
        "Drop filler pronouns and wordy verb tails when a slot is tight, OR keep full natural "
        "explanations/examples intact on brisk explainers so Hindi flows right up to "
        "each cut without long empty pauses. Keep EVERY core story beat, reveal, and punchline.\n"
        "4. PUNCTUATION: End declarative Hindi/Marathi lines with Devanagari danda `।` (never "
        "bare ASCII `.`); for Tamil use standard `.`, `?`, `!` (never `।`). Use `,`, `?`, `!`, "
        "and `...` sparingly for crisp breath beats (no excessive pauses).\n"
        f"5. ACTING DIRECTION: {audio_rule}Use relative rms_dbfs and syllables_per_sec to shape "
        "a vivid, cinematic emotional arc (intrigue -> dry deadpan comedy -> warm comfort -> "
        "sudden chill -> escalating panic -> tight dread -> chilling climax -> crisp CTA).\n"
        "   - For `tts_direction`: write a crisp, playable voice-acting direction naming the "
        "exact emotion, pitch movement, stressed punch word, and pace shift (e.g., 'Tight, "
        'suspenseful close-mic voice; punch "एक इंच" then drop pitch on "नहीं"\'). CRITICAL '
        "VOICE CONSISTENCY: keep the narrator in the SAME warm close-mic chest voice at all "
        "times — for scary/secret lines specify 'hushed low-chest tension', NEVER noisy "
        "unvoiced stage-whisper hiss, radio/telephone EQ, or distant-room acoustics.\n"
        "   - For `parler_caption`: ALWAYS keep the narrator persona locked as 'Aman' (male "
        "narrator in a very clear, close-sounding studio recording with no background noise) "
        "and rely on concrete Parler-effective control tags: 'very expressive', 'animated', "
        "'low-pitched', 'high-pitched', 'monotone', 'slowly', 'slightly fast', 'fast', "
        "'urgent', 'excited', 'fearful', 'sad'. NEVER use flat boilerplate like 'balanced pitch'.\n"
        "6. Return an exact 1-to-1 match for every requested segment_id in `target_segments`.\n"
        "7. VOICE CASTING: Pick `recommended_gemini_voice`, `recommended_speechify_voice`, and "
        "a 1-sentence `voice_selection_reason` matching this reel's genre, mood, and pacing:\n"
        + format_voice_catalog_for_prompt()
    )
    if shorten_mode:
        base += (
            "\n7. SYNC-TIGHTENING PASS (CRITICAL): Rewrite each segment in `target_segments` "
            "so its word count is STRICTLY <= `target_max_words` (cutting `must_cut_by_pct`% "
            "of its length!). Drop filler pronouns, connectors, and wordy Hindi verb tails "
            "('रहता है', 'कहना पड़ता है कि', 'जाकर', 'उसे काटकर', 'बोला था') — turn them into "
            "ultra-punchy viral-reel Hinglish while KEEPING EVERY story fact, twist, and "
            "punchline! Example:\n"
            "  - 14 words -> 8 words: 'इस टाउन के जंगल में एक जायंट रहता है, और जब भी कोई झूठ "
            "बोलता है,' -> 'यहाँ जंगल में जायंट है—झूठ बोले तो,'\n"
            "  - 11 words -> 6 words: 'टाउन के कॉर्नर पर जो साइन था, उस पर लिखा था,' -> "
            "'टाउन के साइन पे लिखा था—'\n"
            "  - 12 words -> 7 words: 'और जब मेरे डॉग ने मेरा होमवर्क खा लिया, टीचर ने चेक "
            "किया।' -> 'डॉग ने होमवर्क खाया—टीचर ने चेक किया।'"
        )
    return base


def _encode_audio_inline_mp3(
    audio_path: Path,
    ffmpeg_bin: str,
    *,
    max_bytes: int = 12_000_000,
) -> dict[str, Any] | None:
    """Encode local WAV/audio to compact 16 kHz mono 32 kbps MP3 inlineData part."""
    try:
        if audio_path.suffix.lower() == ".mp3":
            mp3_bytes = audio_path.read_bytes()
        else:
            with tempfile.TemporaryDirectory(prefix="dubpipe_gem_audio_") as tmp_dir:
                tmp_mp3 = Path(tmp_dir) / "vocals.mp3"
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-i",
                        str(audio_path),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-b:a",
                        "32k",
                        "-f",
                        "mp3",
                        str(tmp_mp3),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                mp3_bytes = tmp_mp3.read_bytes()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "Could not encode audio '%s' for multimodal Gemini dubbing; continuing text-only: %s",
            audio_path,
            exc,
        )
        return None

    if not mp3_bytes or len(mp3_bytes) > max_bytes:
        logger.warning(
            "Encoded MP3 for '%s' is empty or exceeds %d bytes (%d bytes); skipping inline audio.",
            audio_path,
            max_bytes,
            len(mp3_bytes),
        )
        return None

    return {
        "inlineData": {
            "mimeType": "audio/mp3",
            "data": base64.b64encode(mp3_bytes).decode("ascii"),
        }
    }


class GeminiTranslator:
    """Batched 1-request-per-reel Gemini Flash dubbing adapter & acting director."""

    descriptor: ProviderDescriptor = GEMINI_DESCRIPTOR

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: HttpTransport | None = None,
        rotator: CyclicKeyRotator | None = None,
        model_pool: list[str] | None = None,
    ) -> None:
        self.config = config
        self._injected_transport = transport is not None
        self.transport: HttpTransport = transport or HttpxTransport(
            max_retries=0, raise_on_network_error=True
        )
        self._rotator = rotator
        self._model_pool = list(model_pool) if model_pool else None
        self.last_elapsed_sec: float = 0.0
        self.last_reel_genre_tone: str | None = None
        self.last_voice_casting: VoiceCasting | None = None
        self.last_model_used: str = config.translation.gemini_model
        self.models_used: list[str] = []
        self.model_fallback_reasons: list[str] = []
        self.last_key_alias: str | None = None

    def reset_usage_tracking(self) -> None:
        self.models_used.clear()
        self.model_fallback_reasons.clear()

    def _effective_model_pool(self) -> list[str]:
        if self._model_pool:
            return self._model_pool
        primary = self.config.translation.gemini_model
        pool = list(self.config.rotator.gemini_model_pool)
        if primary not in pool:
            return [primary, *pool]
        return pool

    def _endpoint_url(self, model_name: str | None = None) -> str:
        model = model_name or self.config.translation.gemini_model
        return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def _resolve_rotator(self) -> CyclicKeyRotator | None:
        if self._rotator is not None:
            return self._rotator
        if self._injected_transport or not self.config.rotator.enabled:
            return None
        self._rotator = CyclicKeyRotator.from_config(self.config, sync_providers=("gemini",))
        return self._rotator

    def _serialize_segment(
        self,
        seg: Segment,
        *,
        target_lang: str = "hi",
        max_aksharas_override: int | None = None,
        target_rate: float = 5.9,
    ) -> dict[str, Any]:
        slot_ms = seg.end_ms - seg.start_ms
        budget = (
            max_aksharas_override
            if max_aksharas_override is not None
            else _slot_akshara_budget(slot_ms, aksharas_per_sec=target_rate)
        )
        prosody = seg.prosody
        item: dict[str, Any] = {
            "segment_id": seg.id,
            "slot_ms": slot_ms,
            "target_akshara_budget": budget,
            "source_text": seg.source_text,
            "current_target_text": seg.target_text,
            "rms_dbfs": prosody.rms_dbfs if prosody else None,
            "syllables_per_sec": prosody.syllables_per_sec if prosody else None,
            "pause_before_ms": prosody.pause_before_ms if prosody else None,
            "pause_after_ms": prosody.pause_after_ms if prosody else None,
        }
        if max_aksharas_override is not None and seg.target_text:
            cur_ak = max(1, estimate_aksharas(seg.target_text, target_lang))
            cur_words = max(1, len(seg.target_text.split()))
            ratio = min(0.95, max(0.35, max_aksharas_override / cur_ak))
            item["current_aksharas"] = cur_ak
            item["current_word_count"] = cur_words
            item["target_max_aksharas"] = max_aksharas_override
            item["target_max_words"] = max(2, min(cur_words - 1, round(cur_words * ratio)))
            item["must_cut_by_pct"] = max(10, min(60, round((1.0 - ratio) * 100)))
        return item

    def _call_and_parse(
        self,
        *,
        requested_segments: list[Segment],
        user_payload: dict[str, Any],
        target_lang: str,
        style: str,
        shorten_mode: bool,
        audio_path: Path | None = None,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> list[TranslationResult]:
        inline_audio: dict[str, Any] | None = None
        if audio_path is not None and audio_path.is_file():
            inline_audio = _encode_audio_inline_mp3(audio_path, self.config.binaries.ffmpeg)

        user_parts: list[dict[str, Any]] = []
        if inline_audio is not None:
            user_parts.append(inline_audio)
            user_parts.append(
                {
                    "text": (
                        "Attached is the original narrator vocal track for emotional, pacing, "
                        "whisper, and pause reference. Match the speaker's acting closely."
                    )
                }
            )
        user_parts.append({"text": json.dumps(user_payload, ensure_ascii=False)})

        payload = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": _build_system_prompt(
                            target_lang,
                            style,
                            shorten_mode=shorten_mode,
                            has_audio=inline_audio is not None,
                        )
                    }
                ]
            },
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": {
                "temperature": 0.45,
                "responseMimeType": "application/json",
                "responseJsonSchema": _GeminiDubbingResponse.model_json_schema(),
            },
        }
        timeout_sec = float(min(75, self.config.execution.worker_timeout_sec))

        def _send_once(api_key: str, model_name: str, _lease: KeyLease | None) -> CallSuccess:
            url = self._endpoint_url(model_name)
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            resp = self.transport.post_json(url, headers, payload, timeout=timeout_sec)
            if resp.status_code != 200 or not resp.json_body:
                err_text = resp.raw_bytes.decode("utf-8", errors="ignore").replace(
                    api_key, "<REDACTED>"
                )
                raise ProviderCallError(
                    f"Gemini API request failed (HTTP {resp.status_code}): {err_text[:400]}",
                    status_code=resp.status_code,
                    headers=resp.headers,
                    body_text=err_text,
                )
            cands = resp.json_body.get("candidates")
            cand0 = cands[0] if isinstance(cands, list) and cands else {}
            content = cand0.get("content") if isinstance(cand0, dict) else None
            parts = content.get("parts") if isinstance(content, dict) else None
            txt = parts[0].get("text") if isinstance(parts, list) and parts else None
            finish = cand0.get("finishReason") if isinstance(cand0, dict) else None
            if not isinstance(txt, str) or not txt.strip():
                raise ProviderCallError(
                    f"Gemini returned empty/no-text candidate (finishReason={finish!r})",
                    status_code=503,
                    headers=resp.headers,
                    body_text=f"finishReason={finish}",
                )
            if finish == "MAX_TOKENS":
                raise ProviderCallError(
                    f"Gemini truncated structured JSON output (finishReason={finish!r})",
                    status_code=503,
                    headers=resp.headers,
                    body_text=f"finishReason={finish}",
                )
            usage = resp.json_body.get("usageMetadata") or {}
            tokens_used = int(usage.get("totalTokenCount") or 0) if isinstance(usage, dict) else 0
            return CallSuccess(value=resp, http_status=resp.status_code, tokens_used=tokens_used)

        rotator = self._resolve_rotator()
        t0 = time.perf_counter()
        if rotator is not None:
            try:
                exec_res = rotator.execute(
                    provider="gemini",
                    model_pool=self._effective_model_pool(),
                    job_id=job_id,
                    fn=_send_once,
                    checkpoint_cb=checkpoint_cb,
                )
            except (AllKeysExhaustedError, NonRetryablePayloadError):
                raise
            resp = exec_res.value
            self.last_model_used = exec_res.model_name
            self.last_key_alias = exec_res.key_alias
            if exec_res.model_name not in self.models_used:
                self.models_used.append(exec_res.model_name)
            if exec_res.fallback_model_used:
                primary = self._effective_model_pool()[0]
                rsn = f"model stepped {primary} -> {exec_res.model_name}"
                if rsn not in self.model_fallback_reasons:
                    self.model_fallback_reasons.append(rsn)
        else:
            env_var = self.config.translation.gemini_api_key_env
            api_key = require_env_key(env_var, self.descriptor.name)
            try:
                resp = _send_once(api_key, self.config.translation.gemini_model, None).value
            except ProviderCallError as exc:
                raise DubPipeError(str(exc)) from None
            self.last_model_used = self.config.translation.gemini_model
            self.last_key_alias = env_var
        self.last_elapsed_sec = round(time.perf_counter() - t0, 2)

        raw_text = ""
        finish_reason: str | None = None
        try:
            cand0 = resp.json_body["candidates"][0]
            finish_reason = cand0.get("finishReason") if isinstance(cand0, dict) else None
            raw_text = cand0["content"]["parts"][0]["text"]
            parsed = _GeminiDubbingResponse.model_validate_json(raw_text)
        except (KeyError, IndexError, TypeError, ValidationError) as exc:
            tail = " ".join(raw_text[-240:].split()) if isinstance(raw_text, str) else ""
            raise DubPipeError(
                f"Failed to parse Gemini dubbing response "
                f"(finishReason={finish_reason!r}, tail={tail!r}): {exc}"
            ) from exc

        expected_ids = [s.id for s in requested_segments]
        expected_set = set(expected_ids)
        seen_ids: dict[int, _GeminiDubbingItem] = {}
        for item in parsed.segments:
            if item.segment_id in seen_ids:
                raise DubPipeError(f"Duplicate segment_id={item.segment_id} returned by Gemini.")
            seen_ids[item.segment_id] = item

        missing = [sid for sid in expected_ids if sid not in seen_ids]
        extra = [sid for sid in seen_ids if sid not in expected_set]
        if missing or extra:
            raise DubPipeError(f"Gemini segment_id mismatch (missing={missing}, extra={extra}).")

        self.last_reel_genre_tone = parsed.reel_genre_tone
        if not shorten_mode:
            gem_v = validate_voice_choice("gemini", parsed.recommended_gemini_voice)
            sp_v = validate_voice_choice("speechify", parsed.recommended_speechify_voice)
            self.last_voice_casting = VoiceCasting(
                genre_tone=parsed.reel_genre_tone,
                gemini_voice=gem_v,
                speechify_voice=sp_v,
                reason=(parsed.voice_selection_reason or "").strip() or None,
            )
        glossary_dir = resolve_project_path(self.config.translation.glossary_dir)
        rules = load_glossary(glossary_dir, target_lang)

        results: list[TranslationResult] = []
        for sid in expected_ids:
            item = seen_ids[sid]
            cleaned = sanitize_target_tts_text(item.target_text, rules, target_lang)
            is_valid, ratio = validate_target_script(cleaned, target_lang)
            if not is_valid:
                raise DubPipeError(
                    f"Gemini output for segment {sid} failed script check "
                    f"(lang={target_lang}, ratio={ratio:.2f}): {cleaned!r}"
                )
            results.append(
                TranslationResult(
                    segment_id=sid,
                    target_text=cleaned,
                    acting=ActingDirection(
                        emotion=item.emotion.strip() or "natural",
                        delivery_notes=item.delivery_notes.strip() or None,
                        parler_caption=item.parler_caption.strip() or None,
                        tts_direction=item.tts_direction.strip() or None,
                        exaggeration=_clamp(item.exaggeration, 0.25, 1.5),
                        cfg_weight=_clamp(item.cfg_weight, 0.0, 1.0),
                        speaking_pace=item.speaking_pace,
                    ),
                )
            )
        return results

    def translate_segments(
        self,
        segments: list[Segment],
        source_lang: str,
        target_lang: str,
        workspace_dir: Path,
        style: str = "light_hinglish",
        *,
        context_segments: list[Segment] | None = None,
        audio_path: Path | None = None,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> list[TranslationResult]:
        if not segments:
            return []
        del workspace_dir
        story_ctx = context_segments if context_segments is not None else segments
        target_rate = estimate_reel_target_rate(story_ctx)
        user_payload = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "style": style,
            "target_aksharas_per_sec": target_rate,
            "story_context_readonly": [
                {"segment_id": s.id, "source_text": s.source_text} for s in story_ctx
            ],
            "target_segments": [
                self._serialize_segment(s, target_lang=target_lang, target_rate=target_rate)
                for s in segments
            ],
        }
        return self._call_and_parse(
            requested_segments=segments,
            user_payload=user_payload,
            target_lang=target_lang,
            style=style,
            shorten_mode=False,
            audio_path=audio_path,
            job_id=job_id,
            checkpoint_cb=checkpoint_cb,
        )

    def rewrite_segments_shorter(
        self,
        overflow_items: list[tuple[Segment, int]],
        source_lang: str,
        target_lang: str,
        style: str = "light_hinglish",
        *,
        context_segments: list[Segment] | None = None,
        audio_path: Path | None = None,
        job_id: str | None = None,
        checkpoint_cb: CheckpointCallback | None = None,
    ) -> list[TranslationResult]:
        """Single-call Gemini shortening pass for overflowing segments (used by PRD-06)."""
        if not overflow_items:
            return []
        segs = [seg for seg, _ in overflow_items]
        story_ctx = context_segments if context_segments is not None else segs
        user_payload = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "style": style,
            "task": "shorten_overflowing_segments",
            "story_context_readonly": [
                {"segment_id": s.id, "source_text": s.source_text} for s in story_ctx
            ],
            "target_segments": [
                self._serialize_segment(seg, target_lang=target_lang, max_aksharas_override=max_ak)
                for seg, max_ak in overflow_items
            ],
        }
        return self._call_and_parse(
            requested_segments=segs,
            user_payload=user_payload,
            target_lang=target_lang,
            style=style,
            shorten_mode=True,
            audio_path=audio_path,
            job_id=job_id,
            checkpoint_cb=checkpoint_cb,
        )
