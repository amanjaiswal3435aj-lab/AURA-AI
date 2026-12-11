"""Dark and light Qt stylesheet themes for the AURA AI desktop interface."""

from dataclasses import dataclass
from enum import StrEnum

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget


class ThemeMode(StrEnum):
    """Supported desktop color themes."""

    DARK = "dark"
    LIGHT = "light"


@dataclass(frozen=True, slots=True)
class ThemePalette:
    """Semantic color tokens used to compile Qt stylesheets."""

    mode: ThemeMode
    window_bg: str
    surface_bg: str
    elevated_bg: str
    border: str
    text_primary: str
    text_secondary: str
    accent: str
    accent_hover: str
    accent_text: str
    success: str
    warning: str
    danger: str
    input_bg: str
    selection_bg: str


DARK_PALETTE = ThemePalette(
    mode=ThemeMode.DARK,
    window_bg="#11151C",
    surface_bg="#181E29",
    elevated_bg="#212938",
    border="#2E384B",
    text_primary="#EEF2F7",
    text_secondary="#9AA7BD",
    accent="#4F8CFF",
    accent_hover="#669BFF",
    accent_text="#FFFFFF",
    success="#2ECC71",
    warning="#F5B041",
    danger="#E74C3C",
    input_bg="#141923",
    selection_bg="#283B5E",
)

LIGHT_PALETTE = ThemePalette(
    mode=ThemeMode.LIGHT,
    window_bg="#F5F7FB",
    surface_bg="#FFFFFF",
    elevated_bg="#EDF1F7",
    border="#D5DCE6",
    text_primary="#161C26",
    text_secondary="#526075",
    accent="#2563EB",
    accent_hover="#1D4ED8",
    accent_text="#FFFFFF",
    success="#15803D",
    warning="#B45309",
    danger="#DC2626",
    input_bg="#FFFFFF",
    selection_bg="#DBEAFE",
)


def get_palette(mode: ThemeMode) -> ThemePalette:
    """Return the semantic color palette for a theme mode."""
    return DARK_PALETTE if mode is ThemeMode.DARK else LIGHT_PALETTE


def build_stylesheet(mode: ThemeMode) -> str:
    """Compile a clean Qt stylesheet for the requested theme mode."""
    p = get_palette(mode)
    return f"""
QMainWindow, QDialog, QWidget {{
    background-color: {p.window_bg};
    color: {p.text_primary};
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}}

QFrame[role="card"], QFrame[role="panel"] {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 8px;
}}

QLabel[role="muted"] {{
    color: {p.text_secondary};
    background-color: transparent;
}}

QLabel[role="title"] {{
    font-size: 16px;
    font-weight: 600;
    color: {p.text_primary};
    background-color: transparent;
}}

QPushButton {{
    background-color: {p.elevated_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 6px;
    padding: 6px 12px;
}}

QPushButton:hover {{
    border-color: {p.accent};
}}

QPushButton:disabled {{
    color: {p.text_secondary};
}}

QPushButton[role="primary"] {{
    background-color: {p.accent};
    color: {p.accent_text};
    border: 1px solid {p.accent};
    font-weight: 600;
}}

QPushButton[role="primary"]:hover {{
    background-color: {p.accent_hover};
}}

QPushButton[role="danger"] {{
    background-color: {p.danger};
    color: #FFFFFF;
    border: 1px solid {p.danger};
    font-weight: 600;
}}

QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox {{
    background-color: {p.input_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 6px;
    padding: 6px 8px;
}}

QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{
    border: 1px solid {p.accent};
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 22px;
    border-left: 1px solid {p.border};
}}

QComboBox QAbstractItemView {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.accent};
    selection-background-color: {p.selection_bg};
    selection-color: {p.text_primary};
    outline: 0;
}}

QComboBox QAbstractItemView::item {{
    padding: 6px 10px;
    min-height: 24px;
}}

QComboBox QAbstractItemView::item:hover {{
    background-color: {p.elevated_bg};
}}

QPushButton[role="mode_toggle"]:checked {{
    background-color: {p.accent};
    color: {p.accent_text};
    border: 1px solid {p.accent};
    font-weight: 600;
}}

QListWidget, QTableWidget, QTreeWidget {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 6px;
    alternate-background-color: {p.elevated_bg};
}}

QListWidget::item:selected, QTableWidget::item:selected {{
    background-color: {p.selection_bg};
    color: {p.text_primary};
}}

QHeaderView::section {{
    background-color: {p.elevated_bg};
    color: {p.text_secondary};
    border: none;
    border-bottom: 1px solid {p.border};
    padding: 6px 8px;
    font-weight: 600;
}}

QProgressBar {{
    background-color: {p.elevated_bg};
    border: 1px solid {p.border};
    border-radius: 4px;
    text-align: center;
}}

QProgressBar::chunk {{
    background-color: {p.accent};
    border-radius: 3px;
}}

QStatusBar {{
    background-color: {p.surface_bg};
    border-top: 1px solid {p.border};
    color: {p.text_secondary};
}}
""".strip()


class ThemeManager(QObject):
    """Manage active desktop theme mode and apply compiled QSS stylesheets."""

    theme_changed = Signal(str)

    def __init__(
        self,
        initial_mode: ThemeMode = ThemeMode.DARK,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._mode = initial_mode

    @property
    def mode(self) -> ThemeMode:
        """Return the currently active theme mode."""
        return self._mode

    @property
    def palette(self) -> ThemePalette:
        """Return the active semantic color palette."""
        return get_palette(self._mode)

    def stylesheet(self) -> str:
        """Return the compiled stylesheet for the current theme."""
        return build_stylesheet(self._mode)

    def set_theme(
        self,
        mode: ThemeMode,
        target: QApplication | QWidget | None = None,
    ) -> None:
        """Switch theme mode, apply QSS to target (or active QApplication), and emit signal."""
        self._mode = mode
        qss = self.stylesheet()
        resolved_target = target if target is not None else QApplication.instance()
        if isinstance(resolved_target, (QApplication, QWidget)):
            resolved_target.setStyleSheet(qss)
        self.theme_changed.emit(mode.value)

    def toggle(self, target: QApplication | QWidget | None = None) -> ThemeMode:
        """Toggle between dark and light themes and return the new mode."""
        next_mode = ThemeMode.LIGHT if self._mode is ThemeMode.DARK else ThemeMode.DARK
        self.set_theme(next_mode, target=target)
        return next_mode
