"""Dark and light Qt stylesheet themes for the AURA AI desktop interface."""

from dataclasses import dataclass
from enum import StrEnum

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from aura.ui.theme_palette import build_unified_qss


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
    window_bg="#0B1014",
    surface_bg="#0F151A",
    elevated_bg="#141D24",
    border="#1C2730",
    text_primary="#EAF0F5",
    text_secondary="#8EA0B2",
    accent="#10B981",
    accent_hover="#18CA8F",
    accent_text="#FFFFFF",
    success="#10B981",
    warning="#F59E0B",
    danger="#EF4444",
    input_bg="#141D24",
    selection_bg="#0E261F",
)

LIGHT_PALETTE = ThemePalette(
    mode=ThemeMode.LIGHT,
    window_bg="#F3F6F9",
    surface_bg="#FFFFFF",
    elevated_bg="#EBF0F5",
    border="#D5DEE6",
    text_primary="#0F172A",
    text_secondary="#475569",
    accent="#059669",
    accent_hover="#047857",
    accent_text="#FFFFFF",
    success="#059669",
    warning="#D97706",
    danger="#DC2626",
    input_bg="#FFFFFF",
    selection_bg="#DCFCE7",
)


def get_palette(mode: ThemeMode) -> ThemePalette:
    """Return the semantic color palette for a theme mode."""
    return DARK_PALETTE if mode is ThemeMode.DARK else LIGHT_PALETTE


def build_stylesheet(mode: ThemeMode) -> str:
    """Compile the Studio Workspace Qt stylesheet for the requested theme mode."""
    return build_unified_qss(mode is ThemeMode.DARK).strip()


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
