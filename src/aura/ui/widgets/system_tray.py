"""Global System Tray controller and Alt+Space floating Quick-Ask overlay bar."""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray, QObject, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeyEvent, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from aura.ui.theme_palette import get_palette

_log = logging.getLogger(__name__)

_WM_HOTKEY = 0x0312
_MOD_ALT = 0x0001
_VK_SPACE = 0x20
_HOTKEY_ID = 0xA02A


def build_aura_tray_icon() -> QIcon:
    """Render a crisp programmatic AURA badge icon with no external asset dependency."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(QColor("#2563EB"))
    painter.setPen(QColor("#38BDF8"))
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)

    font = QFont("Segoe UI", 30, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "A")
    painter.end()
    return QIcon(pixmap)


class WindowsGlobalHotkeyFilter(QAbstractNativeEventFilter):
    """Optional Win32 global Alt+Space hotkey filter with safe non-fatal fallback."""

    def __init__(self, on_triggered: object) -> None:
        super().__init__()
        self._on_triggered = on_triggered
        self._registered = False

    def register(self) -> bool:
        """Attempt to register global Alt+Space on Windows; returns False if unavailable."""
        if sys.platform != "win32" or self._registered:
            return self._registered
        try:
            user32 = ctypes.windll.user32
            ok = bool(user32.RegisterHotKey(None, _HOTKEY_ID, _MOD_ALT, _VK_SPACE))
            self._registered = ok
            return ok
        except AttributeError, OSError:
            return False

    def unregister(self) -> None:
        """Release global Alt+Space registration cleanly."""
        if sys.platform != "win32" or not self._registered:
            return
        try:
            ctypes.windll.user32.UnregisterHotKey(None, _HOTKEY_ID)
        except (AttributeError, OSError) as exc:
            _log.debug("Failed to unregister global hotkey: %s", exc)
        self._registered = False

    def nativeEventFilter(  # noqa: N802 - Qt override
        self,
        event_type: QByteArray | bytes | bytearray | memoryview,
        message: object,
    ) -> tuple[bool, int]:
        if sys.platform != "win32" or not self._registered:
            return False, 0
        try:
            raw_type = bytes(event_type)
            if raw_type not in {b"windows_generic_MSG", b"windows_dispatcher_MSG"}:
                return False, 0
            msg = wintypes.MSG.from_address(int(message))  # type: ignore[arg-type]
            if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                if callable(self._on_triggered):
                    self._on_triggered()
                return True, 0
        except TypeError, ValueError, OSError:
            return False, 0
        return False, 0


class QuickAskOverlay(QDialog):
    """Floating Spotlight-style Quick-Ask bar toggled via Alt+Space."""

    prompt_submitted = Signal(str, str)
    open_main_requested = Signal()

    def __init__(
        self,
        *,
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("quickAskOverlay")
        self.setWindowTitle("AURA Quick Ask")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setModal(False)
        self.setFixedWidth(640)
        self._is_dark = is_dark

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        self._card = QFrame(self)
        self._card.setObjectName("quickAskCard")
        card_layout = QVBoxLayout(self._card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)

        self._badge = QLabel("AURA", self._card)
        row.addWidget(self._badge)

        self._input = QLineEdit(self._card)
        self._input.setObjectName("quickAskInput")
        self._input.setPlaceholderText("Ask AURA anything... (Enter to send, Esc to close)")
        self._input.returnPressed.connect(self.submit_prompt)
        row.addWidget(self._input, 1)

        self._mode_combo = QComboBox(self._card)
        self._mode_combo.setObjectName("quickAskModeCombo")
        self._mode_combo.addItem("Chat", "chat")
        self._mode_combo.addItem("Agent", "agent")
        row.addWidget(self._mode_combo)

        self._ask_btn = QPushButton("Ask", self._card)
        self._ask_btn.setProperty("role", "primary")
        self._ask_btn.clicked.connect(self.submit_prompt)
        row.addWidget(self._ask_btn)

        card_layout.addLayout(row)

        footer = QHBoxLayout()
        self._hint = QLabel("Alt+Space to toggle  |  Enter to send  |  Esc to dismiss", self._card)
        footer.addWidget(self._hint, 1)

        self._open_btn = QPushButton("Open Window", self._card)
        self._open_btn.clicked.connect(self._on_open_main)
        footer.addWidget(self._open_btn)
        card_layout.addLayout(footer)

        root.addWidget(self._card)
        self.apply_theme(is_dark)

    @property
    def prompt_input(self) -> QLineEdit:
        return self._input

    @property
    def current_mode(self) -> str:
        return str(self._mode_combo.currentData() or "chat")

    def is_dark(self) -> bool:
        return self._is_dark

    def set_mode(self, mode: str) -> None:
        idx = self._mode_combo.findData(mode)
        if idx >= 0:
            self._mode_combo.setCurrentIndex(idx)

    def apply_theme(self, is_dark: bool) -> None:
        """Apply Midnight Slate (Dark) or Crisp Daylight (Light) styling."""
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet("QDialog#quickAskOverlay { background: transparent; }")
        self._card.setStyleSheet(
            f"QFrame#quickAskCard {{"
            f" background-color: {p.panel_bg};"
            f" border: 2px solid {p.selected_border};"
            f" border-radius: 12px;"
            f"}}"
        )
        self._badge.setStyleSheet(
            f"background-color: {p.accent}; color: {p.accent_text};"
            " border-radius: 6px; padding: 4px 8px; font-size: 11px; font-weight: 700;"
        )
        self._input.setStyleSheet(
            f"QLineEdit#quickAskInput {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border_strong};"
            f" border-radius: 8px;"
            f" padding: 8px 10px;"
            f" font-size: 13px;"
            f"}}"
        )
        self._hint.setStyleSheet(
            f"font-size: 11px; color: {p.text_muted}; background: transparent;"
        )

    def show_overlay(self) -> None:
        """Center near the top of the primary screen, show, and focus input."""
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            x = geo.x() + max(0, (geo.width() - self.width()) // 2)
            y = geo.y() + max(48, int(geo.height() * 0.16))
            self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._input.setFocus()
        self._input.selectAll()

    def submit_prompt(self) -> bool:
        """Emit prompt_submitted if non-empty, then clear and hide the overlay."""
        text = self._input.text().strip()
        if not text:
            return False
        mode = self.current_mode
        self._input.clear()
        self.hide()
        self.prompt_submitted.emit(text, mode)
        return True

    def _on_open_main(self) -> None:
        self.hide()
        self.open_main_requested.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


class AuraSystemTrayController(QObject):
    """Manages the AURA AI system tray icon, context menu, and global hotkey."""

    show_window_requested = Signal()
    quick_ask_requested = Signal()
    voice_listen_requested = Signal()
    ask_screen_requested = Signal()
    health_check_requested = Signal()
    web_watcher_check_requested = Signal()
    web_watcher_toggle_requested = Signal()
    clipboard_transform_requested = Signal(str)
    toggle_theme_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        enable_global_hotkey: bool = True,
    ) -> None:
        super().__init__(parent)
        self._icon = build_aura_tray_icon()
        self._menu = QMenu()

        self._show_action = QAction("Show AURA", self._menu)
        self._show_action.triggered.connect(self.show_window_requested.emit)
        self._menu.addAction(self._show_action)

        self._quick_ask_action = QAction("Quick Ask (Alt+Space)", self._menu)
        self._quick_ask_action.triggered.connect(self.quick_ask_requested.emit)
        self._menu.addAction(self._quick_ask_action)

        self._voice_listen_action = QAction("Voice Mode (Full-Duplex)", self._menu)
        self._voice_listen_action.triggered.connect(self.voice_listen_requested.emit)
        self._menu.addAction(self._voice_listen_action)

        self._ask_screen_action = QAction("Ask About My Screen", self._menu)
        self._ask_screen_action.triggered.connect(self.ask_screen_requested.emit)
        self._menu.addAction(self._ask_screen_action)

        self._health_check_action = QAction("Check System Health", self._menu)
        self._health_check_action.triggered.connect(self.health_check_requested.emit)
        self._menu.addAction(self._health_check_action)
        self._web_watcher_check_action = QAction("Check Web Watches Now", self._menu)
        self._web_watcher_check_action.triggered.connect(self.web_watcher_check_requested.emit)
        self._menu.addAction(self._web_watcher_check_action)
        self._web_watcher_toggle_action = QAction("Pause Web Watcher", self._menu)
        self._web_watcher_toggle_action.triggered.connect(self.web_watcher_toggle_requested.emit)
        self._menu.addAction(self._web_watcher_toggle_action)

        self._clipboard_menu = self._menu.addMenu("Clipboard Quick Transform")
        self._clipboard_transform_actions: dict[str, QAction] = {}
        clipboard_items = (
            ("format_json", "Format JSON"),
            ("extract_emails", "Extract Emails"),
            ("extract_urls", "Extract URLs"),
            ("summarize", "Summarize"),
            ("translate", "Translate"),
        )
        for mode_key, label in clipboard_items:
            action = QAction(label, self._clipboard_menu)
            action.triggered.connect(
                lambda _checked=False, m=mode_key: self.clipboard_transform_requested.emit(m)
            )
            self._clipboard_menu.addAction(action)
            self._clipboard_transform_actions[mode_key] = action

        self._theme_action = QAction("Toggle Theme", self._menu)
        self._theme_action.triggered.connect(self.toggle_theme_requested.emit)
        self._menu.addAction(self._theme_action)

        self._menu.addSeparator()

        self._quit_action = QAction("Quit AURA", self._menu)
        self._quit_action.triggered.connect(self.quit_requested.emit)
        self._menu.addAction(self._quit_action)

        self._tray_icon: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            tray = QSystemTrayIcon(self._icon, self)
            tray.setToolTip("AURA AI - Local Personal Assistant")
            tray.setContextMenu(self._menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self._tray_icon = tray

        self._hotkey_filter: WindowsGlobalHotkeyFilter | None = None
        if enable_global_hotkey:
            hotkey_filter = WindowsGlobalHotkeyFilter(self.quick_ask_requested.emit)
            if hotkey_filter.register():
                app = QApplication.instance()
                if app is not None:
                    app.installNativeEventFilter(hotkey_filter)
                self._hotkey_filter = hotkey_filter

    @property
    def is_tray_available(self) -> bool:
        return self._tray_icon is not None

    @property
    def context_menu(self) -> QMenu:
        return self._menu

    @property
    def show_action(self) -> QAction:
        return self._show_action

    @property
    def quick_ask_action(self) -> QAction:
        return self._quick_ask_action

    @property
    def voice_listen_action(self) -> QAction:
        return self._voice_listen_action

    @property
    def ask_screen_action(self) -> QAction:
        return self._ask_screen_action

    @property
    def health_check_action(self) -> QAction:
        return self._health_check_action

    @property
    def web_watcher_check_action(self) -> QAction:
        return self._web_watcher_check_action

    @property
    def web_watcher_toggle_action(self) -> QAction:
        return self._web_watcher_toggle_action

    def set_web_watcher_paused(self, paused: bool) -> None:
        """Update tray toggle label between Pause and Resume Web Watcher."""
        self._web_watcher_toggle_action.setText(
            "Resume Web Watcher" if paused else "Pause Web Watcher"
        )

    @property
    def clipboard_menu(self) -> QMenu:
        return self._clipboard_menu

    @property
    def clipboard_transform_actions(self) -> dict[str, QAction]:
        return dict(self._clipboard_transform_actions)

    @property
    def toggle_theme_action(self) -> QAction:
        return self._theme_action

    @property
    def quit_action(self) -> QAction:
        return self._quit_action

    def notify(self, title: str, message: str) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.showMessage(title, message, self._icon, 2500)
            except RuntimeError:
                self._tray_icon = None

    def notify_health_alert(
        self,
        title: str,
        message: str,
        *,
        critical: bool = False,
    ) -> None:
        if self._tray_icon is not None:
            icon = (
                QSystemTrayIcon.MessageIcon.Critical
                if critical
                else QSystemTrayIcon.MessageIcon.Warning
            )
            duration_ms = 4500 if critical else 3000
            try:
                self._tray_icon.showMessage(title, message, icon, duration_ms)
            except RuntimeError:
                self._tray_icon = None

    def notify_web_watch_alert(
        self,
        title: str,
        message: str,
        *,
        critical: bool = False,
    ) -> None:
        """Surface a cooldown-approved Web Page Watcher change notification."""
        if self._tray_icon is not None:
            icon = (
                QSystemTrayIcon.MessageIcon.Critical
                if critical
                else QSystemTrayIcon.MessageIcon.Information
            )
            duration_ms = 4500 if critical else 3000
            try:
                self._tray_icon.showMessage(title, message[:240], icon, duration_ms)
            except RuntimeError:
                self._tray_icon = None

    def cleanup(self) -> None:
        """Unregister global hotkey and hide tray icon cleanly on shutdown."""
        if self._hotkey_filter is not None:
            app = QApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(self._hotkey_filter)
            self._hotkey_filter.unregister()
            self._hotkey_filter = None
        if self._tray_icon is not None:
            try:
                self._tray_icon.hide()
            except RuntimeError:
                logging.getLogger(__name__).debug(
                    "Tray icon hide skipped: Qt object deleted", exc_info=True
                )
            self._tray_icon = None

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window_requested.emit()
