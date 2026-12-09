"""Interactive Phase 15 Proactive Personal Assistant dashboard widget."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.proactive.contracts import (
    NotificationStatus,
    ProactiveNotificationRecord,
    ProactiveTaskKind,
    ProactiveTaskRecord,
    ProactiveTaskStatus,
    ScheduleKind,
    SchedulerStatusSnapshot,
)


def _format_schedule(task: ProactiveTaskRecord) -> str:
    spec = task.schedule
    if spec.kind is ScheduleKind.ONCE:
        return f"once ({spec.timezone})"
    if spec.kind is ScheduleKind.INTERVAL:
        return f"every {spec.interval_seconds}s ({spec.timezone})"
    if spec.kind is ScheduleKind.DAILY:
        return f"daily {spec.time_of_day} ({spec.timezone})"
    if spec.kind is ScheduleKind.WEEKLY:
        days = ",".join(str(d) for d in spec.weekdays)
        return f"weekly [{days}] {spec.time_of_day} ({spec.timezone})"
    return f"monthly d{spec.day_of_month} {spec.time_of_day} ({spec.timezone})"


class ProactiveDashboardView(QWidget):
    """Desktop dashboard for scheduled tasks, pause/resume/cancel controls, and notifications."""

    refresh_requested = Signal()
    scheduler_pause_requested = Signal()
    scheduler_resume_requested = Signal()
    tick_requested = Signal()
    schedule_task_requested = Signal(dict)
    task_action_requested = Signal(str, str)
    notification_action_requested = Signal(str, str, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tasks: tuple[ProactiveTaskRecord, ...] = ()
        self._notifications: tuple[ProactiveNotificationRecord, ...] = ()
        self._snapshot: SchedulerStatusSnapshot | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Proactive Personal Assistant")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._status_label = QLabel("Scheduler: initializing...")
        self._status_label.setProperty("role", "muted")
        header.addWidget(self._status_label)

        self._pause_sched_btn = QPushButton("Pause Scheduler")
        self._pause_sched_btn.clicked.connect(self.scheduler_pause_requested.emit)
        header.addWidget(self._pause_sched_btn)

        self._resume_sched_btn = QPushButton("Resume Scheduler")
        self._resume_sched_btn.setEnabled(False)
        self._resume_sched_btn.clicked.connect(self.scheduler_resume_requested.emit)
        header.addWidget(self._resume_sched_btn)

        self._tick_btn = QPushButton("Run Due Now")
        self._tick_btn.clicked.connect(self.tick_requested.emit)
        header.addWidget(self._tick_btn)

        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self._refresh_btn)
        root.addLayout(header)

        create_row = QHBoxLayout()
        self._title_input = QLineEdit()
        self._title_input.setPlaceholderText("New reminder or task title...")
        create_row.addWidget(self._title_input, 3)

        self._kind_combo = QComboBox()
        for kind in ProactiveTaskKind:
            self._kind_combo.addItem(kind.value)
        create_row.addWidget(self._kind_combo, 2)

        self._schedule_kind_combo = QComboBox()
        self._schedule_kind_combo.addItems(["once", "interval", "daily"])
        create_row.addWidget(self._schedule_kind_combo, 1)

        self._schedule_value_input = QLineEdit("15")
        self._schedule_value_input.setPlaceholderText("mins (once/interval) or HH:MM")
        self._schedule_value_input.setToolTip(
            "Minutes from now (once), repeat interval in minutes (interval), or HH:MM (daily)."
        )
        create_row.addWidget(self._schedule_value_input, 1)

        self._timezone_input = QLineEdit("UTC")
        self._timezone_input.setPlaceholderText("IANA timezone (e.g. Asia/Kolkata)")
        create_row.addWidget(self._timezone_input, 1)

        self._add_task_btn = QPushButton("Schedule Task")
        self._add_task_btn.clicked.connect(self._on_add_task_clicked)
        create_row.addWidget(self._add_task_btn)
        root.addLayout(create_row)

        splitter = QSplitter(Qt.Orientation.Vertical)

        tasks_panel = QWidget()
        tasks_layout = QVBoxLayout(tasks_panel)
        tasks_layout.setContentsMargins(0, 0, 0, 0)
        tasks_layout.setSpacing(6)

        tasks_bar = QHBoxLayout()
        tasks_hdr = QLabel("Scheduled Tasks")
        tasks_hdr.setProperty("role", "section")
        tasks_bar.addWidget(tasks_hdr)
        tasks_bar.addStretch(1)

        self._pause_task_btn = QPushButton("Pause Task")
        self._pause_task_btn.setEnabled(False)
        self._pause_task_btn.clicked.connect(lambda: self._emit_task_action("pause_task"))
        tasks_bar.addWidget(self._pause_task_btn)

        self._resume_task_btn = QPushButton("Resume Task")
        self._resume_task_btn.setEnabled(False)
        self._resume_task_btn.clicked.connect(lambda: self._emit_task_action("resume_task"))
        tasks_bar.addWidget(self._resume_task_btn)

        self._approve_task_btn = QPushButton("Approve Task")
        self._approve_task_btn.setEnabled(False)
        self._approve_task_btn.clicked.connect(lambda: self._emit_task_action("approve_task"))
        tasks_bar.addWidget(self._approve_task_btn)

        self._cancel_task_btn = QPushButton("Cancel Task")
        self._cancel_task_btn.setEnabled(False)
        self._cancel_task_btn.clicked.connect(lambda: self._emit_task_action("cancel_task"))
        tasks_bar.addWidget(self._cancel_task_btn)
        tasks_layout.addLayout(tasks_bar)

        self._tasks_table = QTableWidget(0, 7)
        self._tasks_table.setHorizontalHeaderLabels(
            ["Title", "Kind", "Status", "Schedule", "Next Run (UTC)", "Runs", "Approval"]
        )
        self._tasks_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tasks_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tasks_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tasks_table.verticalHeader().setVisible(False)
        self._tasks_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self._tasks_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )
        self._tasks_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.ResizeToContents
        )
        self._tasks_table.itemSelectionChanged.connect(self._update_task_button_states)
        tasks_layout.addWidget(self._tasks_table, 1)
        splitter.addWidget(tasks_panel)

        notifs_panel = QWidget()
        notifs_layout = QVBoxLayout(notifs_panel)
        notifs_layout.setContentsMargins(0, 0, 0, 0)
        notifs_layout.setSpacing(6)

        notifs_bar = QHBoxLayout()
        notifs_hdr = QLabel("Notifications")
        notifs_hdr.setProperty("role", "section")
        notifs_bar.addWidget(notifs_hdr)

        self._notif_filter_combo = QComboBox()
        self._notif_filter_combo.addItem("all")
        for st in NotificationStatus:
            self._notif_filter_combo.addItem(st.value)
        self._notif_filter_combo.currentTextChanged.connect(self._rebuild_notifications_table)
        notifs_bar.addWidget(self._notif_filter_combo)
        notifs_bar.addStretch(1)

        self._mark_read_btn = QPushButton("Mark Read")
        self._mark_read_btn.setEnabled(False)
        self._mark_read_btn.clicked.connect(lambda: self._emit_notif_action("read", 0))
        notifs_bar.addWidget(self._mark_read_btn)

        self._ack_notif_btn = QPushButton("Acknowledge")
        self._ack_notif_btn.setEnabled(False)
        self._ack_notif_btn.clicked.connect(lambda: self._emit_notif_action("acknowledge", 0))
        notifs_bar.addWidget(self._ack_notif_btn)

        self._snooze_notif_btn = QPushButton("Snooze 15m")
        self._snooze_notif_btn.setEnabled(False)
        self._snooze_notif_btn.clicked.connect(lambda: self._emit_notif_action("snooze", 15))
        notifs_bar.addWidget(self._snooze_notif_btn)

        self._dismiss_notif_btn = QPushButton("Dismiss")
        self._dismiss_notif_btn.setEnabled(False)
        self._dismiss_notif_btn.clicked.connect(lambda: self._emit_notif_action("dismiss", 0))
        notifs_bar.addWidget(self._dismiss_notif_btn)
        notifs_layout.addLayout(notifs_bar)

        self._notifs_table = QTableWidget(0, 6)
        self._notifs_table.setHorizontalHeaderLabels(
            ["Severity", "Kind", "Status", "Title", "Message", "Created (UTC)"]
        )
        self._notifs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._notifs_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._notifs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._notifs_table.verticalHeader().setVisible(False)
        self._notifs_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )
        self._notifs_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.Stretch
        )
        self._notifs_table.itemSelectionChanged.connect(self._update_notif_button_states)
        notifs_layout.addWidget(self._notifs_table, 1)
        splitter.addWidget(notifs_panel)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

    @property
    def task_row_count(self) -> int:
        """Return number of displayed scheduled task rows."""
        return self._tasks_table.rowCount()

    @property
    def notification_row_count(self) -> int:
        """Return number of displayed notification rows."""
        return self._notifs_table.rowCount()

    @property
    def status_text(self) -> str:
        """Return current scheduler status summary label text."""
        return self._status_label.text()

    @property
    def selected_task_id(self) -> str | None:
        """Return currently selected task_id, or None."""
        row = self._tasks_table.currentRow()
        if row < 0:
            return None
        item = self._tasks_table.item(row, 0)
        if item is None:
            return None
        val = item.data(int(Qt.ItemDataRole.UserRole))
        return str(val) if val else None

    @property
    def selected_notification_id(self) -> str | None:
        """Return currently selected notification_id, or None."""
        row = self._notifs_table.currentRow()
        if row < 0:
            return None
        item = self._notifs_table.item(row, 0)
        if item is None:
            return None
        val = item.data(int(Qt.ItemDataRole.UserRole))
        return str(val) if val else None

    def set_default_timezone(self, tz_name: str) -> None:
        """Set default timezone shown in the quick-create task bar."""
        cleaned = tz_name.strip()
        if cleaned:
            self._timezone_input.setText(cleaned)

    def set_snapshot(
        self,
        snapshot: SchedulerStatusSnapshot,
        tasks: Sequence[ProactiveTaskRecord],
        notifications: Sequence[ProactiveNotificationRecord],
    ) -> None:
        """Update scheduler header, tasks table, and notifications table."""
        prev_task_id = self.selected_task_id
        prev_notif_id = self.selected_notification_id

        self._snapshot = snapshot
        self._tasks = tuple(tasks)
        self._notifications = tuple(notifications)

        state_word = "Paused" if snapshot.paused else ("Running" if snapshot.running else "Stopped")
        self._status_label.setText(
            f"Scheduler: {state_word} | "
            f"{snapshot.scheduled_count} scheduled, "
            f"{snapshot.paused_count} paused, "
            f"{snapshot.awaiting_approval_count} awaiting approval, "
            f"{snapshot.unread_notification_count} unread"
        )
        self._pause_sched_btn.setEnabled(not snapshot.paused)
        self._resume_sched_btn.setEnabled(snapshot.paused)

        self._rebuild_tasks_table(select_id=prev_task_id)
        self._rebuild_notifications_table(select_id=prev_notif_id)

    def _rebuild_tasks_table(self, *, select_id: str | None = None) -> None:
        self._tasks_table.setRowCount(0)
        selected_row = -1
        for row_idx, task in enumerate(self._tasks):
            self._tasks_table.insertRow(row_idx)
            title_item = QTableWidgetItem(task.title)
            title_item.setData(int(Qt.ItemDataRole.UserRole), task.task_id)
            next_run = (
                task.next_run_at.strftime("%Y-%m-%d %H:%M:%S")
                if task.next_run_at is not None
                else "-"
            )
            approval_text = (
                "Approved"
                if task.approved
                else ("Required" if task.requires_approval else "Not needed")
            )
            values = (
                task.task_kind.value,
                task.status.value,
                _format_schedule(task),
                next_run,
                str(task.run_count),
                approval_text,
            )
            self._tasks_table.setItem(row_idx, 0, title_item)
            for col_idx, text_val in enumerate(values, start=1):
                self._tasks_table.setItem(row_idx, col_idx, QTableWidgetItem(text_val))
            if select_id and task.task_id == select_id:
                selected_row = row_idx

        if selected_row >= 0:
            self._tasks_table.selectRow(selected_row)
        self._update_task_button_states()

    def _rebuild_notifications_table(
        self,
        _filter_text: str | None = None,
        *,
        select_id: str | None = None,
    ) -> None:
        active_filter = self._notif_filter_combo.currentText().strip().lower()
        self._notifs_table.setRowCount(0)
        selected_row = -1
        row_idx = 0
        for notif in self._notifications:
            if active_filter != "all" and notif.status.value != active_filter:
                continue
            self._notifs_table.insertRow(row_idx)
            sev_item = QTableWidgetItem(notif.severity.value)
            sev_item.setData(int(Qt.ItemDataRole.UserRole), notif.notification_id)
            created_str = notif.created_at.strftime("%Y-%m-%d %H:%M:%S")
            values = (
                notif.kind.value,
                notif.status.value,
                notif.title,
                notif.body,
                created_str,
            )
            self._notifs_table.setItem(row_idx, 0, sev_item)
            for col_idx, text_val in enumerate(values, start=1):
                self._notifs_table.setItem(row_idx, col_idx, QTableWidgetItem(text_val))
            if select_id and notif.notification_id == select_id:
                selected_row = row_idx
            row_idx += 1

        if selected_row >= 0:
            self._notifs_table.selectRow(selected_row)
        self._update_notif_button_states()

    def _selected_task_record(self) -> ProactiveTaskRecord | None:
        tid = self.selected_task_id
        if tid is None:
            return None
        for task in self._tasks:
            if task.task_id == tid:
                return task
        return None

    def _update_task_button_states(self) -> None:
        task = self._selected_task_record()
        if task is None:
            self._pause_task_btn.setEnabled(False)
            self._resume_task_btn.setEnabled(False)
            self._approve_task_btn.setEnabled(False)
            self._cancel_task_btn.setEnabled(False)
            return

        terminal = task.status in (
            ProactiveTaskStatus.COMPLETED,
            ProactiveTaskStatus.CANCELLED,
        )
        self._pause_task_btn.setEnabled(
            not terminal and task.status is not ProactiveTaskStatus.PAUSED
        )
        self._resume_task_btn.setEnabled(task.status is ProactiveTaskStatus.PAUSED)
        self._approve_task_btn.setEnabled(
            not terminal and (task.requires_approval and not task.approved)
        )
        self._cancel_task_btn.setEnabled(not terminal)

    def _update_notif_button_states(self) -> None:
        has_sel = self.selected_notification_id is not None
        self._mark_read_btn.setEnabled(has_sel)
        self._ack_notif_btn.setEnabled(has_sel)
        self._snooze_notif_btn.setEnabled(has_sel)
        self._dismiss_notif_btn.setEnabled(has_sel)

    def _on_add_task_clicked(self) -> None:
        title = self._title_input.text().strip()
        if not title:
            return
        payload = {
            "title": title,
            "task_kind": self._kind_combo.currentText().strip(),
            "schedule_kind": self._schedule_kind_combo.currentText().strip(),
            "schedule_value": self._schedule_value_input.text().strip(),
            "timezone": self._timezone_input.text().strip() or "UTC",
        }
        self._title_input.clear()
        self.schedule_task_requested.emit(payload)

    def _emit_task_action(self, operation: str) -> None:
        tid = self.selected_task_id
        if tid:
            self.task_action_requested.emit(tid, operation)

    def _emit_notif_action(self, operation: str, snooze_minutes: int) -> None:
        nid = self.selected_notification_id
        if nid:
            self.notification_action_requested.emit(nid, operation, snooze_minutes)