"""Application logging configuration."""

import logging
import re
from logging.handlers import RotatingFileHandler

from aura.core.config import Settings

LOGGER_NAME = "aura"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{12,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"\b(sk-|gsk_|AIza|ghp_|gho_|github_pat_|AKIA|xox[baprs]-)[A-Za-z0-9_\-]{10,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|password|passwd|secret|token|authorization)\s*[:=]\s*)"
            r"(['\"]?)([^\s'\",;]{4,})\2"
        ),
        r"\1\2[REDACTED]\2",
    ),
)


def _redact_secrets(text: str) -> str:
    """Mask common credentials and tokens before writing log records."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class _RedactingFormatter(logging.Formatter):
    """Log formatter that redacts credentials and API keys from formatted output."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact_secrets(super().format(record))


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
        console_handler = logging.StreamHandler()
        console_handler.setLevel(settings.log_level)
        console_handler.setFormatter(formatter)
        new_handlers.append(console_handler)

        file_handler = RotatingFileHandler(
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
