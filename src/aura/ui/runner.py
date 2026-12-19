"""Desktop application launcher wiring QApplication, AsyncBackendBridge, and MainWindow."""

from __future__ import annotations

import asyncio
import logging
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.bootstrap import Section8EcosystemBundle, bootstrap_mainwindow_section8
from aura.core.config import Settings, get_settings
from aura.core.logging import configure_logging
from aura.ui.bridge import AsyncBackendBridge
from aura.ui.main_window import MainWindow


def _close_section8_bundle(
    bundle: Section8EcosystemBundle | None,
    bridge: AsyncBackendBridge,
    logger: logging.Logger,
    timeout_seconds: float,
) -> None:
    """Close Section 8 external transports (such as stdio MCP processes) cleanly."""
    if bundle is None:
        return
    try:
        loop = getattr(bridge, "_loop", None)
        if loop is not None and getattr(loop, "is_running", lambda: False)():
            future = asyncio.run_coroutine_threadsafe(bundle.mcp_registry.close_all(), loop)
            future.result(timeout=max(0.5, timeout_seconds))
            return

        has_running_loop = False
        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if not has_running_loop:
            asyncio.run(bundle.mcp_registry.close_all())
        else:
            logger.debug(
                "Skipping synchronous Section 8 transport close while an event loop is active."
            )
    except Exception as exc:
        logger.warning("Failed closing Section 8 transports during desktop shutdown: %s", exc)


def run_desktop_app(
    *,
    settings: Settings | None = None,
    logger: logging.Logger | None = None,
    enable_tray: bool = True,
    require_login: bool = True,
    auto_close_ms: int | None = None,
    shutdown_timeout_seconds: float = 15.0,
) -> int:
    """Boot AURA's PySide6 desktop interface and verify coordinated shutdown on exit."""
    resolved_settings = settings or get_settings()
    resolved_logger = logger or configure_logging(resolved_settings)

    existing_qt = QApplication.instance()
    qt_app = existing_qt if isinstance(existing_qt, QApplication) else QApplication(sys.argv)
    qt_app.setApplicationName(resolved_settings.app_name)

    application = Application(resolved_settings, resolved_logger)
    bridge = AsyncBackendBridge(application)
    window: MainWindow | None = None
    login_window: object | None = None
    section8_bundle: Section8EcosystemBundle | None = None
    exit_code = 0

    try:
        bridge.start()
        window = MainWindow(bridge, enable_tray=enable_tray)
        if hasattr(window, "attach_section8_ecosystem"):
            section8_bundle = bootstrap_mainwindow_section8(window, resolved_settings)

        tray_active = bool(
            enable_tray
            and getattr(window, "_tray", None) is not None
            and window.tray_controller.is_available
        )
        qt_app.setQuitOnLastWindowClosed(not tray_active)
        window.quit_requested.connect(qt_app.quit)

        if require_login and hasattr(window, "open_with_login"):
            login_window = window.open_with_login()
        else:
            window.initialize_state()
            window.show()

        if auto_close_ms is not None:

            def _auto_close() -> None:
                if login_window is not None and hasattr(login_window, "close"):
                    try:
                        login_window.close()
                    except Exception as exc:
                        resolved_logger.debug(
                            "Ignoring login window close error during auto_close: %s", exc
                        )
                window.force_quit()
                qt_app.quit()

            QTimer.singleShot(max(1, auto_close_ms), _auto_close)

        exit_code = int(qt_app.exec())
    except Exception:
        resolved_logger.exception("AURA desktop GUI failed")
        exit_code = 1
    finally:
        if login_window is not None and hasattr(login_window, "close"):
            try:
                login_window.close()
            except Exception as exc:
                resolved_logger.debug("Ignoring login window close error during shutdown: %s", exc)
        if window is not None:
            window.force_quit()
        _close_section8_bundle(
            section8_bundle,
            bridge,
            resolved_logger,
            min(5.0, shutdown_timeout_seconds),
        )
        stopped_cleanly = bridge.stop(timeout_seconds=shutdown_timeout_seconds)
        managed_ollama = getattr(application, "_managed_ollama", None)
        if managed_ollama is not None:
            managed_ollama.stop_if_owned()
        if not stopped_cleanly:
            unresolved = application.tool_executor.unresolved_operations()
            resolved_logger.error(
                "AURA desktop shutdown incomplete: backend thread still alive "
                "(unresolved_operations=%d).",
                len(unresolved),
            )
            exit_code = 1

    return exit_code


def main() -> int:
    """Console/GUI script entry point for `aura-gui`."""
    return run_desktop_app()
