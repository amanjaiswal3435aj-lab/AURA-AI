"""Automation dashboard displaying registered tools, policy, approved roots, and quick runs."""

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.agent.policy import ExecutionLimits
from aura.tools.contracts import ToolMetadata


class AutomationDashboardView(QWidget):
    """Inspect registered tools, policy posture, approved folders, and launch tasks."""

    refresh_requested = Signal()
    run_task_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Automation & Tools Dashboard")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self._refresh_button)
        layout.addLayout(header)

        self._limits_label = QLabel("Execution limits: —")
        self._limits_label.setProperty("role", "muted")
        layout.addWidget(self._limits_label)

        self._tools_table = QTableWidget(0, 6)
        self._tools_table.setHorizontalHeaderLabels(
            ["Tool", "Category", "Risk", "Side Effects", "Policy Preview", "Description"]
        )
        self._tools_table.setAlternatingRowColors(True)
        self._tools_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._tools_table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._tools_table, 2)

        roots_label = QLabel("Approved Read-Only Directories")
        roots_label.setProperty("role", "muted")
        layout.addWidget(roots_label)

        self._roots_list = QListWidget()
        self._roots_list.setMaximumHeight(90)
        layout.addWidget(self._roots_list)

        launcher = QHBoxLayout()
        self._task_input = QLineEdit()
        self._task_input.setPlaceholderText(
            "Launch controlled agent task (e.g., Find my Python notes and summarize...)"
        )
        self._task_input.returnPressed.connect(self._emit_launch)
        launcher.addWidget(self._task_input, 1)

        self._run_button = QPushButton("Run Agent Task")
        self._run_button.setProperty("role", "primary")
        self._run_button.clicked.connect(self._emit_launch)
        launcher.addWidget(self._run_button)
        layout.addLayout(launcher)

    @property
    def tool_row_count(self) -> int:
        """Return number of registered tools displayed."""
        return self._tools_table.rowCount()

    @property
    def approved_directory_count(self) -> int:
        """Return number of configured approved directories displayed."""
        return self._roots_list.count()

    def _emit_launch(self) -> None:
        text = self._task_input.text().strip()
        if text:
            self._task_input.clear()
            self.run_task_requested.emit(text)

    def set_snapshot(
        self,
        *,
        tools: Sequence[tuple[ToolMetadata, str]],
        approved_directories: Sequence[Path],
        limits: ExecutionLimits,
    ) -> None:
        """Populate registered tools, policy decisions, approved roots, and limits."""
        self._limits_label.setText(
            f"Max steps: {limits.max_steps_per_task} | "
            f"Max tool calls: {limits.max_tool_calls_per_task} | "
            f"Max retries: {limits.max_retries_per_tool_call} | "
            f"Task timeout: {limits.max_task_duration_seconds:.0f}s"
        )

        self._tools_table.setRowCount(len(tools))
        for row, (meta, policy_label) in enumerate(tools):
            values = (
                meta.name,
                meta.category.value,
                meta.risk_level.value,
                "Yes" if meta.side_effects else "No",
                policy_label,
                meta.description,
            )
            for col, text in enumerate(values):
                self._tools_table.setItem(row, col, QTableWidgetItem(text))

        self._roots_list.clear()
        for root in approved_directories:
            self._roots_list.addItem(str(root))
