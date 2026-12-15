"""Qt-free UI coordinator bridging SystemHealthGuard and ClipboardHistoryManager to desktop UI."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from aura.automation.health_guard import (
    AlertSeverity,
    HealthReport,
    SystemHealthGuard,
    SystemMetricsSnapshot,
)
from aura.automation.os_control import (
    ClipboardEntry,
    ClipboardHistoryManager,
    ClipboardTransformMode,
)

_SEVERITY_RANK: dict[AlertSeverity, int] = {
    AlertSeverity.INFO: 1,
    AlertSeverity.WARNING: 2,
    AlertSeverity.CRITICAL: 3,
}


@dataclass(frozen=True, slots=True)
class AutomationUiState:
    """Snapshot of Section 5 health and clipboard status rendered by tray/UI."""

    active_alert_count: int = 0
    highest_severity: AlertSeverity | None = None
    last_health_summary: str = "System healthy"
    last_alert_throttled: bool = False
    clipboard_count: int = 0
    last_transform_mode: ClipboardTransformMode | None = None
    last_transformed_preview: str = ""


class AutomationUiCoordinator:
    """Coordinates proactive SystemHealthGuard alerts and ClipboardHistoryManager transforms."""

    def __init__(
        self,
        *,
        health_guard: SystemHealthGuard | None = None,
        clipboard_manager: ClipboardHistoryManager | None = None,
        alert_cooldown_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        snapshot_provider: Callable[[str | Path], SystemMetricsSnapshot] | None = None,
        on_alert_notify: Callable[[str, str, bool], None] | None = None,
        on_status_message: Callable[[str], None] | None = None,
        on_clipboard_transformed: Callable[[str, ClipboardTransformMode], None] | None = None,
        on_state_changed: Callable[[AutomationUiState], None] | None = None,
    ) -> None:
        if alert_cooldown_seconds < 0.0:
            raise ValueError("alert_cooldown_seconds must be non-negative.")

        self._health_guard = health_guard or SystemHealthGuard()
        self._clipboard = clipboard_manager or ClipboardHistoryManager()
        self._alert_cooldown_seconds = float(alert_cooldown_seconds)
        self._clock = clock
        self._snapshot_provider = snapshot_provider
        self._on_alert_notify = on_alert_notify
        self._on_status_message = on_status_message
        self._on_clipboard_transformed = on_clipboard_transformed
        self._on_state_changed = on_state_changed
        self._last_report: HealthReport | None = None
        self._alert_history: dict[str, tuple[float, AlertSeverity]] = {}
        self._state = AutomationUiState()

    @property
    def health_guard(self) -> SystemHealthGuard:
        return self._health_guard

    @property
    def clipboard_manager(self) -> ClipboardHistoryManager:
        return self._clipboard

    @property
    def last_report(self) -> HealthReport | None:
        return self._last_report

    @property
    def alert_cooldown_seconds(self) -> float:
        return self._alert_cooldown_seconds

    def set_alert_cooldown(self, cooldown_seconds: float) -> None:
        """Update duplicate-alert suppression cooldown in seconds."""
        if cooldown_seconds < 0.0:
            raise ValueError("alert_cooldown_seconds must be non-negative.")
        self._alert_cooldown_seconds = float(cooldown_seconds)

    def reset_alert_cooldowns(self) -> None:
        """Clear recorded per-code alert cooldown timestamps."""
        self._alert_history.clear()

    def set_clock(self, clock: Callable[[], float]) -> None:
        """Replace monotonic clock callable (useful for deterministic testing)."""
        self._clock = clock

    def set_snapshot_provider(
        self,
        provider: Callable[[str | Path], SystemMetricsSnapshot] | None,
    ) -> None:
        """Override telemetry snapshot collection (defaults to health_guard.collect_snapshot)."""
        self._snapshot_provider = provider

    def snapshot_ui_state(self) -> AutomationUiState:
        """Return the latest immutable health and clipboard UI state."""
        return self._state

    def _publish_state(self, state: AutomationUiState) -> None:
        self._state = state
        if self._on_state_changed is not None:
            self._on_state_changed(state)

    def run_health_check(
        self,
        snapshot: SystemMetricsSnapshot | None = None,
        *,
        disk_path: str | Path = ".",
        temp_dirs: Sequence[Path] = (),
        notify_on_healthy: bool = False,
        bypass_cooldown: bool = False,
    ) -> HealthReport:
        """Evaluate telemetry and emit throttled tray/status alerts on threshold breaches."""
        if snapshot is not None:
            resolved_snap = snapshot
        elif self._snapshot_provider is not None:
            resolved_snap = self._snapshot_provider(disk_path)
        else:
            resolved_snap = self._health_guard.collect_snapshot(disk_path)

        report = self._health_guard.evaluate(resolved_snap, temp_dirs=temp_dirs)
        self._last_report = report

        highest: AlertSeverity | None = None
        for alert in report.alerts:
            if highest is None or _SEVERITY_RANK[alert.severity] > _SEVERITY_RANK[highest]:
                highest = alert.severity

        throttled = False
        if report.alerts:
            now = self._clock()
            eligible_alerts = []
            for alert in report.alerts:
                prev = self._alert_history.get(alert.code)
                if (
                    bypass_cooldown
                    or prev is None
                    or _SEVERITY_RANK[alert.severity] > _SEVERITY_RANK[prev[1]]
                    or (now - prev[0]) >= self._alert_cooldown_seconds
                ):
                    eligible_alerts.append(alert)

            titles = ", ".join(alert.title for alert in report.alerts[:3])
            summary = f"{len(report.alerts)} health alert(s): {titles}"

            if eligible_alerts:
                for alert in eligible_alerts:
                    self._alert_history[alert.code] = (now, alert.severity)
                if self._on_alert_notify is not None:
                    is_critical = any(a.severity == AlertSeverity.CRITICAL for a in eligible_alerts)
                    top_detail = " | ".join(alert.detail for alert in eligible_alerts[:2])
                    self._on_alert_notify(
                        "AURA System Health Alert",
                        top_detail,
                        is_critical,
                    )
            else:
                throttled = True
        else:
            summary = (
                f"System healthy (CPU {resolved_snap.cpu_percent:.0f}%, "
                f"RAM {resolved_snap.ram_percent:.0f}%, "
                f"Free {resolved_snap.disk_free_gb:.1f} GB)"
            )
            if notify_on_healthy and self._on_alert_notify is not None:
                self._on_alert_notify("AURA System Health", summary, False)

        if self._on_status_message is not None:
            self._on_status_message(summary)

        self._publish_state(
            AutomationUiState(
                active_alert_count=len(report.alerts),
                highest_severity=highest,
                last_health_summary=summary,
                last_alert_throttled=throttled,
                clipboard_count=len(self._clipboard.list_entries()),
                last_transform_mode=self._state.last_transform_mode,
                last_transformed_preview=self._state.last_transformed_preview,
            )
        )
        return report

    def record_clipboard(self, text: str) -> ClipboardEntry:
        """Record text into clipboard history and refresh UI state."""
        entry = self._clipboard.record(text)
        self._publish_state(
            AutomationUiState(
                active_alert_count=self._state.active_alert_count,
                highest_severity=self._state.highest_severity,
                last_health_summary=self._state.last_health_summary,
                last_alert_throttled=self._state.last_alert_throttled,
                clipboard_count=len(self._clipboard.list_entries()),
                last_transform_mode=self._state.last_transform_mode,
                last_transformed_preview=self._state.last_transformed_preview,
            )
        )
        return entry

    def quick_transform_clipboard(
        self,
        mode: ClipboardTransformMode,
        *,
        text: str | None = None,
        entry_id: str | None = None,
        target_language: str = "English",
    ) -> str:
        """Transform a specified snippet, entry ID, or the latest clipboard history item."""
        target: str
        if entry_id:
            target = entry_id
        elif text is not None and text.strip():
            entry = self._clipboard.record(text)
            target = entry.entry_id
        else:
            entries = self._clipboard.list_entries()
            if not entries:
                raise ValueError("Clipboard history is empty.")
            target = entries[0].entry_id

        transformed = self._clipboard.transform(
            target,
            mode,
            target_language=target_language,
        )
        preview = transformed.replace("\n", " ").strip()[:120]

        if self._on_clipboard_transformed is not None:
            self._on_clipboard_transformed(transformed, mode)
        if self._on_status_message is not None:
            self._on_status_message(f"Clipboard transformed ({mode.value})")

        self._publish_state(
            AutomationUiState(
                active_alert_count=self._state.active_alert_count,
                highest_severity=self._state.highest_severity,
                last_health_summary=self._state.last_health_summary,
                last_alert_throttled=self._state.last_alert_throttled,
                clipboard_count=len(self._clipboard.list_entries()),
                last_transform_mode=mode,
                last_transformed_preview=preview,
            )
        )
        return transformed
