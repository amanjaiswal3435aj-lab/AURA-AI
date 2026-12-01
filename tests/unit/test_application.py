"""Tests for application bootstrap and failure handling."""

import logging
from pathlib import Path

from aura.core.application import main
from aura.core.config import Settings


def test_main_initializes_application_and_log_file(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AURA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AURA_ENVIRONMENT", "testing")

    exit_code = main()

    assert exit_code == 0

    log_file = tmp_path / "logs" / "aura.log"

    assert log_file.is_file()

    log_content = log_file.read_text(encoding="utf-8")

    assert "Phase 1 foundation bootstrap completed." in log_content


def test_main_returns_failure_when_settings_initialization_fails(
    monkeypatch,
    caplog,
) -> None:
    def fail_settings() -> Settings:
        raise RuntimeError("Simulated configuration failure")

    monkeypatch.setattr(
        "aura.core.application.get_settings",
        fail_settings,
    )

    with caplog.at_level(logging.ERROR):
        exit_code = main()

    assert exit_code == 1
    assert "AURA startup failed" in caplog.text
    assert "Simulated configuration failure" in caplog.text


def test_main_returns_failure_when_logging_initialization_fails(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    blocked_data_dir = tmp_path / "data-dir-file"

    blocked_data_dir.write_text(
        "This file prevents directory creation.",
        encoding="utf-8",
    )

    settings = Settings(
        _env_file=None,
        data_dir=blocked_data_dir,
    )

    monkeypatch.setattr(
        "aura.core.application.get_settings",
        lambda: settings,
    )

    with caplog.at_level(logging.ERROR):
        exit_code = main()

    assert exit_code == 1
    assert "AURA startup failed" in caplog.text

    assert any(record.exc_info is not None for record in caplog.records)
