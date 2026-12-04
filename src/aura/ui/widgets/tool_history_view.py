"""Filterable SQLite AuditRepository viewer for tool execution history."""

import json
from collections.abc import Sequence

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.agent.audit import AuditRecord
from aura.tools.contracts import ToolExecutionStatus


class ToolHistoryView(QWidget):
    """Display persisted redacted AuditRecord entries with tool and status filtering."""

    refresh_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._records: tuple[AuditRecord, ...] = ()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Tool Execution History")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._count_label = QLabel("0 records")
        self._count_label.setProperty("role", "muted")
        header.addWidget(self._count_label)
        layout.addLayout(header)

        filters = QHBoxLayout()
        self._tool_filter = QLineEdit()
        self._tool_filter.setPlaceholderText("Filter by tool name...")
        self._tool_filter.returnPressed.connect(self.emit_refresh)
        filters.addWidget(self._tool_filter, 1)

        self._status_combo = QComboBox()
        self._status_combo.addItem("All statuses", None)
        for status in ToolExecutionStatus:
            self._status_combo.addItem(status.value, status)
        self._status_combo.currentIndexChanged.connect(lambda _idx: self.emit_refresh())
        filters.addWidget(self._status_combo)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.emit_refresh)
        filters.addWidget(self._refresh_button)
        layout.addLayout(filters)

        self._table = QTableWidget(0, 8)
        self._table.setHorizontalHeaderLabels(
            [
                "Timestamp",
                "Tool",
                "Risk",
                "Policy",
                "Approval",
                "Status",
                "Duration",
                "Arguments / Outcome",
            ]
        )
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.horizontalHeader().setSectionResizeMode(
            7, QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._table, 1)

    @property
    def record_count(self) -> int:
        """Return number of audit rows displayed."""
        return self._table.rowCount()

    def emit_refresh(self) -> None:
        """Request filtered audit reload from the backend bridge."""
        tool_name = self._tool_filter.text().strip()
        status = self._status_combo.currentData()
        self.refresh_requested.emit(tool_name, status)

    def set_records(self, records: Sequence[AuditRecord]) -> None:
        """Render audit records into the table."""
        self._records = tuple(records)
        self._table.setRowCount(len(self._records))
        for row, rec in enumerate(self._records):
            args_preview = json.dumps(rec.arguments, sort_keys=True)
            outcome = rec.error or rec.summary or ""
            detail = f"{args_preview} — {outcome}".strip(" —")
            values = (
                rec.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                rec.tool_name,
                rec.risk_level.value,
                rec.policy_decision.value,
                rec.approval_status.value,
                rec.execution_status.value,
                f"{rec.duration_ms} ms",
                detail,
            )
            for col, text in enumerate(values):
                self._table.setItem(row, col, QTableWidgetItem(text))

        count = len(self._records)
        suffix = "record" if count == 1 else "records"
        self._count_label.setText(f"{count} {suffix}")
