"""Tests for config loading, dotenv behavior, --offline overrides, and API guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from dubpipe.config import is_env_key_present, load_config, validate_provider_allowed
from dubpipe.exceptions import ExternalAPIBlockedError
from dubpipe.providers.base import ProviderDescriptor


def _make_desc(name: str, kind: str, is_external: bool) -> ProviderDescriptor:
    return ProviderDescriptor(
        name=name,
        kind=kind,  # type: ignore[arg-type]
        is_external=is_external,
        supported_langs=("en", "hi"),
        license_note="test",
    )


def test_default_config_guards() -> None:
    cfg = load_config()
    assert cfg.execution.allow_external_translation is True
    assert cfg.execution.allow_external_tts is False
    assert cfg.translation.provider == "gemini_api"
    assert cfg.tts.provider == "indic_parler_local"
    assert cfg.reference_clip.require_complete_sentences is True
    assert cfg.tts.target_peak_dbfs <= -1.5


def test_offline_override_flips_both_guards() -> None:
    cfg = load_config(offline=True)
    assert cfg.execution.allow_external_translation is False
    assert cfg.execution.allow_external_tts is False
    assert cfg.translation.provider == "nllb_local"


def test_validate_provider_allowed_granular() -> None:
    cfg = load_config()
    local_tr = _make_desc("nllb_local", "translator", False)
    cloud_tr = _make_desc("gemini_api", "translator", True)
    local_tts = _make_desc("indic_parler_local", "tts", False)
    cloud_tts = _make_desc("gemini_tts", "tts", True)

    validate_provider_allowed(local_tr, cfg)
    validate_provider_allowed(cloud_tr, cfg)
    validate_provider_allowed(local_tts, cfg)
    with pytest.raises(ExternalAPIBlockedError):
        validate_provider_allowed(cloud_tts, cfg)

    offline_cfg = load_config(offline=True)
    validate_provider_allowed(local_tr, offline_cfg)
    validate_provider_allowed(local_tts, offline_cfg)
    with pytest.raises(ExternalAPIBlockedError):
        validate_provider_allowed(cloud_tr, offline_cfg)
    with pytest.raises(ExternalAPIBlockedError):
        validate_provider_allowed(cloud_tts, offline_cfg)


def test_dotenv_does_not_override_shell_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_cfg = tmp_path / "cfg.yaml"
    fake_cfg.write_text("execution:\n  allow_external_translation: true\n", encoding="utf-8")
    (tmp_path / ".env").write_text("DUBPIPE_TEST_KEY=from_dotenv\n", encoding="utf-8")

    monkeypatch.setenv("DUBPIPE_TEST_KEY", "from_shell")
    load_config(fake_cfg, repo_root=tmp_path)
    import os

    assert os.environ["DUBPIPE_TEST_KEY"] == "from_shell"
    assert is_env_key_present("DUBPIPE_TEST_KEY") is True
    assert is_env_key_present("DUBPIPE_MISSING_KEY_XYZ") is False
