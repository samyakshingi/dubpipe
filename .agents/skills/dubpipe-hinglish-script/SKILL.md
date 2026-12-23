---
name: dubpipe-hinglish-script
description: Write, tighten, and QC genre-matched Indian Hinglish dubbing scripts for DubPipe reels using the 11-video reference corpus rules (configs/style_guides/hinglish_genres.yaml) and pronunciation hygiene map (configs/glossaries/hi.yaml).
---

# DubPipe Hinglish Scriptwriting Skill

Use this skill whenever writing, revising, or auditing a Hindi/Hinglish dubbing script for a DubPipe reel (either manual locked script or Stage 5 prompt tuning).

## Single Source of Truth
- Genre & style rules: `configs/style_guides/hinglish_genres.yaml` (distilled from all 11 videos in `ref_docs/IMG_8303..8327.MP4`).
- Approved voice casting catalog: `configs/style_guides/voice_catalog.yaml` (`alec` / `en-GB` explicitly excluded; set `gemini_tts_voice: auto` or `speechify_voice: auto` for LLM-driven casting by genre & pacing).
- Pronunciation hygiene map: `configs/glossaries/hi.yaml` (Tier 2 replacements + Tier 4 `tts_pronunciation_fixes`).
- Core audio/sync constraints: `AGENTS.md` (single consistent voice, `<= 300 ms` max drift target, no `-shortest`, no silent fallbacks).

## Step-by-Step Workflow

### 1. Classify the Reel Genre & Code-Mix Target
Pick the closest genre from `configs/style_guides/hinglish_genres.yaml`:
| Genre | English Mix | Reference Cadence |
| :--- | :--- | :--- |
| `what_if_explainer` | ~35–40% | Witty absurd premise, dry smirk, tight twist |
| `finance_scam_thriller` | ~25–35% | Staccato `"है ना?"` hooks, bold `"But..."` turn, exact numbers |
| `nostalgic_pop_culture` | ~20–25% | Shared childhood setup -> heartfelt poetic inversion |
| `personal_finance_micro_story` | ~15–25% | Shocking stat hook + two-character micro-dialogue + comment prompt |
| `history_social_explainer` | ~15–20% | Direct question + crisp thesis-to-twist + casual bhai CTA |
| `folklore_suspense_fable` | ~0–10% | Pure dramatic conversational Hindi — **never force English slang** |

### 2. Draft for Visual-Cut Sync (Two-Sided Budget First!)
Measure the original narrator's pacing (`manifest.segments[*].prosody.syllables_per_sec`):
- **Dramatic / suspense reels (`median < 4.8 syl/s`, e.g., `test_reel`):** target **`~5.9 aksharas/sec`** (measured TTS rate: `5.86–6.31 ak/s`).
- **Brisk science / factual explainers (`median >= 4.8 syl/s`, e.g., `test_reel2`):** target **`~7.2 aksharas/sec`** (measured TTS rate on BOTH Gemini `3.8` AND Speechify `simba-3.5`: **`~7.82 ak/s`**!).
- Use `dubpipe.quality.syllable_estimator.estimate_aksharas(line, "hi")` and enforce **BOTH sides** of the slot fill ratio: **`[0.85, 0.98]`** — avoid overflow (`>1.15x` stretch) **AND** avoid under-fill (`<0.82x`, roomy dead air that kills viewer retention and exposes faint background bleed!).
- **Keep core nouns & callbacks intact:** Never drop key technical terms (e.g., `"generator"`), and check before cutting whether a later reveal calls back to a setup word. Trim filler pronouns/verb tails (`"रहता है"`, `"कहना पड़ता है कि"`, `"जाकर"`, `"बोला था"`) only when genuinely over budget.
- **No adjacent duplication:** Never end segment `N` with the reveal noun that opens segment `N+1` (e.g., ending seg 23 with `"कंटेनमेंट बिल्डिंग"` when seg 24 starts with `"यही है कंटेनमेंट बिल्डिंग"`).
- **Respect hard segment pauses:** Never break a tight syntactic clause across two segments separated by a silence or scene cut. Let each segment land as a speakable beat.

### 3. Idiomatic Indian Hinglish Rewrite Rules
- Never translate word-for-word (`"got an A"` → `"मेरा ए ग्रेड आया"`, `"Follow for part two"` → `"पार्ट टू के लिए फॉलो करो।"`).
- Use natural spoken Hindi connectors with everyday English nouns when the genre permits (`जायंट`, `टाउन`, `डाइनर`, `मेयर`, `ग्रैंडमा`, `स्वेटर`, `होमवर्क`, `बैकयार्ड`, `रूफ़`, `सीक्रेट`, `सिस्टम`).
- **Ban list (zero tolerance):**
  - Broken abbreviations: `ग्रैमा`, `बुनदे`.
  - Forced shuddh Hindi in modern reels: `दैत्य`, `विशालकाय`, `कस्बा`, `कस्बे`, `शुक्रिया`, `पालन करें`, `स्थानांतरित`.
  - Unvoiced stage-whisper hiss or room/radio EQ shifts in acting directions (always keep one consistent close-mic chest voice; express dread via `"hushed low-chest tension"`).

### 4. Script & Pronunciation Hygiene Before TTS
- **Automated Stage 5 (`gemini_api`):** Devanagari script ONLY (`ZERO` raw Latin letters in `target_text`), declarative lines end with `।`.
- **Manual mixed-script tests (Speechify / Gemini 3.8):** Pass spoken text through `configs/glossaries/hi.yaml -> tts_pronunciation_fixes` (`Diner` → `डाइनर`, `Mayor` → `मेयर`, `Grandma` → `ग्रैंडमा`, `Sweater` → `स्वेटर`).
- **SSML safety:** Never rely on em-dashes (`—`) converting to `<break>` inside Speechify `<prosody>` — replace `—` with `, ` (handled automatically by `build_speechify_ssml`).
- **Gemini 3.* TTS safety:** Never put prose acting directions inside `contents[0].parts[0].text` for `gemini-3.*-tts` (it rejects `systemInstruction` and can read directions aloud). Send pure spoken text only.

### 5. Pre-TTS Sanity & Deployment Readiness Checklist
1. 1-to-1 segment ID coverage matches manifest; zero adjacent-segment phrase duplications.
2. **Two-sided fill check:** Estimated total duration (`total_ak / genre_real_rate`) hits **`0.85–0.98×` of total slot duration** — no bloated lines forcing `>1.15x` stretch AND no sparse lines (`<0.72×` target rate on slots `>= 2.2s`) creating dead air.
3. Zero banned words (`ग्रैमा`, `बुनदे`, `दैत्य`, `कस्बा`, `शुक्रिया`), zero raw Latin letters in Stage 5 Devanagari output, and zero em-dashes (`—`) sent to Speechify SSML.
4. Every setup/callback pair and core technical term preserved.
5. `voice_catalog.yaml` respected (`alec` / `en-GB` excluded; `voice: auto` casts from approved pool).
6. For `folklore_suspense_fable`, English ratio stays `<= 10%`; for modern explainers, Hinglish feels effortless rather than textbook.
7. **Post-run checks (mandatory before shipping any reel):**
   - Stage 8 QC passes (`<= 20 ms` A/V delta, `0` clipping warnings, `<= 0.42` internal silence ratio threshold).
   - For SFX-only reels (`bgm_rms_dbfs < -45.0`), confirm Stage 8 SFX-bed bleed gate silenced faint source-language whispers during gaps while keeping loud SFX (`>= -42 dBFS`) intact.
   - Listen end-to-end for pronunciation glitches, pacing gaps, read-aloud directions, or residual vocal bleed.
   - Verify honest model telemetry (`models_used`, `fallback_used`, `fallback_reason`) and zero leaked API keys in manifests/reports.
   - If TTS stepped models mid-reel (e.g., `3.8-flash-tts -> 3.1-flash-tts-preview`), listen at the seam for timbre shift — for publish runs, re-synthesize the full reel on one uniform model.
   - Key-rotator resilience check: `404` model-unavailable errors rotate immediately per `(key, model)` (6h TTL) and `primary_transient_max_attempts=2` avoids stalling during `503` outages.
