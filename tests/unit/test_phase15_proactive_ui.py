"""PySide6 UI tests for Phase 15 Proactive Personal Assistant dashboard tab."""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.proactive import (
    NotificationKind,
    NotificationSeverity,
    NotificationStatus,
    ProactiveTaskKind,
    ProactiveTaskStatus,
    ScheduleKind,
    ScheduleSpec,
)
from aura.tools.contracts import ToolRiskLevel
from aura.ui.bridge import AsyncBackendBridge
from aura.ui.main_window import MainWindow
from aura.ui.widgets.proactive_view import ProactiveDashboardView


def _qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    inst = QApplication.instance()
    if isinstance(inst, QApplication):
        return inst
    return QApplication([])


def test_proactive_dashboard_tab_end_to_end(tmp_path: Path) -> None:
    app_qt = _qapp()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
        proactive_default_timezone="Asia/Kolkata",
    )
    app = Application(settings, logging.getLogger("test.aura.phase15.ui"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:

        def _wait_until(predicate, timeout_s: float = 5.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                app_qt.processEvents()
                if predicate():
                    return
                time.sleep(0.02)
            raise AssertionError("Timed out waiting for MainWindow ProactiveDashboardView update.")

        _wait_until(lambda: bridge.is_running)
        assert isinstance(window.proactive_view, ProactiveDashboardView)

        t0 = datetime.now(UTC)

        async def _seed(_emit) -> tuple[str, str]:
            svc = app.proactive_service
            task = await svc.schedule_task(
                title="Nightly project backup",
                task_kind=ProactiveTaskKind.SCHEDULED_WORKFLOW,
                schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0 - timedelta(minutes=1)),
                payload={"workflow_id": "wf_backup"},
                permission_scope=ToolRiskLevel.LOCAL_WRITE,
                now=t0 - timedelta(minutes=2),
            )
            await svc.tick(now=t0)
            ntf = await svc.notifications.notify(
                kind=NotificationKind.REMINDER,
                title="Standup reminder",
                body="Daily sync in 10 minutes.",
                severity=NotificationSeverity.INFO,
                now=t0,
            )
            return task.task_id, ntf.notification_id

        seed_handle = bridge.submit(_seed)
        _wait_until(lambda: seed_handle.is_done)

        window.select_page("proactive")
        _wait_until(
            lambda: (
                window.proactive_view.task_row_count == 1
                and window.proactive_view.notification_row_count >= 2
            )
        )
        assert "1 awaiting approval" in window.proactive_view.status_text

        window.proactive_view._pause_sched_btn.click()
        _wait_until(lambda: "Scheduler: Paused" in window.proactive_view.status_text)
        assert window.proactive_view._resume_sched_btn.isEnabled() is True

        window.proactive_view._resume_sched_btn.click()
        _wait_until(lambda: "Scheduler: Running" in window.proactive_view.status_text)

        window.proactive_view._title_input.setText("Review AVL rotations")
        window.proactive_view._kind_combo.setCurrentText(
            ProactiveTaskKind.ONE_TIME_REMINDER.value
        )
        window.proactive_view._schedule_kind_combo.setCurrentText("once")
        window.proactive_view._schedule_value_input.setText("20")
        window.proactive_view._timezone_input.setText("Asia/Kolkata")
        window.proactive_view._add_task_btn.click()
        _wait_until(lambda: window.proactive_view.task_row_count == 2)

        target_row = next(
            r
            for r in range(window.proactive_view._tasks_table.rowCount())
            if window.proactive_view._tasks_table.item(r, 0).text() == "Review AVL rotations"
        )
        window.proactive_view._tasks_table.selectRow(target_row)
        app_qt.processEvents()
        assert window.proactive_view._pause_task_btn.isEnabled() is True

        window.proactive_view._pause_task_btn.click()
        _wait_until(
            lambda: (
                window.proactive_view._tasks_table.item(
                    window.proactive_view._tasks_table.currentRow(), 2
                ).text()
                == ProactiveTaskStatus.PAUSED.value
            )
        )

        window.proactive_view._resume_task_btn.click()
        _wait_until(
            lambda: (
                window.proactive_view._tasks_table.item(
                    window.proactive_view._tasks_table.currentRow(), 2
                ).text()
                == ProactiveTaskStatus.SCHEDULED.value
            )
        )

        window.proactive_view._cancel_task_btn.click()
        _wait_until(
            lambda: (
                window.proactive_view._tasks_table.item(
                    window.proactive_view._tasks_table.currentRow(), 2
                ).text()
                == ProactiveTaskStatus.CANCELLED.value
            )
        )

        backup_row = next(
            r
            for r in range(window.proactive_view._tasks_table.rowCount())
            if window.proactive_view._tasks_table.item(r, 0).text() == "Nightly project backup"
        )
        window.proactive_view._tasks_table.selectRow(backup_row)
        app_qt.processEvents()
        assert window.proactive_view._approve_task_btn.isEnabled() is True
        window.proactive_view._approve_task_btn.click()
        _wait_until(lambda: "0 awaiting approval" in window.proactive_view.status_text)

        window.proactive_view._notifs_table.selectRow(0)
        app_qt.processEvents()
        assert window.proactive_view._ack_notif_btn.isEnabled() is True
        window.proactive_view._ack_notif_btn.click()
        _wait_until(
            lambda: (
                window.proactive_view._notifs_table.item(0, 2).text()
                == NotificationStatus.ACKNOWLEDGED.value
            )
        )
    finally:
        window.close()
        window.deleteLater()
        app_qt.processEvents()
        bridge.stop()