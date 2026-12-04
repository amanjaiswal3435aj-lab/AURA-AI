"""Live agent task progress, step breakdown, source citations, and gap viewer."""

from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QProgressBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.agent.engine import AgentExecutionResult, AgentProgressEvent


class TaskProgressView(QWidget):
    """Display real-time AgentProgressEvent updates and finalized step details."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_result: AgentExecutionResult | None = None
        self._events_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Task Progress")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._status_label = QLabel("Idle")
        self._status_label.setProperty("role", "muted")
        header.addWidget(self._status_label)
        layout.addLayout(header)

        self._objective_label = QLabel("No active agent task.")
        self._objective_label.setProperty("role", "muted")
        layout.addWidget(self._objective_label)

        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        layout.addWidget(self._progress_bar)

        self._step_table = QTableWidget(0, 5)
        self._step_table.setHorizontalHeaderLabels(
            ["Step ID", "Kind", "Status", "Description", "Details"]
        )
        self._step_table.setAlternatingRowColors(True)
        self._step_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._step_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch
        )
        self._step_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._step_table, 2)

        bottom_row = QHBoxLayout()

        sources_col = QVBoxLayout()
        sources_title = QLabel("Verified Sources")
        sources_title.setProperty("role", "muted")
        sources_col.addWidget(sources_title)
        self._sources_list = QListWidget()
        sources_col.addWidget(self._sources_list)
        bottom_row.addLayout(sources_col, 1)

        gaps_col = QVBoxLayout()
        gaps_title = QLabel("Gaps & Warnings")
        gaps_title.setProperty("role", "muted")
        gaps_col.addWidget(gaps_title)
        self._gaps_list = QListWidget()
        gaps_col.addWidget(self._gaps_list)
        bottom_row.addLayout(gaps_col, 1)

        layout.addLayout(bottom_row, 1)

    @property
    def step_row_count(self) -> int:
        """Return number of step rows currently displayed."""
        return self._step_table.rowCount()

    @property
    def progress_value(self) -> int:
        """Return current progress bar percentage."""
        return self._progress_bar.value()

    @property
    def last_result(self) -> AgentExecutionResult | None:
        """Return the last completed AgentExecutionResult rendered."""
        return self._last_result

    def update_progress(self, event: AgentProgressEvent) -> None:
        """Update live status bar and progress percentage from a progress event."""
        self._events_count += 1
        self._status_label.setText(
            f"Status: {event.status.value} | Tool calls: {event.tool_calls_used}"
        )
        self._objective_label.setText(event.message)
        if event.total_steps > 0:
            pct = int((event.completed_steps / event.total_steps) * 100)
            self._progress_bar.setValue(max(0, min(100, pct)))
        else:
            self._progress_bar.setValue(10)

    def set_result(self, result: AgentExecutionResult) -> None:
        """Render full step-by-step execution records, sources, and gaps."""
        self._last_result = result
        self._status_label.setText(
            f"Status: {result.status.value} | Tool calls: {result.tool_calls_used} | "
            f"{result.duration_ms} ms"
        )
        self._objective_label.setText(result.goal.objective)
        self._progress_bar.setValue(100)

        self._step_table.setRowCount(len(result.steps))
        for row, step in enumerate(result.steps):
            detail = step.error or step.note or f"{len(step.tool_results)} tool call(s)"
            values = (
                step.step_id,
                step.kind.value,
                step.status.value,
                step.description,
                detail,
            )
            for col, text in enumerate(values):
                self._step_table.setItem(row, col, QTableWidgetItem(text))

        self._sources_list.clear()
        for src in result.sources:
            self._sources_list.addItem(src)

        self._gaps_list.clear()
        for gap in result.gaps:
            self._gaps_list.addItem(gap)
