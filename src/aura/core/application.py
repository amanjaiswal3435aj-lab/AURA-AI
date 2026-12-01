"""Application bootstrap for the Phase 1 foundation."""

import logging
import sys
import traceback

from aura.core.config import get_settings
from aura.core.logging import configure_logging


def _report_startup_failure(logger: logging.Logger | None) -> None:
    """Report startup failures, including failures before logging is ready."""
    target_logger = logger if logger is not None else logging.getLogger()

    try:
        target_logger.exception("AURA startup failed")
    except Exception:
        # Last-resort reporting if the logging system itself fails.
        traceback.print_exc(file=sys.stderr)


def main() -> int:
    """Initialize the application foundation and report startup status."""
    logger: logging.Logger | None = None

    try:
        settings = get_settings()
        logger = configure_logging(settings)

        logger.info("Starting %s", settings.app_name)
        logger.info("Environment: %s", settings.environment)
        logger.info("Data directory: %s", settings.data_dir)
        logger.info("Phase 1 foundation bootstrap completed.")

        return 0

    except Exception:
        _report_startup_failure(logger)
        return 1
