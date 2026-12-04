"""Non-blocking in-app notification banner and tray notification coordinator."""

from dataclasses import dataclass
from datetime import UTC, datetime

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget


@dataclass(frozen=True, slots=True)
class NotificationItem:
    """Recorded desktop notification entry."""

    title: str
    message: str
    level: str
    created_at: datetime


class NotificationBanner(QFrame):
    """Compact dismissible toast banner displayed inside MainWindow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")
        self.setVisible(False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        self._title_label = QLabel("")
        self._title_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(self._title_label)

        self._message_label = QLabel("")
        self._message_label.setProperty("role", "muted")
        layout.addWidget(self._message_label, 1)

        self._dismiss_button = QPushButton("Dismiss")
        self._dismiss_button.clicked.connect(self.hide)
        layout.addWidget(self._dismiss_button)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    @property
    def current_text(self) -> str:
        """Return currently shown banner title and message."""
        return f"{self._title_label.text()}: {self._message_label.text()}".strip(": ")

    def show_notification(
        self,
        title: str,
        message: str,
        *,
        duration_ms: int = 5000,
    ) -> None:
        """Display the banner and schedule automatic dismissal."""
        self._title_label.setText(title)
        self._message_label.setText(message)
        self.setVisible(True)
        if duration_ms > 0:
            self._timer.start(duration_ms)


class NotificationManager(QObject):
    """Coordinate in-app banners, bounded history, and optional system tray alerts."""

    notification_emitted = Signal(object)

    def __init__(
        self,
        banner: NotificationBanner,
        *,
        enabled: bool = True,
        max_history: int = 50,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._banner = banner
        self._enabled = enabled
        self._max_history = max(1, max_history)
        self._history: list[NotificationItem] = []

    @property
    def enabled(self) -> bool:
        """Return whether notifications are currently enabled."""
        return self._enabled

    @property
    def history(self) -> tuple[NotificationItem, ...]:
        """Return recorded notifications ordered oldest to newest."""
        return tuple(self._history)

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable notification presentation."""
        self._enabled = enabled
        if not enabled:
            self._banner.hide()

    def notify(
        self,
        title: str,
        message: str,
        *,
        level: str = "info",
        duration_ms: int = 5000,
    ) -> NotificationItem | None:
        """Record and display one notification when enabled."""
        if not self._enabled:
            return None
        item = NotificationItem(
            title=title,
            message=message,
            level=level,
            created_at=datetime.now(UTC),
        )
        self._history.append(item)
        if len(self._history) > self._max_history:
            del self._history[0]

        self._banner.show_notification(title, message, duration_ms=duration_ms)
        self.notification_emitted.emit(item)
        return item
