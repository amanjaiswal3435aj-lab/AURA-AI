"""Unit tests wiring SystemHealthGuard and ClipboardHistoryManager into tray and MainWindow."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.automation import (
    AlertSeverity,
    AutomationUiCoordinator,
    ClipboardTransformMode,
    ProcessSample,
    SystemMetricsSnapshot,
)
from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.widgets.settings_page import (
    DESKTOP_PREFERENCES_FILENAME,
    DesktopPreferences,
    load_desktop_preferences,
    save_desktop_preferences,
)
from aura.ui.widgets.system_tray import AuraSystemTrayController

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def _pump_until(app: QApplication, predicate, timeout_seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(predicate())


def test_automation_ui_coordinator_health_alerts_and_clipboard_transforms(tmp_path: Path) -> None:
    notifications: list[tuple[str, str, bool]] = []
    statuses: list[str] = []
    transforms: list[tuple[str, ClipboardTransformMode]] = []

    coordinator = AutomationUiCoordinator(
        on_alert_notify=lambda title, msg, crit: notifications.append((title, msg, crit)),
        on_status_message=statuses.append,
        on_clipboard_transformed=lambda txt, mode: transforms.append((txt, mode)),
    )

    critical_snap = SystemMetricsSnapshot(
        cpu_percent=96.5,
        ram_percent=90.0,
        disk_used_percent=88.0,
        disk_free_gb=6.0,
        battery_percent=9.0,
        power_plugged=False,
        processes=(ProcessSample(pid=999, name="worker.exe", cpu_percent=80.0, memory_mb=2600.0),),
    )
    report = coordinator.run_health_check(critical_snap, temp_dirs=[tmp_path])
    state = coordinator.snapshot_ui_state()
    assert len(report.alerts) >= 4
    assert state.active_alert_count == len(report.alerts)
    assert state.highest_severity == AlertSeverity.CRITICAL
    assert state.last_alert_throttled is False
    assert len(notifications) == 1
    assert notifications[0][2] is True
    assert statuses[-1].startswith(f"{len(report.alerts)} health alert(s):")

    coordinator.record_clipboard("Contact dev@example.com or https://aura.local/status")
    emails = coordinator.quick_transform_clipboard(ClipboardTransformMode.EXTRACT_EMAILS)
    assert emails == "dev@example.com"
    assert transforms[-1] == ("dev@example.com", ClipboardTransformMode.EXTRACT_EMAILS)
    assert coordinator.snapshot_ui_state().last_transform_mode == (
        ClipboardTransformMode.EXTRACT_EMAILS
    )


def test_automation_ui_coordinator_cooldown_throttling_escalation_and_bypass() -> None:
    now = [100.0]
    notifications: list[tuple[str, str, bool]] = []
    coordinator = AutomationUiCoordinator(
        alert_cooldown_seconds=120.0,
        clock=lambda: now[0],
        on_alert_notify=lambda title, msg, crit: notifications.append((title, msg, crit)),
    )

    warn_cpu = SystemMetricsSnapshot(
        cpu_percent=91.0,
        ram_percent=40.0,
        disk_used_percent=50.0,
        disk_free_gb=100.0,
    )
    crit_cpu = SystemMetricsSnapshot(
        cpu_percent=97.0,
        ram_percent=40.0,
        disk_used_percent=50.0,
        disk_free_gb=100.0,
    )

    # 1. Initial breach notifies immediately
    coordinator.run_health_check(warn_cpu)
    assert len(notifications) == 1
    assert notifications[-1][2] is False
    assert coordinator.snapshot_ui_state().last_alert_throttled is False

    # 2. Repeat breach within cooldown is throttled
    now[0] += 30.0
    coordinator.run_health_check(warn_cpu)
    assert len(notifications) == 1
    assert coordinator.snapshot_ui_state().last_alert_throttled is True

    # 3. Severity escalation (WARNING -> CRITICAL) bypasses cooldown immediately
    now[0] += 10.0
    coordinator.run_health_check(crit_cpu)
    assert len(notifications) == 2
    assert notifications[-1][2] is True
    assert coordinator.snapshot_ui_state().last_alert_throttled is False

    # 4. Same CRITICAL breach within cooldown is throttled
    now[0] += 60.0
    coordinator.run_health_check(crit_cpu)
    assert len(notifications) == 2
    assert coordinator.snapshot_ui_state().last_alert_throttled is True

    # 5. Cooldown expiry permits re-alerting
    now[0] += 65.0
    coordinator.run_health_check(crit_cpu)
    assert len(notifications) == 3
    assert coordinator.snapshot_ui_state().last_alert_throttled is False

    # 6. Manual check bypasses cooldown regardless of elapsed time
    now[0] += 5.0
    coordinator.run_health_check(crit_cpu, bypass_cooldown=True)
    assert len(notifications) == 4
    assert coordinator.snapshot_ui_state().last_alert_throttled is False

    with pytest.raises(ValueError, match="non-negative"):
        coordinator.set_alert_cooldown(-1.0)


def test_system_tray_exposes_health_and_clipboard_transform_actions() -> None:
    _qapp()
    tray = AuraSystemTrayController(enable_global_hotkey=False)
    health_hits: list[str] = []
    transform_hits: list[str] = []
    tray.health_check_requested.connect(lambda: health_hits.append("health"))
    tray.clipboard_transform_requested.connect(transform_hits.append)

    try:
        top_texts = [act.text() for act in tray.context_menu.actions() if not act.isSeparator()]
        assert "Check System Health" in top_texts
        assert tray.clipboard_menu.title() == "Clipboard Quick Transform"
        assert set(tray.clipboard_transform_actions) == {
            "format_json",
            "extract_emails",
            "extract_urls",
            "summarize",
            "translate",
        }

        tray.health_check_action.trigger()
        tray.clipboard_transform_actions["format_json"].trigger()
        tray.clipboard_transform_actions["extract_urls"].trigger()

        assert health_hits == ["health"]
        assert transform_hits == ["format_json", "extract_urls"]
    finally:
        tray.cleanup()


def test_main_window_wires_health_alerts_and_clipboard_transforms(tmp_path: Path) -> None:
    app_qt = _qapp()
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.section5_tray"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge, enable_tray=False)

    alert_calls: list[tuple[str, str, bool]] = []
    orig_notify = window.system_tray.notify_health_alert
    window.system_tray.notify_health_alert = (  # type: ignore[method-assign]
        lambda title, msg, *, critical=False: (
            alert_calls.append((title, msg, critical)),
            orig_notify(title, msg, critical=critical),
        )[1]
    )

    try:
        # Testing environment keeps background polling stopped unless explicitly enabled
        assert window.is_health_polling_active is False

        # 1. Proactive health alert triggers tray notification + status bar update
        snap = SystemMetricsSnapshot(
            cpu_percent=91.0,
            ram_percent=88.0,
            disk_used_percent=70.0,
            disk_free_gb=60.0,
            battery_percent=15.0,
            power_plugged=False,
        )
        report = window.run_system_health_check(snap)
        assert len(report.alerts) == 3
        assert len(alert_calls) == 1
        assert alert_calls[0][0] == "AURA System Health Alert"
        assert alert_calls[0][2] is False
        assert window.automation_coordinator.snapshot_ui_state().active_alert_count == 3

        # 2. Tray clipboard quick transform formats JSON and syncs Qt clipboard
        clipboard = app_qt.clipboard()
        assert clipboard is not None
        clipboard.setText('{"z":1,"a":2}')
        window.system_tray.clipboard_transform_actions["format_json"].trigger()
        formatted = clipboard.text()
        assert '"a": 2' in formatted
        assert window.automation_coordinator.snapshot_ui_state().last_transform_mode == (
            ClipboardTransformMode.FORMAT_JSON
        )

        # 3. Direct URL extraction via MainWindow helper
        urls = window.trigger_clipboard_transform(
            ClipboardTransformMode.EXTRACT_URLS,
            text="Check https://example.com/aura and http://localhost:8000",
            write_to_clipboard=False,
        )
        assert "https://example.com/aura" in urls
        assert "http://localhost:8000" in urls

        # 4. Invalid JSON via tray action degrades safely without raising
        clipboard.setText("not-valid-json")
        window.system_tray.clipboard_transform_actions["format_json"].trigger()
        status_bar = window.statusBar()
        assert status_bar is not None
        assert "Clipboard transform skipped" in status_bar.currentMessage()
    finally:
        window.close()
        bridge.stop()


def test_main_window_background_health_qtimer_polls_throttles_and_stops_on_close(
    tmp_path: Path,
) -> None:
    app_qt = _qapp()
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.section5_poll_timer"))
    bridge = AsyncBackendBridge(app)
    bridge.start()

    window = MainWindow(
        bridge,
        enable_tray=False,
        health_poll_interval_ms=25,
        health_alert_cooldown_seconds=300.0,
        enable_health_polling=True,
    )

    clock_now = [10.0]
    tick_count = [0]
    alert_calls: list[tuple[str, str, bool]] = []
    current_snap = [
        SystemMetricsSnapshot(
            cpu_percent=91.0,
            ram_percent=50.0,
            disk_used_percent=60.0,
            disk_free_gb=80.0,
        )
    ]

    def _fake_snapshot(_disk_path: str | Path) -> SystemMetricsSnapshot:
        tick_count[0] += 1
        return current_snap[0]

    window.automation_coordinator.set_clock(lambda: clock_now[0])
    window.automation_coordinator.set_snapshot_provider(_fake_snapshot)
    orig_notify = window.system_tray.notify_health_alert
    window.system_tray.notify_health_alert = (  # type: ignore[method-assign]
        lambda title, msg, *, critical=False: (
            alert_calls.append((title, msg, critical)),
            orig_notify(title, msg, critical=critical),
        )[1]
    )

    try:
        assert window.is_health_polling_active is True
        assert window.health_poll_timer.interval() == 25

        # Wait for at least 3 real QTimer ticks: 1st alerts, 2nd+ throttled within 300s cooldown
        assert _pump_until(app_qt, lambda: tick_count[0] >= 3, timeout_seconds=2.0)
        assert len(alert_calls) == 1
        assert alert_calls[0][2] is False
        assert window.automation_coordinator.snapshot_ui_state().last_alert_throttled is True

        # Escalate to CRITICAL CPU -> next tick bypasses cooldown and notifies immediately
        current_snap[0] = SystemMetricsSnapshot(
            cpu_percent=97.0,
            ram_percent=50.0,
            disk_used_percent=60.0,
            disk_free_gb=80.0,
        )
        ticks_before_crit = tick_count[0]
        assert _pump_until(app_qt, lambda: tick_count[0] >= ticks_before_crit + 1)
        assert len(alert_calls) == 2
        assert alert_calls[-1][2] is True

        # Dynamic interval reconfiguration and stop via 0 ms
        window.set_health_poll_interval(40)
        assert window.health_poll_timer.interval() == 40
        assert window.is_health_polling_active is True
        window.set_health_poll_interval(0)
        assert window.is_health_polling_active is False

        # Restart polling, advance clock past cooldown, verify re-alert
        clock_now[0] += 305.0
        window.start_health_polling(20)
        assert window.is_health_polling_active is True
        ticks_before_resume = tick_count[0]
        assert _pump_until(app_qt, lambda: tick_count[0] >= ticks_before_resume + 1)
        assert len(alert_calls) == 3

        # Clean shutdown via closeEvent must stop QTimer
        window.close()
        assert window.is_health_polling_active is False
        ticks_after_close = tick_count[0]
        time.sleep(0.08)
        app_qt.processEvents()
        assert tick_count[0] == ticks_after_close
    finally:
        window.stop_health_polling()
        window.close()
        bridge.stop()


def test_desktop_preferences_persists_health_settings_and_loads_legacy_json(
    tmp_path: Path,
) -> None:
    prefs_file = tmp_path / DESKTOP_PREFERENCES_FILENAME

    # 1. Backward compatibility with legacy JSON missing health keys
    prefs_file.write_text(
        '{"theme_mode": "light", "default_workspace_mode": "agent", '
        '"notifications_enabled": false, "minimize_to_tray": true}\n',
        encoding="utf-8",
    )
    legacy = load_desktop_preferences(prefs_file)
    assert legacy is not None
    assert legacy.health_poll_interval_seconds == 60.0
    assert legacy.health_alert_cooldown_seconds == 300.0

    # 2. Atomic round-trip save/load of custom health values
    custom = DesktopPreferences(
        default_workspace_mode="agent",
        notifications_enabled=True,
        minimize_to_tray=False,
        health_poll_interval_seconds=45.5,
        health_alert_cooldown_seconds=180.0,
    )
    save_desktop_preferences(prefs_file, custom)
    reloaded = load_desktop_preferences(prefs_file)
    assert reloaded == custom


def test_settings_page_health_polling_controls_apply_and_persist_across_restart(
    tmp_path: Path,
) -> None:
    app_qt = _qapp()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        health_poll_interval_seconds=90.0,
        health_alert_cooldown_seconds=240.0,
    )
    app1 = Application(settings, logging.getLogger("test.aura.ui.section5_settings_1"))
    bridge1 = AsyncBackendBridge(app1)
    bridge1.start()
    window1 = MainWindow(bridge1, enable_tray=False, enable_health_polling=True)

    try:
        init_handle = window1.initialize_state()
        assert _pump_until(app_qt, lambda: init_handle.is_done, timeout_seconds=5.0)

        # SettingsPage initializes from Settings defaults
        assert window1.settings_page.health_poll_interval_seconds == pytest.approx(90.0)
        assert window1.settings_page.health_alert_cooldown_seconds == pytest.approx(240.0)
        assert window1.health_poll_interval_ms == 90_000
        assert window1.automation_coordinator.alert_cooldown_seconds == pytest.approx(240.0)
        assert window1.is_health_polling_active is True

        # Disable polling (0 s) and adjust cooldown via SettingsPage controls
        window1.settings_page.set_health_poll_interval_seconds(0.0)
        window1.settings_page.set_health_alert_cooldown_seconds(120.0)
        applied_off = window1.settings_page.apply_preferences()
        assert applied_off.health_poll_interval_seconds == pytest.approx(0.0)
        assert applied_off.health_alert_cooldown_seconds == pytest.approx(120.0)
        assert window1.is_health_polling_active is False
        assert window1.automation_coordinator.alert_cooldown_seconds == pytest.approx(120.0)

        # Re-enable polling with a new interval (15.0 s) and verify timer restarts + persists
        window1.settings_page.set_health_poll_interval_seconds(15.0)
        window1.settings_page.set_health_alert_cooldown_seconds(45.0)
        window1.settings_page.apply_preferences()
        assert window1.is_health_polling_active is True
        assert window1.health_poll_timer.interval() == 15_000
        assert window1.automation_coordinator.alert_cooldown_seconds == pytest.approx(45.0)

        persisted = load_desktop_preferences(tmp_path / DESKTOP_PREFERENCES_FILENAME)
        assert persisted is not None
        assert persisted.health_poll_interval_seconds == pytest.approx(15.0)
        assert persisted.health_alert_cooldown_seconds == pytest.approx(45.0)
    finally:
        window1.close()
        bridge1.stop()

    # Restart window and confirm persisted health settings hydrate automatically
    app2 = Application(settings, logging.getLogger("test.aura.ui.section5_settings_2"))
    bridge2 = AsyncBackendBridge(app2)
    bridge2.start()
    window2 = MainWindow(bridge2, enable_tray=False, enable_health_polling=True)
    try:
        init_handle2 = window2.initialize_state()
        assert _pump_until(app_qt, lambda: init_handle2.is_done, timeout_seconds=5.0)
        assert window2.settings_page.health_poll_interval_seconds == pytest.approx(15.0)
        assert window2.settings_page.health_alert_cooldown_seconds == pytest.approx(45.0)
        assert window2.health_poll_timer.interval() == 15_000
        assert window2.automation_coordinator.alert_cooldown_seconds == pytest.approx(45.0)
        assert window2.is_health_polling_active is True
    finally:
        window2.close()
        bridge2.stop()
