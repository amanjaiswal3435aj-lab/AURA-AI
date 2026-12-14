"""Desktop application launcher wiring QApplication, AsyncBackendBridge, and MainWindow."""

import logging
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings, get_settings
from aura.core.logging import configure_logging
from aura.ui.bridge import AsyncBackendBridge
from aura.ui.main_window import MainWindow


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
    exit_code = 0

    try:
        bridge.start()
        window = MainWindow(bridge, enable_tray=enable_tray)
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
            target = login_window if login_window is not None else window
            close_cb = getattr(target, "close", window.force_quit)
            QTimer.singleShot(max(1, auto_close_ms), close_cb)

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
