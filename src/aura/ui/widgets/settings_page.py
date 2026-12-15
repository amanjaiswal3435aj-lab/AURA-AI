"""Desktop Settings page for runtime UI preferences and read-only runtime info."""

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.core.config import Settings
from aura.ui.theme import ThemeMode


@dataclass(frozen=True, slots=True)
class DesktopPreferences:
    """Live runtime preferences editable from the desktop Settings page."""

    theme_mode: ThemeMode = ThemeMode.DARK
    default_workspace_mode: str = "chat"
    notifications_enabled: bool = True
    minimize_to_tray: bool = False
    health_poll_interval_seconds: float = 60.0
    health_alert_cooldown_seconds: float = 300.0


DESKTOP_PREFERENCES_FILENAME = "desktop_preferences.json"


def _parse_bounded_float(
    raw: dict[str, object],
    key: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    if not math.isfinite(parsed):
        return default
    return min(maximum, max(minimum, parsed))


def load_desktop_preferences(path: Path) -> DesktopPreferences | None:
    """Load persisted DesktopPreferences from JSON, returning None if absent or invalid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None

    raw_theme = str(raw.get("theme_mode", ThemeMode.DARK.value)).strip().lower()
    theme_mode = ThemeMode.LIGHT if raw_theme == ThemeMode.LIGHT.value else ThemeMode.DARK

    raw_mode = str(raw.get("default_workspace_mode", "chat")).strip().lower()
    workspace_mode = raw_mode if raw_mode in {"chat", "agent"} else "chat"

    notifications_enabled = bool(raw.get("notifications_enabled", True))
    minimize_to_tray = bool(raw.get("minimize_to_tray", True))

    health_poll_interval_seconds = _parse_bounded_float(
        raw, "health_poll_interval_seconds", 60.0, minimum=0.0, maximum=3600.0
    )
    health_alert_cooldown_seconds = _parse_bounded_float(
        raw, "health_alert_cooldown_seconds", 300.0, minimum=0.0, maximum=86400.0
    )

    return DesktopPreferences(
        theme_mode=theme_mode,
        default_workspace_mode=workspace_mode,
        notifications_enabled=notifications_enabled,
        minimize_to_tray=minimize_to_tray,
        health_poll_interval_seconds=health_poll_interval_seconds,
        health_alert_cooldown_seconds=health_alert_cooldown_seconds,
    )


def save_desktop_preferences(path: Path, preferences: DesktopPreferences) -> None:
    """Atomically persist DesktopPreferences as UTF-8 JSON inside the data directory."""
    payload = {
        "theme_mode": preferences.theme_mode.value,
        "default_workspace_mode": preferences.default_workspace_mode,
        "notifications_enabled": bool(preferences.notifications_enabled),
        "minimize_to_tray": bool(preferences.minimize_to_tray),
        "health_poll_interval_seconds": float(preferences.health_poll_interval_seconds),
        "health_alert_cooldown_seconds": float(preferences.health_alert_cooldown_seconds),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".aura_prefs_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class SettingsPage(QWidget):
    """Configure desktop preferences and inspect validated AURA runtime settings."""

    preferences_applied = Signal(object)

    def __init__(
        self,
        *,
        initial_preferences: DesktopPreferences | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        prefs = initial_preferences or DesktopPreferences()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(12)

        title = QLabel("Settings")
        title.setProperty("role", "title")
        layout.addWidget(title)

        prefs_card = QFrame()
        prefs_card.setProperty("role", "card")
        prefs_form = QFormLayout(prefs_card)
        prefs_form.setContentsMargins(14, 12, 14, 12)
        prefs_form.setSpacing(10)

        self._theme_combo = QComboBox()
        self._theme_combo.addItem("Dark", ThemeMode.DARK.value)
        self._theme_combo.addItem("Light", ThemeMode.LIGHT.value)
        idx = self._theme_combo.findData(prefs.theme_mode.value)
        if idx >= 0:
            self._theme_combo.setCurrentIndex(idx)
        prefs_form.addRow("Appearance Theme:", self._theme_combo)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Chat", "chat")
        self._mode_combo.addItem("Agent (Tools)", "agent")
        mode_idx = self._mode_combo.findData(prefs.default_workspace_mode)
        if mode_idx >= 0:
            self._mode_combo.setCurrentIndex(mode_idx)
        prefs_form.addRow("Default Workspace Mode:", self._mode_combo)

        self._notifications_checkbox = QCheckBox("Enable in-app and system tray notifications")
        self._notifications_checkbox.setChecked(prefs.notifications_enabled)
        prefs_form.addRow("Notifications:", self._notifications_checkbox)

        self._tray_checkbox = QCheckBox("Minimize window to system tray when closed")
        self._tray_checkbox.setChecked(prefs.minimize_to_tray)
        prefs_form.addRow("System Tray:", self._tray_checkbox)

        self._health_poll_spin = QDoubleSpinBox()
        self._health_poll_spin.setRange(0.0, 3600.0)
        self._health_poll_spin.setDecimals(1)
        self._health_poll_spin.setSingleStep(5.0)
        self._health_poll_spin.setSuffix(" s")
        self._health_poll_spin.setSpecialValueText("Disabled (0 s)")
        self._health_poll_spin.setToolTip(
            "Interval between automatic SystemHealthGuard checks (0 disables polling)."
        )
        self._health_poll_spin.setValue(prefs.health_poll_interval_seconds)
        prefs_form.addRow("Health Poll Interval:", self._health_poll_spin)

        self._health_cooldown_spin = QDoubleSpinBox()
        self._health_cooldown_spin.setRange(0.0, 86400.0)
        self._health_cooldown_spin.setDecimals(1)
        self._health_cooldown_spin.setSingleStep(30.0)
        self._health_cooldown_spin.setSuffix(" s")
        self._health_cooldown_spin.setToolTip(
            "Minimum cooldown before repeating identical health alerts "
            "(severity escalations notify immediately)."
        )
        self._health_cooldown_spin.setValue(prefs.health_alert_cooldown_seconds)
        prefs_form.addRow("Health Alert Cooldown:", self._health_cooldown_spin)

        apply_row = QHBoxLayout()
        apply_row.addStretch(1)
        self._apply_button = QPushButton("Apply Preferences")
        self._apply_button.setProperty("role", "primary")
        self._apply_button.clicked.connect(self.apply_preferences)
        apply_row.addWidget(self._apply_button)
        prefs_form.addRow("", apply_row)

        layout.addWidget(prefs_card)

        runtime_card = QFrame()
        runtime_card.setProperty("role", "card")
        runtime_form = QFormLayout(runtime_card)
        runtime_form.setContentsMargins(14, 12, 14, 12)
        runtime_form.setSpacing(8)

        self._env_label = QLabel("—")
        self._data_dir_label = QLabel("—")
        self._ollama_label = QLabel("—")
        self._limits_label = QLabel("—")
        self._allowed_apps_label = QLabel("—")
        self._desktop_input_label = QLabel("—")
        self._clipboard_read_label = QLabel("-")
        self._cloud_sensitive_label = QLabel("-")
        self._health_defaults_label = QLabel("-")
        self._approved_dirs_list = QListWidget()
        self._approved_dirs_list.setMaximumHeight(96)

        runtime_form.addRow("Environment:", self._env_label)
        runtime_form.addRow("Data Directory:", self._data_dir_label)
        runtime_form.addRow("Ollama Endpoint:", self._ollama_label)
        runtime_form.addRow("Agent Execution Limits:", self._limits_label)
        runtime_form.addRow("Allowed Applications:", self._allowed_apps_label)
        runtime_form.addRow("Desktop Input Policy:", self._desktop_input_label)
        runtime_form.addRow("Clipboard Read Policy:", self._clipboard_read_label)
        runtime_form.addRow("Cloud Sensitive Data:", self._cloud_sensitive_label)
        runtime_form.addRow("Health Monitor Defaults:", self._health_defaults_label)
        runtime_form.addRow("Approved Directories:", self._approved_dirs_list)

        layout.addWidget(runtime_card)
        layout.addStretch(1)

    @property
    def health_poll_interval_seconds(self) -> float:
        """Return the currently selected health polling interval in seconds."""
        return float(self._health_poll_spin.value())

    @property
    def health_alert_cooldown_seconds(self) -> float:
        """Return the currently selected health alert cooldown in seconds."""
        return float(self._health_cooldown_spin.value())

    def set_health_poll_interval_seconds(self, seconds: float) -> None:
        """Set the health polling interval spinbox value without emitting signals."""
        self._health_poll_spin.setValue(min(3600.0, max(0.0, float(seconds))))

    def set_health_alert_cooldown_seconds(self, seconds: float) -> None:
        """Set the health alert cooldown spinbox value without emitting signals."""
        self._health_cooldown_spin.setValue(min(86400.0, max(0.0, float(seconds))))

    def current_preferences(self) -> DesktopPreferences:
        """Build a DesktopPreferences snapshot from current form controls."""
        return DesktopPreferences(
            theme_mode=ThemeMode(str(self._theme_combo.currentData())),
            default_workspace_mode=str(self._mode_combo.currentData()),
            notifications_enabled=self._notifications_checkbox.isChecked(),
            minimize_to_tray=self._tray_checkbox.isChecked(),
            health_poll_interval_seconds=float(self._health_poll_spin.value()),
            health_alert_cooldown_seconds=float(self._health_cooldown_spin.value()),
        )

    def set_preferences(self, prefs: DesktopPreferences) -> None:
        """Populate all preference controls from a snapshot without emitting signals."""
        theme_idx = self._theme_combo.findData(prefs.theme_mode.value)
        if theme_idx >= 0:
            self._theme_combo.setCurrentIndex(theme_idx)
        mode_idx = self._mode_combo.findData(prefs.default_workspace_mode)
        if mode_idx >= 0:
            self._mode_combo.setCurrentIndex(mode_idx)
        self._notifications_checkbox.setChecked(prefs.notifications_enabled)
        self._tray_checkbox.setChecked(prefs.minimize_to_tray)
        self.set_health_poll_interval_seconds(prefs.health_poll_interval_seconds)
        self.set_health_alert_cooldown_seconds(prefs.health_alert_cooldown_seconds)

    def sync_theme_mode(self, mode: ThemeMode) -> None:
        """Sync the theme selector without re-emitting preferences_applied."""
        idx = self._theme_combo.findData(mode.value)
        if idx >= 0:
            self._theme_combo.setCurrentIndex(idx)

    def set_runtime_settings(self, settings: Settings) -> None:
        """Display validated read-only runtime configuration from Settings."""
        self._env_label.setText(settings.environment)
        self._data_dir_label.setText(str(settings.data_dir))
        self._ollama_label.setText(settings.ollama_base_url)
        self._limits_label.setText(
            f"Steps: {settings.agent_max_steps_per_task} | "
            f"Tool calls: {settings.agent_max_tool_calls_per_task} | "
            f"Retries: {settings.agent_max_retries_per_tool_call}"
        )
        allowed_apps = sorted(settings.agent_allowed_applications)
        self._allowed_apps_label.setText(
            ", ".join(allowed_apps) if allowed_apps else "(None — app control default-deny)"
        )
        self._desktop_input_label.setText(
            "Enabled (approval required)"
            if settings.agent_allow_desktop_input
            else "Disabled (default-deny)"
        )
        self._clipboard_read_label.setText(
            "Opted-in (per-operation approval required)"
            if settings.agent_allow_clipboard_read
            else "Disabled (default-deny)"
        )
        self._cloud_sensitive_label.setText(
            "Allowed (explicit opt-in)"
            if settings.agent_allow_cloud_sensitive_data
            else "Blocked for cloud providers (local-only)"
        )
        self._health_defaults_label.setText(
            f"Poll: {settings.health_poll_interval_seconds:.1f} s | "
            f"Cooldown: {settings.health_alert_cooldown_seconds:.1f} s"
        )
        self._approved_dirs_list.clear()
        if not settings.agent_approved_directories:
            self._approved_dirs_list.addItem("(None configured — filesystem tools default-deny)")
        else:
            for directory in settings.agent_approved_directories:
                self._approved_dirs_list.addItem(str(directory))

    def apply_preferences(self) -> DesktopPreferences:
        """Emit preferences_applied with the current form selections."""
        prefs = self.current_preferences()
        self.preferences_applied.emit(prefs)
        return prefs
