"""Collision-proof `fr:<action>:<job_id>[:<arg>]` callback grammar and inline keyboards."""

from __future__ import annotations

from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

_VALID_ACTIONS = frozenset(
    {
        "approve",
        "postnow",
        "editdub",
        "editcap",
        "redubmenu",
        "redub",
        "copycap",
        "delay",
        "decline",
        "back",
    }
)
_VALID_REDUB_ARGS = frozenset({"gemini", "speechify", "full"})


@dataclass(frozen=True)
class ParsedCallback:
    """Validated inline keyboard callback payload."""

    action: str
    job_id: int
    arg: str | None = None


def _cb(action: str, job_id: int, arg: str | None = None) -> str:
    data = f"fr:{action}:{int(job_id)}" if arg is None else f"fr:{action}:{int(job_id)}:{arg}"
    if len(data.encode("utf-8")) > 64:
        raise ValueError(f"Telegram callback_data exceeds 64 bytes: {data!r}")
    return data


def parse_callback_data(data: str | None) -> ParsedCallback | None:
    """Parse `fr:<action>:<job_id>[:<arg>]` deterministically without raising."""
    if not data or not isinstance(data, str):
        return None
    if len(data.encode("utf-8")) > 64:
        return None
    parts = data.split(":")
    if len(parts) not in (3, 4) or parts[0] != "fr":
        return None
    action = parts[1].strip().lower()
    if action not in _VALID_ACTIONS:
        return None
    if not parts[2].isdigit():
        return None
    job_id = int(parts[2])
    if job_id <= 0:
        return None
    arg: str | None = None
    if len(parts) == 4:
        arg = parts[3].strip().lower()
        if not arg:
            return None
        if action == "redub" and arg not in _VALID_REDUB_ARGS:
            return None
    elif action == "redub":
        return None
    return ParsedCallback(action=action, job_id=job_id, arg=arg)


def build_approval_keyboard(job_id: int) -> InlineKeyboardMarkup:
    """Build the 8-button FlowRelay DM Approval Studio inline keyboard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve (IST)", callback_data=_cb("approve", job_id)),
                InlineKeyboardButton("⚡ Post Now", callback_data=_cb("postnow", job_id)),
            ],
            [
                InlineKeyboardButton("🎬 Edit Dub / Voice", callback_data=_cb("editdub", job_id)),
                InlineKeyboardButton("📝 Edit Caption", callback_data=_cb("editcap", job_id)),
            ],
            [
                InlineKeyboardButton("🔄 Re-dub", callback_data=_cb("redubmenu", job_id)),
                InlineKeyboardButton("📋 Copy Caption", callback_data=_cb("copycap", job_id)),
            ],
            [
                InlineKeyboardButton("⏳ Delay +2h", callback_data=_cb("delay", job_id)),
                InlineKeyboardButton("❌ Decline", callback_data=_cb("decline", job_id)),
            ],
        ]
    )


def build_redub_keyboard(job_id: int) -> InlineKeyboardMarkup:
    """Build the Re-dub provider/stage submenu."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎙️ Re-roll Gemini TTS", callback_data=_cb("redub", job_id, "gemini")
                ),
            ],
            [
                InlineKeyboardButton(
                    "🔊 Switch to Speechify", callback_data=_cb("redub", job_id, "speechify")
                ),
            ],
            [
                InlineKeyboardButton(
                    "🧠 Full Re-translate + Dub", callback_data=_cb("redub", job_id, "full")
                ),
            ],
            [
                InlineKeyboardButton("⬅️ Back", callback_data=_cb("back", job_id)),
            ],
        ]
    )
