"""Section 1.5 stabilization regression tests for rotating logging and secret redaction."""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from aura.core.config import Settings
from aura.core.logging import _redact_secrets, configure_logging


def _close_logger_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_logging_redacts_all_secret_classes_in_messages_and_tracebacks(tmp_path: Path) -> None:
    secrets = [
        "sk-proj-AUDITTEST1234567890abcdef1234567890",
        "".join(["AIza", "Sy", "AuditTestKey1234567890abcdefghijk"]),
        "ghp_AuditTestToken1234567890abcdefghijkl",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiJ9.auditpayload.auditsig",
        "dXNlcjpTdXBlclNlY3JldEJhc2ljUGFzcw==",
        "SuperSecretMailPass999",
        "AAH_AuditSecretTelegramTokenXYZ12345",
        "TopSecretUrlPass",
        "JsonSecretPassword123",
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
    ]
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path, log_level="DEBUG")
    logger = configure_logging(settings)
    try:
        logger.info("OpenAI %s Google %s", secrets[0], secrets[1])
        logger.info("GitHub %s AWS %s", secrets[2], secrets[3])
        logger.info("Authorization: Bearer %s", secrets[4])
        logger.info("Authorization: Basic %s", secrets[5])
        logger.info("password=%s", secrets[6])
        logger.info("https://api.telegram.org/bot123456789:%s/getUpdates", secrets[7])
        logger.info("https://user:%s@api.example.com/v1", secrets[8])
        logger.info('{"password": "%s", "api_key": "%s"}', secrets[9], secrets[0])
        logger.info(
            "-----BEGIN PRIVATE KEY-----\n%s\n-----END PRIVATE KEY-----",
            secrets[10],
        )
        try:
            raise RuntimeError(
                f"Failed telegram bot123456789:{secrets[7]} at https://u:{secrets[8]}@host"
            )
        except RuntimeError:
            logger.exception("Simulated exception with secrets")

        for handler in logger.handlers:
            handler.flush()

        log_file = tmp_path / "logs" / "aura.log"
        assert log_file.is_file()
        content = log_file.read_text(encoding="utf-8")
        for secret in secrets:
            assert secret not in content
    finally:
        _close_logger_handlers(logger)


def test_redact_secrets_is_idempotent() -> None:
    sample = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "password=SecretPass123 "
        '{"api_key": "MyApiKey9999"} '
        "https://alice:UrlPass99@example.com/path "
        "bot123456789:AAH_TelegramSecretToken1234567890"
    )
    once = _redact_secrets(sample)
    twice = _redact_secrets(once)
    assert twice == once


def test_rotating_file_handler_retries_transient_windows_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path, log_level="INFO")
    logger = configure_logging(settings)
    try:
        rfh = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))
        rfh.maxBytes = 256
        rfh.backupCount = 2

        real_replace = os.replace
        flaky_hits = 0

        def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal flaky_hits
            flaky_hits += 1
            if flaky_hits == 1:
                raise PermissionError("Simulated transient Windows file lock during rollover")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", _flaky_replace)

        for idx in range(15):
            logger.info("Rollover message %02d %s", idx, "Z" * 40)
        rfh.flush()

        assert flaky_hits >= 2
        rotated = sorted(p.name for p in (tmp_path / "logs").iterdir())
        assert "aura.log" in rotated
        assert "aura.log.1" in rotated
    finally:
        _close_logger_handlers(logger)


def test_configure_logging_handles_missing_stderr_in_windowless_gui_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path, log_level="INFO")
    logger = configure_logging(settings)
    try:
        assert len(logger.handlers) == 1
        assert isinstance(logger.handlers[0], RotatingFileHandler)
        logger.info("Windowless mode log line")
        logger.handlers[0].flush()
        assert "Windowless mode log line" in (tmp_path / "logs" / "aura.log").read_text(
            encoding="utf-8"
        )
    finally:
        _close_logger_handlers(logger)
