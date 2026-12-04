"""Windows system tray integration with graceful fallback for headless environments."""

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon


def create_default_aura_icon() -> QIcon:
    """Render a crisp programmatic AURA badge icon without external binary assets."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#4F8CFF"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)
    painter.setPen(QColor("#FFFFFF"))
    painter.setFont(QFont("Segoe UI", 28, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "A")
    painter.end()
    return QIcon(pixmap)


class SystemTrayController(QObject):
    """Manage QSystemTrayIcon actions, notifications, and show/hide integration."""

    restore_requested = Signal()
    new_chat_requested = Signal()
    toggle_theme_requested = Signal()
    quit_requested = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._available = QSystemTrayIcon.isSystemTrayAvailable()
        self._tray_icon: QSystemTrayIcon | None = None
        self._menu: QMenu | None = None
        self._actions: dict[str, QAction] = {}
        self._build_menu()

        if self._available:
            self._tray_icon = QSystemTrayIcon(create_default_aura_icon(), parent=self)
            self._tray_icon.setToolTip("AURA AI")
            self._tray_icon.setContextMenu(self._menu)
            self._tray_icon.activated.connect(self._on_activated)

    @property
    def is_available(self) -> bool:
        """Return whether the OS desktop provides a system tray."""
        return self._available

    @property
    def action_names(self) -> tuple[str, ...]:
        """Return names of context menu actions registered on the tray controller."""
        return tuple(self._actions)

    def _build_menu(self) -> None:
        menu = QMenu()
        restore = menu.addAction("Show AURA AI")
        restore.triggered.connect(self.restore_requested.emit)
        self._actions["restore"] = restore

        new_chat = menu.addAction("New Conversation")
        new_chat.triggered.connect(self.new_chat_requested.emit)
        self._actions["new_chat"] = new_chat

        theme = menu.addAction("Toggle Theme")
        theme.triggered.connect(self.toggle_theme_requested.emit)
        self._actions["toggle_theme"] = theme

        menu.addSeparator()
        quit_action = menu.addAction("Quit AURA AI")
        quit_action.triggered.connect(self.quit_requested.emit)
        self._actions["quit"] = quit_action

        self._menu = menu

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restore_requested.emit()

    def show(self) -> None:
        """Show the system tray icon when supported by the host desktop."""
        if self._tray_icon is not None:
            self._tray_icon.show()

    def hide(self) -> None:
        """Hide the system tray icon cleanly during shutdown."""
        if self._tray_icon is not None:
            self._tray_icon.hide()

    def show_message(
        self,
        title: str,
        message: str,
        *,
        duration_ms: int = 4000,
    ) -> bool:
        """Display an OS tray notification if the tray icon is available and visible."""
        if self._tray_icon is not None and self._tray_icon.isVisible():
            self._tray_icon.showMessage(
                title,
                message,
                QSystemTrayIcon.MessageIcon.Information,
                duration_ms,
            )
            return True
        return False

    def trigger_action(self, name: str) -> bool:
        """Trigger a named tray menu action programmatically."""
        action = self._actions.get(name)
        if action is None:
            return False
        action.trigger()
        return True
