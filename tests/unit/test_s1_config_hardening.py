"""Section 1.1 stabilization regression tests for Settings and .env loading."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.core.bootstrap import build_section8_ecosystem
from aura.core.config import Settings


def test_secret_fields_are_masked_in_repr_str_and_dump() -> None:
    mail_secret = "SUPER_SECRET_MAIL_PW_999"
    tg_secret = "123456:SUPER_SECRET_TG_TOKEN"
    settings = Settings(
        _env_file=None,
        mail_password=mail_secret,
        telegram_bot_token=tg_secret,
    )

    assert mail_secret not in repr(settings)
    assert tg_secret not in repr(settings)
    assert mail_secret not in str(settings)
    assert tg_secret not in str(settings)
    dumped = settings.model_dump()
    assert dumped["mail_password"] != mail_secret
    assert dumped["telegram_bot_token"] != tg_secret
    assert settings.mail_password is not None
    assert settings.mail_password.get_secret_value() == mail_secret
    assert settings.telegram_bot_token is not None
    assert settings.telegram_bot_token.get_secret_value() == tg_secret


def test_bootstrap_unwraps_secret_str_fields(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        mail_imap_host="imap.example.com",
        mail_smtp_host="smtp.example.com",
        mail_username="user@example.com",
        mail_password="app-secret-password",
        telegram_bot_token="98765:TOKEN",
    )
    bundle = build_section8_ecosystem(settings)
    assert bundle.mail_client is not None
    assert bundle.telegram_transport is not None


def test_blank_optional_env_entries_fall_back_to_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("AURA_AI_DEFAULT_MODEL", "AURA_OLLAMA_NUM_CTX", "AURA_UI_PRESET_MODELS"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / "blank.env"
    env_file.write_text(
        "AURA_AI_DEFAULT_MODEL=\n"
        "AURA_OLLAMA_NUM_CTX=\n"
        "AURA_UI_PRESET_MODELS=gemma3:4b, qwen2.5-coder:7b\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.ai_default_model is None
    assert settings.ollama_num_ctx is None
    assert settings.ui_preset_models == ("gemma3:4b", "qwen2.5-coder:7b")


def test_utf16_env_file_loads_cleanly_on_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AURA_ENVIRONMENT", raising=False)
    env_file = tmp_path / "utf16.env"
    env_file.write_text("AURA_ENVIRONMENT=testing\n", encoding="utf-16")

    settings = Settings(_env_file=env_file)
    assert settings.environment == "testing"


def test_corrupt_binary_env_file_warns_and_falls_back_safely(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    corrupt_env = tmp_path / "corrupt.env"
    corrupt_env.write_bytes(b"\xff\xfe\x00\x00\x80\x81")

    with caplog.at_level(logging.WARNING, logger="aura.core.config"):
        settings = Settings(_env_file=corrupt_env)

    assert settings.database_filename == "aura.db"
    assert any("Ignoring unreadable or corrupt .env file" in rec.message for rec in caplog.records)


def test_invalid_field_values_in_env_still_raise_validation_error(tmp_path: Path) -> None:
    bad_env = tmp_path / "bad.env"
    bad_env.write_text("AURA_ENVIRONMENT=not_a_valid_env\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        Settings(_env_file=bad_env)
