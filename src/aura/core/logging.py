"""Application logging configuration."""

import logging
from logging.handlers import RotatingFileHandler

from aura.core.config import Settings

LOGGER_NAME = "aura"


def configure_logging(settings: Settings) -> logging.Logger:
    """Configure console and rotating-file logging safely."""
    log_directory = settings.data_dir / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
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
