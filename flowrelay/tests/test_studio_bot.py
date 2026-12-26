"""Offline tests for StudioBot auth guard, callbacks, approval cards, and restart-safe edits."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut

from flowrelay.bot.keyboards import (
    build_approval_keyboard,
    build_redub_keyboard,
    parse_callback_data,
)
from flowrelay.bot.studio_bot import BOT_COMMANDS, StudioBot
from flowrelay.config.settings import settings
from flowrelay.database.migrations import ensure_schema
from flowrelay.database.models import (
    DubRun,
    EditingSession,
    Job,
    JobStatus,
    MediaType,
    Post,
    ReviewStatus,
)
from flowrelay.database.session import create_session_factory, create_sqlite_engine
from flowrelay.publishers.base import BasePublisher, PublishResult
from flowrelay.workers.dubpipe_client import DubPipeCommandResult


class _FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.videos: list[dict] = []

    async def send_message(self, **kwargs) -> None:
        self.messages.append(kwargs)

    async def send_video(self, **kwargs) -> None:
        data = kwargs["video"].read() if hasattr(kwargs["video"], "read") else b""
        self.videos.append({**kwargs, "byte_len": len(data)})


class _FakeQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answered = False
        self.edited_texts: list[str] = []
        self.edited_markups: list[object] = []

    async def answer(self) -> None:
        self.answered = True

    async def edit_message_text(self, text: str, **_kwargs) -> None:
        self.edited_texts.append(text)

    async def edit_message_reply_markup(self, reply_markup=None, **_kwargs) -> None:
        self.edited_markups.append(reply_markup)


class _FakeQueue:
    def __init__(self) -> None:
        self._queue: asyncio.Queue = asyncio.Queue()
        self.redubs: list[tuple[int, Path | None, str]] = []
        self.feedbacks: list[tuple[int, str]] = []

    async def enqueue_redub(self, job_id: int, *, config_path=None, force_stage="synthesize", **_kw):
        self.redubs.append((job_id, config_path, force_stage))
        return True

    async def enqueue_feedback_edit(self, job_id: int, note: str) -> tuple[bool, str]:
        self.feedbacks.append((job_id, note))
        return True, "Updated line 2 and switched voice to Orus."

    async def enqueue_job(self, *_args, **_kwargs) -> bool:
        return True


class _FakePublisher(BasePublisher):
    def __init__(self) -> None:
        self.calls = 0

    async def publish_reel(self, video_url: str, caption: str, **_kw) -> PublishResult:
        del video_url, caption
        self.calls += 1
        return PublishResult(
            external_post_id="ig_123",
            permalink="https://instagram.com/reel/ig_123",
        )

    async def publish_single_image(self, image_url: str, caption: str) -> PublishResult:
        return await self.publish_reel(image_url, caption)

    async def publish_carousel(self, image_urls: list[str], caption: str) -> PublishResult:
        return await self.publish_reel(image_urls[0], caption)

    async def fetch_analytics(self, external_post_id: str) -> dict:
        del external_post_id
        return {}


class _FakeClient:
    async def inspect_job(self, dubpipe_job_id: str, config_path=None) -> DubPipeCommandResult:
        del config_path
        return DubPipeCommandResult(
            returncode=0,
            status="ok",
            stdout="{}",
            stderr_tail="",
            parsed_json={
                "job_id": dubpipe_job_id,
                "segments": [
                    {"id": 1, "target_text": "पहली लाइन।"},
                    {"id": 2, "target_text": "दूसरी लाइन।"},
                ],
            },
            elapsed_sec=0.1,
        )


def _seed_review_job(sf, serve_dir: Path, *, caption: str = "Killer Hinglish hook") -> int:
    serve_dir.mkdir(parents=True, exist_ok=True)
    staged = serve_dir / "job1_fr_1_hi.mp4"
    staged.write_bytes(b"FAKE_MP4")
    with sf() as db:
        job = Job(
            source_platform="telegram_channel",
            status=JobStatus.IN_REVIEW,
            ai_virality_score=90,
            ai_confidence_score=95,
        )
        db.add(job)
        db.flush()
        db.add(
            Post(
                job_id=job.job_id,
                media_type=MediaType.REEL,
                headline="Test Hook",
                cjp_caption=caption,
                hashtags=["#Hindi", "#Reels"],
                asset_paths=[str(staged)],
                review_status=ReviewStatus.PENDING,
            )
        )
        db.add(
            DubRun(
                job_id=job.job_id,
                dubpipe_job_id="fr_1_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                voice_used="gemini_preset_fenrir",
                genre_archetype="mystery_suspense",
                staged_media_filename=staged.name,
                qc_passed=True,
                qc_summary_json={"qc_warning_count": 0},
                models_used="translate=gemini-3.5-flash, synthesize=gemini-3.1-flash-tts-preview",
            )
        )
        db.commit()
        return int(job.job_id)


def test_callback_grammar_and_64_byte_limit() -> None:
    app_kb = build_approval_keyboard(99999)
    redub_kb = build_redub_keyboard(99999)
    all_buttons = [btn for row in [*app_kb.inline_keyboard, *redub_kb.inline_keyboard] for btn in row]
    assert len(all_buttons) == 12
    for btn in all_buttons:
        assert len(btn.callback_data.encode("utf-8")) <= 64
        parsed = parse_callback_data(btn.callback_data)
        assert parsed is not None and parsed.job_id == 99999

    for bad in ("", "pub_1", "fr:unknown:1", "fr:approve:abc", "fr:redub:1", "fr:redub:1:invalid"):
        assert parse_callback_data(bad) is None


@pytest.mark.asyncio
async def test_auth_guard_card_buttons_and_restart_safe_edits(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "bot.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    serve_dir = tmp_path / "media_out"
    long_caption = "A" * 2500
    job_id = _seed_review_job(sf, serve_dir, caption=long_caption)

    bot = _FakeBot()
    q = _FakeQueue()
    pub = _FakePublisher()
    studio = StudioBot(
        session_factory=sf,
        queue=q,
        client=_FakeClient(),
        publisher=pub,
        admin_chat_id="123456",
        tunnel_url="https://demo.trycloudflare.com",
        media_serve_dir=serve_dir,
        bot=bot,
    )

    # 1. Unauthorized chat rejected silently (0 DB changes, 0 replies)
    unauth_q = _FakeQuery(f"fr:postnow:{job_id}")
    unauth_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=999999),
        callback_query=unauth_q,
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await studio.handle_callback(unauth_upd, None)
    await studio.cmd_status(unauth_upd, None)
    assert unauth_q.answered is False
    assert unauth_upd.message.reply_text.call_count == 0
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job_id).one().status == JobStatus.IN_REVIEW

    # 2. Approval card splits 2,500-char caption cleanly (video caption <= 1024 chars!)
    await studio.send_approval_card(job_id)
    assert len(bot.videos) == 1
    assert len(bot.videos[0]["caption"]) <= 1024
    assert len(bot.messages) == 1
    assert bot.messages[0]["reply_markup"] is not None
    assert long_caption in bot.messages[0]["text"]

    def _cb_upd(data: str):
        qry = _FakeQuery(data)
        return (
            SimpleNamespace(effective_chat=SimpleNamespace(id=123456), callback_query=qry),
            qry,
        )

    # 3. copycap / approve / delay / redub:speechify / postnow / decline
    upd, qry = _cb_upd(f"fr:copycap:{job_id}")
    await studio.handle_callback(upd, None)
    assert "#Hindi" in bot.messages[-1]["text"]

    upd, qry = _cb_upd(f"fr:approve:{job_id}")
    await studio.handle_callback(upd, None)
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job_id).one().status == JobStatus.APPROVED

    upd, qry = _cb_upd(f"fr:delay:{job_id}")
    await studio.handle_callback(upd, None)
    with sf() as db:
        assert db.query(Post).filter_by(job_id=job_id).one().target_publish_time is not None

    upd, qry = _cb_upd(f"fr:redub:{job_id}:speechify")
    await studio.handle_callback(upd, None)
    assert q.redubs[-1][1] == settings.SPEECHIFY_CONFIG_PATH

    upd, qry = _cb_upd(f"fr:postnow:{job_id}")
    await studio.handle_callback(upd, None)
    await asyncio.gather(*list(studio._bg_tasks))
    assert pub.calls == 1
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job_id).one().status == JobStatus.PUBLISHED

    # 4. Restart-safe dub_feedback session
    upd, _ = _cb_upd(f"fr:editdub:{job_id}")
    await studio.handle_callback(upd, None)
    with sf() as db:
        assert db.query(EditingSession).filter_by(chat_id="123456").one().mode == "dub_feedback"

    # Simulate process restart with brand new StudioBot instance
    studio2 = StudioBot(
        session_factory=sf,
        queue=q,
        client=_FakeClient(),
        publisher=pub,
        admin_chat_id="123456",
        tunnel_url="https://demo.trycloudflare.com",
        media_serve_dir=serve_dir,
        bot=bot,
    )
    reply_mock = AsyncMock()
    await studio2.handle_admin_text(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123456),
            message=SimpleNamespace(text="2: नई लाइन\nvoice: Orus", reply_text=reply_mock),
        ),
        None,
    )
    assert q.feedbacks == [(job_id, "2: नई लाइन\nvoice: Orus")]
    with sf() as db:
        assert db.query(EditingSession).filter_by(chat_id="123456").first() is None

    # 5. editcap updates body + trailing hashtags cleanly
    upd, _ = _cb_upd(f"fr:editcap:{job_id}")
    await studio2.handle_callback(upd, None)
    await studio2.handle_admin_text(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123456),
            message=SimpleNamespace(text="New hook\n\n#hindi #reels", reply_text=AsyncMock()),
        ),
        None,
    )
    with sf() as db:
        p = db.query(Post).filter_by(job_id=job_id).one()
        assert p.cjp_caption == "New hook"
        assert p.hashtags == ["#hindi", "#reels"]
        assert db.query(EditingSession).filter_by(chat_id="123456").first() is None

    # 6. /cancel clears active edit session
    upd, _ = _cb_upd(f"fr:editcap:{job_id}")
    await studio2.handle_callback(upd, None)
    await studio2.cmd_cancel(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123456),
            message=SimpleNamespace(reply_text=AsyncMock()),
        ),
        None,
    )
    with sf() as db:
        assert db.query(EditingSession).filter_by(chat_id="123456").first() is None

    # 7. decline removes staged file
    upd, _ = _cb_upd(f"fr:decline:{job_id}")
    await studio2.handle_callback(upd, None)
    assert not (serve_dir / "job1_fr_1_hi.mp4").exists()
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job_id).one().status == JobStatus.DECLINED

    engine.dispose()


@pytest.mark.asyncio
async def test_send_approval_card_video_meta_models_and_timeout_fallback(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "bot_timeout.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    serve_dir = tmp_path / "media_out"
    serve_dir.mkdir(parents=True, exist_ok=True)
    staged = serve_dir / "job3_fr_3_hi.mp4"

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=180x320:d=2:r=15",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(staged),
            ],
            check=True,
            capture_output=True,
        )
    else:
        staged.write_bytes(b"FAKE_MP4")

    full_models = (
        "separate=model_bs_roformer_ep_317_sdr_12.9755.ckpt, "
        "transcribe=large-v3-turbo, translate=gemini-3.5-flash, "
        "synthesize=gemini-3.1-flash-tts-preview, "
        "align=strict_p1/ffmpeg_librubberband, mix_remux=ffmpeg_copy_aac"
    )
    with sf() as db:
        job = Job(
            source_platform="telegram_channel",
            status=JobStatus.IN_REVIEW,
            ai_virality_score=88,
            ai_confidence_score=91,
        )
        db.add(job)
        db.flush()
        db.add(
            Post(
                job_id=job.job_id,
                media_type=MediaType.REEL,
                headline="Vertical Test Hook",
                cjp_caption="Full Hinglish caption body.",
                hashtags=["#Hindi", "#Reels"],
                asset_paths=[str(staged)],
                review_status=ReviewStatus.PENDING,
            )
        )
        db.add(
            DubRun(
                job_id=job.job_id,
                dubpipe_job_id="fr_3_hi",
                dub_config="configs/expressive_gemini.yaml",
                target_lang="hi",
                voice_used="gemini_preset_fenrir",
                genre_archetype="what_if_explainer",
                staged_media_filename=staged.name,
                qc_passed=True,
                qc_summary_json={"qc_warning_count": 0},
                models_used=full_models,
            )
        )
        db.commit()
        job_id = int(job.job_id)

    # Case A: normal upload passes generous timeouts, full models line, and probed 9:16 metadata
    bot = _FakeBot()
    studio = StudioBot(
        session_factory=sf,
        queue=_FakeQueue(),
        client=_FakeClient(),
        admin_chat_id="123456",
        media_serve_dir=serve_dir,
        bot=bot,
    )
    await studio.send_approval_card(job_id)
    assert len(bot.videos) == 1
    vid_call = bot.videos[0]
    assert vid_call["write_timeout"] >= 120
    assert vid_call["read_timeout"] >= 120
    assert "synthesize=gemini-3.1-flash-tts-preview" in vid_call["caption"]
    assert len(vid_call["caption"]) <= 1024
    if ffmpeg_bin and shutil.which("ffprobe"):
        assert vid_call["width"] == 180
        assert vid_call["height"] == 320
        assert vid_call["duration"] == 2
    assert len(bot.messages) == 1
    assert bot.messages[0]["reply_markup"] is not None

    # Case B: send_video ACK times out -> 8-button caption card is STILL delivered!
    class _TimeoutBot(_FakeBot):
        async def send_video(self, **kwargs) -> None:
            del kwargs
            raise TimedOut("ReadTimeout waiting for Telegram ACK")

    timeout_bot = _TimeoutBot()
    studio_to = StudioBot(
        session_factory=sf,
        queue=_FakeQueue(),
        client=_FakeClient(),
        admin_chat_id="123456",
        media_serve_dir=serve_dir,
        bot=timeout_bot,
    )
    await studio_to.send_approval_card(job_id)
    assert len(timeout_bot.messages) == 1
    assert "ACK timed out" in timeout_bot.messages[0]["text"]
    assert "Full Hinglish caption body." in timeout_bot.messages[0]["text"]
    assert timeout_bot.messages[0]["reply_markup"] is not None
    assert len(timeout_bot.messages[0]["reply_markup"].inline_keyboard) > 0

    engine.dispose()


@pytest.mark.asyncio
async def test_add_to_queue_publishes_immediately_or_waits_for_2h_cooldown(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone

    engine = create_sqlite_engine(tmp_path / "queue_2h.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)
    serve_dir = tmp_path / "media_out"
    job1_id = _seed_review_job(sf, serve_dir, caption="First reel")

    kb = build_approval_keyboard(job1_id)
    assert kb.inline_keyboard[0][0].text == "✅ Add to Queue"

    pub = _FakePublisher()
    studio = StudioBot(
        session_factory=sf,
        queue=_FakeQueue(),
        client=_FakeClient(),
        publisher=pub,
        admin_chat_id="123456",
        tunnel_url="https://demo.trycloudflare.com",
        media_serve_dir=serve_dir,
        bot=_FakeBot(),
    )

    # Case 1: No post in last 2h -> publishes immediately!
    qry1 = _FakeQuery(f"fr:approve:{job1_id}")
    await studio.handle_callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=123456), callback_query=qry1),
        None,
    )
    assert "publishing" in qry1.edited_texts[-1].lower()
    await asyncio.gather(*list(studio._bg_tasks))
    assert pub.calls == 1
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job1_id).one().status == JobStatus.PUBLISHED

    # Case 2: Second job approved 30m after a PUBLISHED job -> held in queue (~90m left)
    with sf() as db:
        j1 = db.query(Job).filter_by(job_id=job1_id).one()
        j1.updated_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        j2 = Job(source_platform="telegram_channel", status=JobStatus.IN_REVIEW)
        db.add(j2)
        db.flush()
        db.add(
            Post(
                job_id=j2.job_id,
                media_type=MediaType.REEL,
                headline="Second",
                cjp_caption="Second reel",
                asset_paths=[str(serve_dir / "job1_fr_1_hi.mp4")],
            )
        )
        db.commit()
        job2_id = int(j2.job_id)

    qry2 = _FakeQuery(f"fr:approve:{job2_id}")
    await studio.handle_callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=123456), callback_query=qry2),
        None,
    )
    assert "cooldown active" in qry2.edited_texts[-1].lower()
    assert len(studio._bg_tasks) == 0
    assert pub.calls == 1
    with sf() as db:
        assert db.query(Job).filter_by(job_id=job2_id).one().status == JobStatus.APPROVED

    engine.dispose()


@pytest.mark.asyncio
async def test_register_command_menu_and_help(tmp_path: Path) -> None:
    engine = create_sqlite_engine(tmp_path / "menu.db")
    ensure_schema(engine)
    sf = create_session_factory(engine)

    class _MenuBot(_FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.registered_commands = None
            self.registered_scope = None
            self.menu_button_call = None

        async def set_my_commands(self, commands, scope=None) -> None:
            self.registered_commands = list(commands)
            self.registered_scope = scope

        async def set_chat_menu_button(self, chat_id=None, menu_button=None) -> None:
            self.menu_button_call = (chat_id, menu_button)

    menu_bot = _MenuBot()
    studio = StudioBot(
        session_factory=sf,
        queue=_FakeQueue(),
        client=_FakeClient(),
        admin_chat_id="123456",
        media_serve_dir=tmp_path / "media_out",
        bot=menu_bot,
    )
    await studio.register_command_menu()
    assert menu_bot.registered_commands is not None
    assert [c.command for c in menu_bot.registered_commands] == [c for c, _ in BOT_COMMANDS]
    assert menu_bot.registered_scope.chat_id == 123456
    assert menu_bot.menu_button_call is not None
    assert menu_bot.menu_button_call[0] == 123456
    assert menu_bot.menu_button_call[1].type == "commands"

    help_reply = AsyncMock()
    await studio.cmd_help(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123456),
            message=SimpleNamespace(reply_text=help_reply),
        ),
        None,
    )
    help_text = help_reply.call_args.args[0]
    assert all(f"/{cmd}" in help_text for cmd, _ in BOT_COMMANDS)

    engine.dispose()
