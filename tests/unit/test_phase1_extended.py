"""Extended Phase 1 configuration and logging regression tests.

These tests exercise Phase 1 behavior without changing production source files.
Some Windows filename tests are expected to expose gaps in the current validator.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.core.config import Settings, get_settings
from aura.core.logging import configure_logging


@pytest.fixture(autouse=True)
def isolate_aura_environment(monkeypatch: pytest.MonkeyPatch):
    """Prevent ambient AURA_* variables and cached settings from leaking between tests."""
    for name in tuple(os.environ):
        if name.startswith("AURA_"):
            monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_process_sets_accept_comma_and_semicolon_delimiters() -> None:
    settings = Settings(
        _env_file=None,
        agent_allowed_applications="notepad.exe, calc.exe; mspaint.exe",
        browser_allowed_domains="example.com; openai.com, python.org",
    )

    assert settings.agent_allowed_applications == frozenset(
        {"notepad.exe", "calc.exe", "mspaint.exe"}
    )
    assert settings.browser_allowed_domains == frozenset(
        {"example.com", "openai.com", "python.org"}
    )


def test_process_sets_accept_json_arrays() -> None:
    settings = Settings(
        _env_file=None,
        agent_allowed_applications='["notepad.exe", "calc.exe"]',
        browser_blocked_domains='["example.com", "example.org"]',
    )

    assert settings.agent_allowed_applications == frozenset({"notepad.exe", "calc.exe"})
    assert settings.browser_blocked_domains == frozenset({"example.com", "example.org"})


def test_approved_directories_accept_semicolon_delimited_paths(tmp_path: Path) -> None:
    first = tmp_path / "first folder"
    second = tmp_path / "second-folder"

    settings = Settings(
        _env_file=None,
        agent_approved_directories=f"{first}; {second}",
    )

    assert settings.agent_approved_directories == (first.resolve(), second.resolve())


def test_approved_directories_accept_json_arrays(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"

    settings = Settings(
        _env_file=None,
        agent_approved_directories=json.dumps([str(first), str(second)]),
    )

    assert settings.agent_approved_directories == (first.resolve(), second.resolve())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("agent_allowed_applications", '["notepad.exe",'),
        ("browser_allowed_domains", '["example.com"'),
        ("agent_approved_directories", '["C:/safe",'),
    ],
)
def test_malformed_json_configuration_is_rejected(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


@pytest.mark.parametrize(
    "overrides",
    [
        {"ai_retry_max_attempts": 0},
        {"ai_retry_max_attempts": 6},
        {"ollama_connect_timeout_seconds": 0.0},
        {"ollama_connect_timeout_seconds": 60.1},
        {"conversation_max_context_tokens": 255},
        {"agent_max_steps_per_task": 0},
        {"agent_max_steps_per_task": 51},
        {"browser_max_tabs": 0},
        {"browser_max_tabs": 33},
        {"ollama_base_url": "https://example.com:11434"},
        {"ollama_base_url": "http://192.0.2.10:11434"},
    ],
)
def test_settings_reject_out_of_range_or_unsafe_values(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_conversation_context_reserve_must_fit_the_context_window() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            conversation_max_context_tokens=256,
            conversation_reserve_output_tokens=192,
        )


def test_get_settings_cache_and_cache_clear_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("AURA_APP_NAME", "AURA Cache First")

    first = get_settings()
    second = get_settings()
    assert first is second
    assert first.app_name == "AURA Cache First"

    monkeypatch.setenv("AURA_APP_NAME", "AURA Cache Second")
    assert get_settings() is first
    assert get_settings().app_name == "AURA Cache First"

    get_settings.cache_clear()
    refreshed = get_settings()
    assert refreshed is not first
    assert refreshed.app_name == "AURA Cache Second"


def test_data_directory_is_normalized_to_absolute_path(tmp_path: Path) -> None:
    candidate = tmp_path / "nested" / ".." / "data"
    settings = Settings(_env_file=None, data_dir=candidate)

    assert settings.data_dir.is_absolute()
    assert settings.data_dir == (tmp_path / "data").resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows filename rules are platform-specific")
@pytest.mark.parametrize(
    "filename",
    [
        "CON",
        "CON.txt",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "LPT9",
        "aura.db:alternate-stream",
        "aura\x01.db",
    ],
)
def test_windows_database_filename_rejects_reserved_or_invalid_names(filename: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_filename=filename)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows filename rules are platform-specific")
def test_windows_database_filename_rejects_trailing_dot() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_filename="aura.db.")


def test_unicode_database_filename_is_preserved() -> None:
    settings = Settings(_env_file=None, database_filename="данные-данных.db")
    assert settings.database_filename == "данные-данных.db"


def test_log_rotation_is_bounded_and_preserves_utf8(tmp_path: Path) -> None:
    logger = logging.getLogger("aura")
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    settings = Settings(_env_file=None, data_dir=tmp_path)
    configured_logger = configure_logging(settings)
    payload = "я" * (128 * 1024)

    try:
        for index in range(56):
            configured_logger.info("rotation-probe-%03d %s", index, payload)
        for handler in configured_logger.handlers:
            handler.flush()

        log_directory = tmp_path / "logs"
        log_files = sorted(log_directory.glob("aura.log*"))
        backup_files = sorted(log_directory.glob("aura.log.*"))

        assert (log_directory / "aura.log").is_file()
        assert len(backup_files) <= 5
        assert len(log_files) <= 6
        assert (log_directory / "aura.log.5").is_file()

        for log_file in log_files:
            log_file.read_text(encoding="utf-8")
    finally:
        for handler in tuple(configured_logger.handlers):
            configured_logger.removeHandler(handler)
            handler.close()


def test_failed_log_directory_setup_preserves_existing_handlers(tmp_path: Path) -> None:
    logger = logging.getLogger("aura")
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    working_settings = Settings(_env_file=None, data_dir=tmp_path / "working")
    configured_logger = configure_logging(working_settings)
    original_handlers = tuple(configured_logger.handlers)

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("blocker", encoding="utf-8")
    invalid_settings = Settings(_env_file=None, data_dir=blocker / "child")

    try:
        with pytest.raises(OSError):
            configure_logging(invalid_settings)
        assert tuple(configured_logger.handlers) == original_handlers
        configured_logger.info("phase1-preserved-handler-check")
        for handler in configured_logger.handlers:
            handler.flush()
        content = (tmp_path / "working" / "logs" / "aura.log").read_text(encoding="utf-8")
        assert "phase1-preserved-handler-check" in content
    finally:
        for handler in tuple(configured_logger.handlers):
            configured_logger.removeHandler(handler)
            handler.close()


def test_startup_settings_failure_reports_to_stderr_without_leaking_other_settings(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[3]
    python = sys.executable
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith("AURA_"):
            environment.pop(name, None)
    environment.update(
        {
            "AURA_ENVIRONMENT": "not-a-valid-environment",
            "AURA_APP_NAME": "PHASE1_SECRET_SENTINEL_SHOULD_NOT_LEAK",
            "AURA_DATA_DIR": str(tmp_path / "isolated-data"),
        }
    )

    result = subprocess.run(
        [python, "-c", "from aura.core.application import main; raise SystemExit(main())"],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    combined_output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "AURA startup failed" in combined_output or "ValidationError" in combined_output
    assert "PHASE1_SECRET_SENTINEL_SHOULD_NOT_LEAK" not in combined_output
