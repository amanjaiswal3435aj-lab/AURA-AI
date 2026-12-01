"""Tests for validated application settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.core.config import Settings


def test_default_settings_are_valid() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_name == "AURA AI"
    assert settings.environment == "development"
    assert settings.log_level == "INFO"
    assert settings.data_dir.is_absolute()


def test_environment_variables_override_defaults(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AURA_APP_NAME", "AURA Test")
    monkeypatch.setenv("AURA_ENVIRONMENT", "testing")
    monkeypatch.setenv("AURA_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("AURA_DATA_DIR", str(tmp_path))

    settings = Settings(_env_file=None)

    assert settings.app_name == "AURA Test"
    assert settings.environment == "testing"
    assert settings.log_level == "DEBUG"
    assert settings.data_dir == tmp_path.resolve()


def test_invalid_environment_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="unknown")  # type: ignore[arg-type]
