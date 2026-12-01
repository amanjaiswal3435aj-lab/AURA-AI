"""Application bootstrap and runtime coordination for AURA AI."""

import asyncio
import logging
import sys
import traceback

from aura.core.config import Settings, get_settings
from aura.core.lifecycle import (
    LifecycleComponent,
    LifecycleManager,
    LifecycleState,
)
from aura.core.logging import configure_logging


def _report_failure(
    logger: logging.Logger | None,
    message: str,
) -> None:
    """Report an application failure, including logging initialization failures."""
    target_logger = logger if logger is not None else logging.getLogger()

    try:
        target_logger.exception(message)
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _report_startup_failure(logger: logging.Logger | None) -> None:
    """Report application startup failures."""
    _report_failure(logger, "AURA startup failed")


def _report_shutdown_failure(logger: logging.Logger | None) -> None:
    """Report application shutdown failures."""
    _report_failure(logger, "AURA shutdown failed")


class Application:
    """Coordinate application components and their lifecycle."""

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
    ) -> None:
        self._settings = settings
        self._logger = logger
        self._lifecycle = LifecycleManager()

    @property
    def state(self) -> LifecycleState:
        """Return the current application lifecycle state."""
        return self._lifecycle.state

    def register_component(self, component: LifecycleComponent) -> None:
        """Register a component before application startup."""
        self._lifecycle.register(component)

    async def start(self) -> None:
        """Start the application and initialize registered components."""
        self._logger.info("Starting %s", self._settings.app_name)
        self._logger.info("Environment: %s", self._settings.environment)
        self._logger.info("Data directory: %s", self._settings.data_dir)

        await self._lifecycle.start()

        self._logger.info(
            "Application lifecycle entered %s state.",
            self.state.value.upper(),
        )

    async def shutdown(self) -> None:
        """Shut down the application and release component resources."""
        await self._lifecycle.shutdown()

        self._logger.info(
            "Application lifecycle entered %s state.",
            self.state.value.upper(),
        )


async def _run_application(
    application: Application,
    logger: logging.Logger,
) -> int:
    """Execute one application lifecycle and report its outcome."""
    try:
        await application.start()

    except Exception:
        _report_startup_failure(logger)

        # LifecycleManager already attempts startup rollback.
        # This call retries any cleanup operations that previously failed.
        try:
            await application.shutdown()
        except Exception:
            _report_shutdown_failure(logger)

        return 1

    try:
        await application.shutdown()

    except Exception:
        _report_shutdown_failure(logger)
        return 1

    logger.info("Phase 2 application lifecycle completed.")

    return 0


def main() -> int:
    """Initialize and execute the AURA application."""
    logger: logging.Logger | None = None

    try:
        settings = get_settings()
        logger = configure_logging(settings)

        application = Application(settings, logger)

        return asyncio.run(_run_application(application, logger))

    except Exception:
        _report_startup_failure(logger)
        return 1
