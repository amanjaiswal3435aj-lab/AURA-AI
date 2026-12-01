"""Tests for reliable console and rotating-file logging."""

from pathlib import Path
from unittest import TestCase

from aura.core.config import Settings
from aura.core.logging import configure_logging


def test_logging_writes_to_application_log(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
    )

    logger = configure_logging(settings)

    logger.info("AURA logging smoke test")

    for handler in logger.handlers:
        handler.flush()

    log_file = tmp_path / "logs" / "aura.log"

    assert log_file.is_file()

    log_content = log_file.read_text(encoding="utf-8")

    assert "AURA logging smoke test" in log_content


def test_reconfiguring_logging_does_not_duplicate_handlers(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
    )

    first_logger = configure_logging(settings)

    first_handler_count = len(first_logger.handlers)

    second_logger = configure_logging(settings)

    assert first_logger is second_logger
    assert len(second_logger.handlers) == first_handler_count


def test_failed_reconfiguration_preserves_existing_handlers(
    tmp_path: Path,
) -> None:
    working_directory = tmp_path / "working"

    settings = Settings(
        _env_file=None,
        data_dir=working_directory,
    )

    logger = configure_logging(settings)

    original_handlers = tuple(logger.handlers)

    # Create a file where AURA expects a directory.
    blocked_directory = tmp_path / "blocked-directory"

    blocked_directory.write_text(
        "This file blocks directory creation.",
        encoding="utf-8",
    )

    invalid_settings = Settings(
        _env_file=None,
        data_dir=blocked_directory,
    )

    try:
        with TestCase().assertRaises(OSError):
            configure_logging(invalid_settings)

        # Existing handlers must remain unchanged.
        assert tuple(logger.handlers) == original_handlers

        logger.info("Existing logging configuration still works")

        for handler in logger.handlers:
            handler.flush()

        log_file = working_directory / "logs" / "aura.log"

        log_content = log_file.read_text(encoding="utf-8")

        assert "Existing logging configuration still works" in log_content

    finally:
        # Avoid leaving open file handlers after the test.
        for handler in tuple(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
