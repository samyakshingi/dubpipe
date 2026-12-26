"""Offline subprocess tests for DubPipeClient on Windows ProactorEventLoop."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from flowrelay.workers.dubpipe_client import EXIT_PAUSED_NO_KEYS, DubPipeClient

FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_dubpipe_cli.py"


@pytest.mark.asyncio
async def test_client_run_inspect_caption_feedback_and_pause_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        selector_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if selector_cls is not None:
            assert not isinstance(asyncio.get_event_loop_policy(), selector_cls)

    monkeypatch.setenv("FAKE_DUBPIPE_WS_DIR", str(tmp_path / "ws"))
    monkeypatch.setenv("FAKE_DUBPIPE_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("FAKE_DUBPIPE_MODE", "ok")

    default_client = DubPipeClient()
    assert default_client.cwd.is_absolute()
    assert (default_client.cwd / "flowrelay").is_dir()

    client = DubPipeClient([sys.executable, str(FAKE_CLI)], cwd=tmp_path, timeout_sec=10)

    run_res = await client.run_dub(
        tmp_path / "in.mp4",
        "j_ok",
        tmp_path / "cfg.yaml",
        "hi",
        "light_hinglish",
        voice="Fenrir",
    )
    assert run_res.status == "ok" and run_res.returncode == 0

    insp = await client.inspect_job("j_ok", tmp_path / "cfg.yaml")
    assert insp.status == "ok" and insp.parsed_json is not None
    assert insp.parsed_json["voice_used"] == "gemini_preset_fenrir"
    assert insp.parsed_json["qc_passed"] is True

    cap = await client.generate_caption("j_ok", "suspenseful tone", tmp_path / "cfg.yaml")
    assert cap.status == "ok" and cap.parsed_json is not None
    assert cap.parsed_json["headline"] == "Fake Viral Hook"

    fb = await client.apply_feedback("j_ok", "switch to Orus", tmp_path / "cfg.yaml")
    assert fb.status == "ok" and fb.parsed_json is not None
    assert fb.parsed_json["voice_override"] == "Orus"

    monkeypatch.setenv("FAKE_DUBPIPE_MODE", "exit_75")
    paused = await client.generate_caption("j_ok", None, tmp_path / "cfg.yaml")
    assert paused.returncode == EXIT_PAUSED_NO_KEYS == 75
    assert paused.status == "paused_no_keys"
    assert paused.parsed_json is not None
    assert paused.parsed_json["status"] == "paused_no_keys"


@pytest.mark.asyncio
async def test_client_secret_redaction_and_timeout_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DUBPIPE_MODE", "error_secret")
    client = DubPipeClient([sys.executable, str(FAKE_CLI)], cwd=tmp_path, timeout_sec=5)
    err = await client.inspect_job("j_err")
    assert err.status == "error" and err.returncode == 1
    assert "AIzaSyFAKE_SECRET" not in err.stderr_tail
    assert "super_secret_token" not in err.stderr_tail
    assert "<REDACTED" in err.stderr_tail

    monkeypatch.setenv("FAKE_DUBPIPE_MODE", "hang")
    fast_client = DubPipeClient([sys.executable, str(FAKE_CLI)], cwd=tmp_path, timeout_sec=1)
    timed_out = await fast_client.inspect_job("j_hang")
    assert timed_out.status == "error"
    assert "timed out" in timed_out.stderr_tail.lower()


@pytest.mark.asyncio
async def test_client_forces_utf8_subprocess_for_devanagari_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even if parent env disables UTF-8 mode, child must emit Devanagari cleanly (no cp1252 crash).
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    monkeypatch.setenv("FAKE_DUBPIPE_MODE", "ok")
    client = DubPipeClient([sys.executable, str(FAKE_CLI)], cwd=tmp_path, timeout_sec=10)
    fb = await client.apply_feedback("j_utf8", "2: नया हिंदी टेक्स्ट।", tmp_path / "cfg.yaml")
    assert fb.status == "ok" and fb.parsed_json is not None
    assert fb.parsed_json["segment_edits"][0]["new_target_text"] == "नया लाइन।"


@pytest.mark.asyncio
async def test_client_falls_back_to_redacted_stdout_on_exit_1_when_stderr_empty(
    tmp_path: Path,
) -> None:
    script = tmp_path / "stdout_err_cli.py"
    script.write_text(
        "import sys\n"
        "print('Error: Bad response with key AIzaSySECRET1234567890XYZ')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    client = DubPipeClient([sys.executable, str(script)], cwd=tmp_path, timeout_sec=10)
    res = await client.resume_dub("j_fail", tmp_path / "cfg.yaml")
    assert res.status == "error" and res.returncode == 1
    assert "Bad response" in res.stderr_tail
    assert "AIzaSySECRET1234567890XYZ" not in res.stderr_tail
    assert "<REDACTED_KEY>" in res.stderr_tail
