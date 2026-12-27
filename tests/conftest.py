"""Shared test fixtures and cleanup."""

from __future__ import annotations

import gc
import logging
import sys
from typing import Any

import pytest

from aura.core.config import get_settings


def _is_qt_object_valid(obj: Any) -> bool:
    try:
        import shiboken6

        return bool(shiboken6.isValid(obj))
    except Exception:
        return True


def _close_and_delete_widget(widget: Any) -> None:
    if not _is_qt_object_valid(widget):
        return
    from PySide6.QtCore import QTimer

    try:
        if hasattr(widget, "_force_closing"):
            widget._force_closing = True
        widget.hide()
        try:
            widget.close()
        except Exception:
            pass
        for timer in widget.findChildren(QTimer):
            if _is_qt_object_valid(timer) and timer.isActive():
                timer.stop()
        widget.deleteLater()
    except RuntimeError:
        pass


def _drain_qt_widgets() -> None:
    if "PySide6.QtWidgets" not in sys.modules:
        return

    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return

    deferred_delete = int(getattr(QEvent.Type.DeferredDelete, "value", 52))

    # Pass 1: destroy root top-level windows/dialogs first so owned popups tear down cleanly.
    for widget in list(app.topLevelWidgets()):
        if not _is_qt_object_valid(widget):
            continue
        try:
            is_root = widget.parent() is None
        except RuntimeError:
            continue
        if is_root:
            _close_and_delete_widget(widget)

    app.processEvents()
    QCoreApplication.sendPostedEvents(None, deferred_delete)
    app.processEvents()

    # Pass 2: sweep any remaining orphan top-level widgets or menus.
    for widget in list(app.topLevelWidgets()):
        _close_and_delete_widget(widget)

    app.processEvents()
    QCoreApplication.sendPostedEvents(None, deferred_delete)
    gc.collect()
    QCoreApplication.sendPostedEvents(None, deferred_delete)
    app.processEvents()


@pytest.fixture(autouse=True)
def reset_aura_runtime_state():
    """Prevent cached settings, log handlers, and Qt widgets leaking between tests."""
    get_settings.cache_clear()
    try:
        yield
    finally:
        _drain_qt_widgets()
        get_settings.cache_clear()

        logger = logging.getLogger("aura")
        for handler in tuple(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
