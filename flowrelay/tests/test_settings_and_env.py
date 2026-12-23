"""Offline tests for canonical root .env resolution, alias fallbacks, and .env.example hygiene."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from flowrelay.config.settings import FLOWRELAY_ROOT, REPO_ROOT, load_settings


def test_env_example_has_zero_populated_values() -> None:
    root_example = REPO_ROOT / ".env.example"
    assert root_example.is_file()
    targets = [root_example]
    fr_example = FLOWRELAY_ROOT / ".env.example"
    if fr_example.is_file():
        targets.append(fr_example)
    for env_example in targets:
        for line_no, raw in enumerate(
            env_example.read_text(encoding="utf-8").splitlines(), start=1
        ):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            assert "=" in stripped, f"Unexpected non-KV line {line_no} in {env_example}"
            key, val = stripped.split("=", 1)
            assert val.strip() == "", f"Secret/value leaked in {env_example} line {line_no}: {key}"


def test_alias_fallbacks_and_absolute_paths_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for var in (
        "CLOUDFLARE_TUNNEL_URL",
        "TUNNEL_URL",
        "INSTAGRAM_ACCOUNT_ID",
        "IG_USER_ID",
        "META_ACCESS_TOKEN",
        "IG_ACCESS_TOKEN",
        "TG_ADMIN_CHAT_ID",
        "TG_ADMIN_USER_ID",
        "DATABASE_PATH",
        "MEDIA_SERVE_DIR",
        "DOWNLOADS_DIR",
        "META_GRAPH_API_VERSION",
    ):
        monkeypatch.delenv(var, raising=False)

    fake_env = tmp_path / "root.env"
    fake_env.write_text(
        "\n".join(
            [
                "TUNNEL_URL=https://demo.trycloudflare.com",
                "IG_USER_ID=1784000000001",
                "IG_ACCESS_TOKEN=IGA_DUMMY_TOKEN_ONLY",
                "TG_ADMIN_USER_ID=999999",
                "DATABASE_PATH=custom/app.db",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger="flowrelay.config.settings"):
        cfg = load_settings(env_file=fake_env, reset_warnings=True)

    assert cfg.CLOUDFLARE_TUNNEL_URL == "https://demo.trycloudflare.com"
    assert cfg.INSTAGRAM_ACCOUNT_ID == "1784000000001"
    assert cfg.META_ACCESS_TOKEN == "IGA_DUMMY_TOKEN_ONLY"
    assert cfg.TG_ADMIN_CHAT_ID == "999999"
    assert cfg.META_GRAPH_API_VERSION == "v26.0"
    assert cfg.DATABASE_PATH.is_absolute()
    assert cfg.DATABASE_PATH == (FLOWRELAY_ROOT / "custom" / "app.db").resolve()
    assert cfg.MEDIA_SERVE_DIR.is_absolute()
    assert cfg.DOWNLOADS_DIR.is_absolute()
    assert cfg.DUBPIPE_EXE.is_absolute()
    assert Path.cwd() == tmp_path.resolve()
    assert os.environ.get("TUNNEL_URL") == "https://demo.trycloudflare.com"
    assert any("TUNNEL_URL" in rec.message for rec in caplog.records)
