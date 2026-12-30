"""Desktop Settings page for runtime UI preferences and read-only runtime info."""

import json
import logging
import math
import os
import tempfile
import threading
import time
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
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.core.config import Settings
from aura.ui.theme import ThemeMode

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DesktopPreferences:
    """Live runtime preferences editable from the desktop Settings page."""

    theme_mode: ThemeMode = ThemeMode.DARK
    default_workspace_mode: str = "chat"
    notifications_enabled: bool = True
    minimize_to_tray: bool = False
    health_poll_interval_seconds: float = 60.0
    health_alert_cooldown_seconds: float = 300.0
    active_window_perception_enabled: bool = False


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


_WINDOWS_RETRY_ATTEMPTS = 10
_WINDOWS_RETRY_BASE_DELAY_SECONDS = 0.01
_WINDOWS_RETRY_MAX_DELAY_SECONDS = 0.05
_PREFERENCES_IO_LOCK = threading.RLock()


def _parse_bool(raw: dict[str, object], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"true", "1", "yes", "on"}:
            return True
        if cleaned in {"false", "0", "no", "off"}:
            return False
    return default


def _read_text_with_retry(path: Path) -> str:
    for attempt in range(_WINDOWS_RETRY_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8-sig")
        except PermissionError:
            if attempt >= _WINDOWS_RETRY_ATTEMPTS - 1:
                raise
            delay = min(
                _WINDOWS_RETRY_MAX_DELAY_SECONDS,
                _WINDOWS_RETRY_BASE_DELAY_SECONDS * (attempt + 1),
            )
            time.sleep(delay)
    raise PermissionError(f"Unable to read preferences file: {path}")


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(_WINDOWS_RETRY_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= _WINDOWS_RETRY_ATTEMPTS - 1:
                raise
            delay = min(
                _WINDOWS_RETRY_MAX_DELAY_SECONDS,
                _WINDOWS_RETRY_BASE_DELAY_SECONDS * (attempt + 1),
            )
            time.sleep(delay)


def load_desktop_preferences(path: Path) -> DesktopPreferences | None:
    """Load persisted DesktopPreferences from JSON, returning None if absent or invalid."""
    with _PREFERENCES_IO_LOCK:
        if not path.is_file():
            return None
        try:
            text = _read_text_with_retry(path)
        except OSError, ValueError:
            return None

    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None

    raw_theme = str(raw.get("theme_mode", ThemeMode.DARK.value)).strip().lower()
    theme_mode = ThemeMode.LIGHT if raw_theme == ThemeMode.LIGHT.value else ThemeMode.DARK

    raw_mode = str(raw.get("default_workspace_mode", "chat")).strip().lower()
    workspace_mode = raw_mode if raw_mode in {"chat", "agent"} else "chat"

    notifications_enabled = _parse_bool(raw, "notifications_enabled", True)
    minimize_to_tray = _parse_bool(raw, "minimize_to_tray", False)
    active_window_perception_enabled = raw.get("active_window_perception_enabled") is True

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
        active_window_perception_enabled=active_window_perception_enabled,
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
        "active_window_perception_enabled": bool(preferences.active_window_perception_enabled),
    }
    with _PREFERENCES_IO_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".aura_prefs_", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        fd_owned = True
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                fd_owned = False
                json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(tmp_path, path)
        except BaseException:
            if fd_owned:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise


class SettingsPage(QWidget):
    """Configure desktop preferences and inspect validated AURA runtime settings."""

    preferences_applied = Signal(object)
    profile_updated = Signal(str, str)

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

        self._tray_checkbox = QCheckBox("Keep running in system tray when closed")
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

        self._active_window_checkbox = QCheckBox(
            "Share active window title on non-private turns (bounded, redacted)"
        )
        self._active_window_checkbox.setToolTip(
            "Opt-in only. Captures foreground window title and process name "
            "(excluding AURA) for one turn. Skipped on private turns."
        )
        self._active_window_checkbox.setChecked(prefs.active_window_perception_enabled)
        prefs_form.addRow("Active Window Context:", self._active_window_checkbox)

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

        self._profile_manager: object | None = None
        self._episodic_store: object | None = None
        prompting_card = QFrame()
        prompting_card.setProperty("role", "card")
        prompting_form = QFormLayout(prompting_card)
        prompting_form.setContentsMargins(14, 12, 14, 12)
        prompting_form.setSpacing(8)

        self._prompt_version_label = QLabel("—")
        self._prompt_adapter_label = QLabel("Model-independent default")
        self._profile_name_input = QLineEdit()
        self._profile_name_input.setPlaceholderText("Preferred name")
        self._profile_semester_input = QLineEdit()
        self._profile_semester_input.setPlaceholderText("Current semester / academic stage")
        self._learning_pref_label = QLabel("—")
        self._projects_list = QListWidget()
        self._projects_list.setMaximumHeight(72)
        self._context_diag_label = QLabel("No conversation turn assembled yet.")
        self._context_diag_label.setWordWrap(True)

        episodic_controls_row = QHBoxLayout()
        self._episodic_project_combo = QComboBox()
        self._episodic_project_combo.setToolTip(
            "Select a project to inspect recent read-only episodic briefs."
        )
        self._episodic_project_combo.setEnabled(False)
        self._episodic_project_combo.currentTextChanged.connect(
            self._refresh_episodic_briefs_preview
        )
        self._episodic_refresh_btn = QPushButton("Refresh")
        self._episodic_refresh_btn.setToolTip("Reload recent episodic briefs")
        self._episodic_refresh_btn.clicked.connect(self.refresh_episodic_briefs)
        episodic_controls_row.addWidget(self._episodic_project_combo, 1)
        episodic_controls_row.addWidget(self._episodic_refresh_btn)

        self._episodic_briefs_list = QListWidget()
        self._episodic_briefs_list.setMaximumHeight(96)
        self._episodic_briefs_list.setWordWrap(True)
        self._episodic_briefs_list.addItem("Episodic memory store not attached.")

        save_profile_row = QHBoxLayout()
        self._save_profile_btn = QPushButton("Save Profile Updates")
        self._save_profile_btn.clicked.connect(self.save_profile_updates)
        self._profile_save_status = QLabel("")
        save_profile_row.addWidget(self._save_profile_btn)
        save_profile_row.addWidget(self._profile_save_status)
        save_profile_row.addStretch(1)

        prompting_form.addRow("Active Prompt Version:", self._prompt_version_label)
        prompting_form.addRow("Model Prompt Adapters:", self._prompt_adapter_label)
        prompting_form.addRow("Preferred Name:", self._profile_name_input)
        prompting_form.addRow("Academic Stage:", self._profile_semester_input)
        prompting_form.addRow("Learning Preferences:", self._learning_pref_label)
        prompting_form.addRow("Isolated Projects:", self._projects_list)
        prompting_form.addRow("Context Diagnostics:", self._context_diag_label)
        prompting_form.addRow("Episodic Briefs:", episodic_controls_row)
        prompting_form.addRow("", self._episodic_briefs_list)
        prompting_form.addRow("", save_profile_row)

        layout.addWidget(prompting_card)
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

    @property
    def active_window_perception_enabled(self) -> bool:
        """Return whether opt-in active-window capture is enabled."""
        return bool(self._active_window_checkbox.isChecked())

    def set_active_window_perception_enabled(self, enabled: bool) -> None:
        """Set the active-window perception checkbox without emitting signals."""
        self._active_window_checkbox.setChecked(bool(enabled))

    def current_preferences(self) -> DesktopPreferences:
        """Build a DesktopPreferences snapshot from current form controls."""
        return DesktopPreferences(
            theme_mode=ThemeMode(str(self._theme_combo.currentData())),
            default_workspace_mode=str(self._mode_combo.currentData()),
            notifications_enabled=self._notifications_checkbox.isChecked(),
            minimize_to_tray=self._tray_checkbox.isChecked(),
            health_poll_interval_seconds=float(self._health_poll_spin.value()),
            health_alert_cooldown_seconds=float(self._health_cooldown_spin.value()),
            active_window_perception_enabled=self._active_window_checkbox.isChecked(),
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
        self.set_active_window_perception_enabled(prefs.active_window_perception_enabled)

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

    def set_prompting_state(
        self,
        *,
        prompt_manager: object | None = None,
        profile_manager: object | None = None,
        diagnostics: object | None = None,
        episodic_store: object | None = None,
    ) -> None:
        """Populate Prompt Management, Profile, Project, and Context Diagnostics UI."""
        self._profile_manager = profile_manager
        if episodic_store is not None:
            self._episodic_store = episodic_store

        if prompt_manager is not None and hasattr(prompt_manager, "get_active_template"):
            tpl = prompt_manager.get_active_template()
            versions = prompt_manager.version_manager.list_versions(tpl.prompt_id)
            used_fallback = bool(getattr(prompt_manager, "used_fallback", False))
            fallback_tag = " [FALLBACK]" if used_fallback else ""
            self._prompt_version_label.setText(
                f"{tpl.prompt_id} v{tpl.version}{fallback_tag} "
                f"(sha256:{tpl.content_sha256[:10]}, {len(versions)} version(s))"
            )
            source_desc = tpl.source_path or "built-in fallback"
            self._prompt_version_label.setToolTip(
                f"Prompt ID: {tpl.prompt_id}\n"
                f"Version: {tpl.version}\n"
                f"SHA-256: {tpl.content_sha256}\n"
                f"Source: {source_desc}\n"
                f"Stored versions: {len(versions)}"
            )
            adapters = prompt_manager.model_adapter.list_adapters()
            enabled = [a.adapter_id for a in adapters if a.enabled]
            self._prompt_adapter_label.setText(
                ", ".join(enabled) if enabled else "Model-independent default (0 overrides active)"
            )

        if profile_manager is not None and hasattr(profile_manager, "get_entry"):
            from aura.prompting.profiles import ProfileCategory

            name_entry = profile_manager.get_entry(ProfileCategory.IDENTITY, "preferred_name")
            if name_entry is not None:
                self._profile_name_input.setText(str(name_entry.value))
            sem_entry = profile_manager.get_entry(
                ProfileCategory.EDUCATION,
                "last_recorded_semester",
            )
            if sem_entry is not None:
                self._profile_semester_input.setText(str(sem_entry.value))
            prog_entry = profile_manager.get_entry(
                ProfileCategory.LEARNING_PREFERENCES,
                "progression",
            )
            dsa_entry = profile_manager.get_entry(
                ProfileCategory.PROGRAMMING_PREFERENCES,
                "dsa_primary_language",
            )
            parts = []
            if prog_entry is not None:
                parts.append(str(prog_entry.value))
            if dsa_entry is not None:
                parts.append(f"DSA: {dsa_entry.value}")
            self._learning_pref_label.setText(" | ".join(parts) if parts else "—")

            self._projects_list.clear()
            for proj in profile_manager.list_projects():
                self._projects_list.addItem(f"{proj.project_id} — {proj.name} ({proj.root_path})")

        if diagnostics is not None:
            self.update_context_diagnostics(diagnostics)
        self.refresh_episodic_briefs()

    def refresh_episodic_briefs(self) -> None:
        """Reload read-only episodic project options and recent briefs preview."""
        store = self._episodic_store
        prev = self._episodic_project_combo.currentText()
        self._episodic_project_combo.blockSignals(True)
        try:
            self._episodic_project_combo.clear()
            projects: list[str] = []
            if store is not None and hasattr(store, "list_projects"):
                try:
                    projects = [str(p) for p in store.list_projects() if p]
                except Exception as exc:
                    logger.debug("Skipped episodic project list refresh: %s", exc)
                    projects = []
            if projects:
                self._episodic_project_combo.addItems(projects)
                self._episodic_project_combo.setEnabled(True)
                if prev in projects:
                    self._episodic_project_combo.setCurrentText(prev)
            else:
                self._episodic_project_combo.setEnabled(False)
        finally:
            self._episodic_project_combo.blockSignals(False)
        self._refresh_episodic_briefs_preview(self._episodic_project_combo.currentText())

    def _refresh_episodic_briefs_preview(self, project_id: str) -> None:
        """Display recent read-only episodic briefs for the selected project."""
        self._episodic_briefs_list.clear()
        store = self._episodic_store
        if store is None or not hasattr(store, "recent_briefs"):
            self._episodic_briefs_list.addItem("Episodic memory store not attached.")
            return
        pid = project_id.strip()
        if not pid:
            self._episodic_briefs_list.addItem("No episodic briefs saved yet.")
            return
        try:
            briefs = list(store.recent_briefs(pid, limit=5))
        except Exception as exc:
            logger.debug("Skipped episodic briefs preview for %s: %s", pid, exc)
            self._episodic_briefs_list.addItem("Unable to read episodic briefs.")
            return
        if not briefs:
            self._episodic_briefs_list.addItem(f"No briefs saved for {pid}.")
            return
        for brief in briefs:
            ts = str(getattr(brief, "created_at", "")).strip()
            stamp = ts[:16].replace("T", " ") if ts else ""
            summary = str(getattr(brief, "summary", "")).strip()
            entry = f"[{stamp}] {summary}" if stamp else summary
            open_items = getattr(brief, "open_items", ()) or ()
            if open_items:
                joined = ", ".join(str(x) for x in open_items)
                entry = f"{entry} (Open: {joined})"
            self._episodic_briefs_list.addItem(entry)

    def update_context_diagnostics(self, diagnostics: object) -> None:
        """Display latest privacy-safe context assembly diagnostics."""
        domain = getattr(diagnostics, "domain", "unknown")
        mode = getattr(diagnostics, "response_mode", "unknown")
        proj = getattr(diagnostics, "active_project_id", None) or "none"
        est = getattr(diagnostics, "estimated_input_tokens", 0)
        avail = getattr(diagnostics, "available_input_tokens", 0)
        included = ", ".join(getattr(diagnostics, "included_sections", ()))
        dropped = ", ".join(getattr(diagnostics, "dropped_sections", ())) or "none"
        self._context_diag_label.setText(
            f"Domain: {domain} | Mode: {mode} | Project: {proj} | "
            f"Budget: {est}/{avail} tok | Included: [{included}] | Trimmed: {dropped}"
        )

    def save_profile_updates(self) -> bool:
        """Persist user-confirmed name and academic stage updates to UserProfileManager."""
        if self._profile_manager is None or not hasattr(self._profile_manager, "upsert_entry"):
            self._profile_save_status.setText("Profile service not attached.")
            return False
        from aura.prompting.profiles import ProfileCategory, ProfileSource

        name_val = self._profile_name_input.text().strip()
        sem_val = self._profile_semester_input.text().strip()
        saved_any = False
        if name_val:
            self._profile_manager.upsert_entry(
                category=ProfileCategory.IDENTITY,
                key="preferred_name",
                value=name_val,
                source=ProfileSource.USER_EXPLICIT,
                user_confirmed=True,
            )
            self.profile_updated.emit("identity.preferred_name", name_val)
            saved_any = True
        if sem_val:
            self._profile_manager.upsert_entry(
                category=ProfileCategory.EDUCATION,
                key="last_recorded_semester",
                value=sem_val,
                source=ProfileSource.USER_EXPLICIT,
                user_confirmed=True,
            )
            self.profile_updated.emit("education.last_recorded_semester", sem_val)
            saved_any = True
        self._profile_save_status.setText("Saved (confirmed)" if saved_any else "Nothing to save")
        return saved_any
