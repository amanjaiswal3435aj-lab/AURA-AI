"""Application logging configuration."""

import logging
import os
import re
import sys
import time
from logging.handlers import RotatingFileHandler

from aura.core.config import Settings

LOGGER_NAME = "aura"
_ROTATE_RETRY_ATTEMPTS = 6
_ROTATE_RETRY_BASE_DELAY_SECONDS = 0.01

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"(?i)((?:Bearer|Basic)\s+)[A-Za-z0-9._\-+/=]{8,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"\b(sk-|gsk_|hf_|AIza|gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|xox[baprs]-)"
            r"[A-Za-z0-9_\-]{10,}"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b((?:bot)?)\d{6,12}:[A-Za-z0-9_\-]{20,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^/\s:@]+:)(?!\[REDACTED\]@)([^/\s@]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)(['\"]?(?:api[_-]?key|password|passwd|secret|token|authorization|"
            r"access[_-]?token|refresh[_-]?token|client[_-]?secret|bot[_-]?token)['\"]?"
            r"\s*[:=]\s*)(['\"]?)(?!Bearer\b|Basic\b|\[REDACTED\])"
            r"([^\s'\",;}\]]{4,})\2"
        ),
        r"\1\2[REDACTED]\2",
    ),
)


def _redact_secrets(text: str) -> str:
    """Mask common credentials, tokens, and URL passwords before writing log records."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class _RedactingFormatter(logging.Formatter):
    """Log formatter that redacts credentials and API keys from formatted output."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact_secrets(super().format(record))


class _WindowsSafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that retries transient Windows rename locks during rollover."""

    def rotate(self, source: str, dest: str) -> None:
        if callable(self.rotator):
            self.rotator(source, dest)
            return
        if not os.path.exists(source):
            return
        for attempt in range(_ROTATE_RETRY_ATTEMPTS):
            try:
                os.replace(source, dest)
                return
            except PermissionError:
                if attempt >= _ROTATE_RETRY_ATTEMPTS - 1:
                    raise
                time.sleep(_ROTATE_RETRY_BASE_DELAY_SECONDS * (attempt + 1))


def configure_logging(settings: Settings) -> logging.Logger:
    """Configure console and rotating-file logging safely."""
    log_directory = settings.data_dir / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)

    formatter = _RedactingFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    new_handlers: list[logging.Handler] = []

    # Build all new handlers before modifying the existing logger.
    try:
        if sys.stderr is not None:
            console_handler = logging.StreamHandler(sys.stderr)
            console_handler.setLevel(settings.log_level)
            console_handler.setFormatter(formatter)
            new_handlers.append(console_handler)

        file_handler = _WindowsSafeRotatingFileHandler(
            log_directory / "aura.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(settings.log_level)
        file_handler.setFormatter(formatter)
        new_handlers.append(file_handler)

    except Exception:
        # Close partially created handlers.
        for handler in new_handlers:
            handler.close()

        raise

    logger = logging.getLogger(LOGGER_NAME)

    previous_handlers = tuple(logger.handlers)
    previous_level = logger.level
    previous_propagate = logger.propagate

    # Install the new configuration with rollback protection.
    try:
        for handler in previous_handlers:
            logger.removeHandler(handler)

        for handler in new_handlers:
            logger.addHandler(handler)

        logger.setLevel(settings.log_level)
        logger.propagate = False

    except Exception:
        # Remove and close newly created handlers.
        for handler in new_handlers:
            logger.removeHandler(handler)
            handler.close()

        # Restore the previous working configuration.
        for handler in previous_handlers:
            logger.addHandler(handler)

        logger.setLevel(previous_level)
        logger.propagate = previous_propagate

        raise

    # Close old handlers only after successful replacement.
    for handler in previous_handlers:
        handler.close()

    return logger
