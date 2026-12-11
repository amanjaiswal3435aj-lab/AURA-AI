"""Interactive Phase 12C workflow planner, approval, progress, and checkpoint view."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.workflows.contracts import (
    WorkflowCheckpoint,
    WorkflowDefinition,
    WorkflowExecutionResult,
    WorkflowPlanPreview,
    WorkflowProgressEvent,
    WorkflowRunRecord,
)


class WorkflowView(QWidget):
    """UI widget for planning, previewing, approving, running, and resuming DAG workflows."""

    plan_requested = Signal(str, str)
    approve_and_run_requested = Signal(object)
    cancel_run_requested = Signal(str)
    resume_run_requested = Signal(str)
    refresh_runs_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._current_definition: WorkflowDefinition | None = None
        self._current_preview: WorkflowPlanPreview | None = None
        self._active_run_id: str | None = None
        self._last_result: WorkflowExecutionResult | None = None
        self._latest_checkpoint: WorkflowCheckpoint | None = None
        self._events_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Workflows & Checkpoints")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._run_status_label = QLabel("Idle")
        self._run_status_label.setProperty("role", "muted")
        header.addWidget(self._run_status_label)
        layout.addLayout(header)

        plan_row = QHBoxLayout()
        self._prompt_input = QLineEdit()
        self._prompt_input.setPlaceholderText(
            "Describe a multi-step workflow (e.g., Python expense-tracking project)..."
        )
        plan_row.addWidget(self._prompt_input, 3)

        self._template_combo = QComboBox()
        self._template_combo.addItem("auto_plan")
        self._template_combo.addItem("python_project_scaffold")
        self._template_combo.addItem("workspace_audit")
        plan_row.addWidget(self._template_combo, 1)

        self._plan_button = QPushButton("Plan & Preview")
        self._plan_button.clicked.connect(self._on_plan_clicked)
        plan_row.addWidget(self._plan_button)

        self._approve_run_button = QPushButton("Approve & Run")
        self._approve_run_button.setEnabled(False)
        self._approve_run_button.clicked.connect(self._on_approve_run_clicked)
        plan_row.addWidget(self._approve_run_button)
        layout.addLayout(plan_row)

        control_row = QHBoxLayout()
        self._cancel_button = QPushButton("Cancel Run")
        self._cancel_button.setEnabled(False)
        self._cancel_button.clicked.connect(self._on_cancel_clicked)
        control_row.addWidget(self._cancel_button)

        self._resume_button = QPushButton("Resume Checkpoint")
        self._resume_button.setEnabled(False)
        self._resume_button.clicked.connect(self._on_resume_clicked)
        control_row.addWidget(self._resume_button)

        self._refresh_button = QPushButton("Refresh Runs")
        self._refresh_button.clicked.connect(self.refresh_runs_requested.emit)
        control_row.addWidget(self._refresh_button)

        control_row.addStretch(1)
        self._checkpoint_label = QLabel("Checkpoint: none")
        self._checkpoint_label.setProperty("role", "muted")
        control_row.addWidget(self._checkpoint_label)
        layout.addLayout(control_row)

        self._summary_label = QLabel("No workflow planned or running.")
        self._summary_label.setProperty("role", "muted")
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        layout.addWidget(self._progress_bar)

        self._step_table = QTableWidget(0, 5)
        self._step_table.setHorizontalHeaderLabels(
            ["Step ID", "Tool / Policy", "Status", "Title", "Dependencies / Outcome"]
        )
        self._step_table.setAlternatingRowColors(True)
        self._step_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._step_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._step_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._step_table, 2)

        bottom_row = QHBoxLayout()

        runs_col = QVBoxLayout()
        runs_title = QLabel("Persisted Runs & Checkpoints")
        runs_title.setProperty("role", "muted")
        runs_col.addWidget(runs_title)
        self._runs_list = QListWidget()
        self._runs_list.currentItemChanged.connect(self._on_run_selected)
        runs_col.addWidget(self._runs_list)
        bottom_row.addLayout(runs_col, 1)

        notes_col = QVBoxLayout()
        notes_title = QLabel("Completed, Incomplete & Postconditions")
        notes_title.setProperty("role", "muted")
        notes_col.addWidget(notes_title)
        self._outcomes_list = QListWidget()
        notes_col.addWidget(self._outcomes_list)
        bottom_row.addLayout(notes_col, 1)

        layout.addLayout(bottom_row, 1)

    @property
    def current_definition(self) -> WorkflowDefinition | None:
        return self._current_definition

    @property
    def current_preview(self) -> WorkflowPlanPreview | None:
        return self._current_preview

    @property
    def active_run_id(self) -> str | None:
        return self._active_run_id

    @property
    def last_result(self) -> WorkflowExecutionResult | None:
        return self._last_result

    @property
    def progress_value(self) -> int:
        return self._progress_bar.value()

    @property
    def step_row_count(self) -> int:
        return self._step_table.rowCount()

    def _on_plan_clicked(self) -> None:
        text = self._prompt_input.text().strip()
        tpl = self._template_combo.currentText().strip()
        if not text and tpl != "auto_plan":
            text = f"Run {tpl} workflow"
        self.plan_requested.emit(text, tpl)

    def _on_approve_run_clicked(self) -> None:
        if self._current_definition is not None:
            self.approve_and_run_requested.emit(self._current_definition)

    def _on_cancel_clicked(self) -> None:
        if self._active_run_id:
            self.cancel_run_requested.emit(self._active_run_id)

    def _on_resume_clicked(self) -> None:
        run_id = self._selected_or_active_run_id()
        if run_id:
            self.resume_run_requested.emit(run_id)

    def _selected_or_active_run_id(self) -> str | None:
        item = self._runs_list.currentItem()
        if item is not None:
            rid = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(rid, str) and rid:
                return rid
        return self._active_run_id

    def _on_run_selected(self, current, _previous) -> None:
        if current is None:
            return
        rid = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(rid, str) and rid:
            self._resume_button.setEnabled(True)

    def set_plan_preview(
        self,
        definition: WorkflowDefinition,
        preview: WorkflowPlanPreview,
    ) -> None:
        """Populate plan steps, permission audit, and approval button state."""
        self._current_definition = definition
        self._current_preview = preview
        self._run_status_label.setText("Status: planned (awaiting approval)")
        self._summary_label.setText(preview.summary_text)
        self._progress_bar.setValue(0)
        self._approve_run_button.setEnabled(preview.executable)

        self._step_table.setRowCount(len(preview.ordered_steps))
        for row, sp in enumerate(preview.ordered_steps):
            deps = ", ".join(sp.depends_on) if sp.depends_on else "none"
            values = (
                sp.step_id,
                f"{sp.tool_name} [{sp.policy_decision.value}]",
                "planned",
                sp.title,
                f"deps: {deps} | {sp.policy_reason}",
            )
            for col, text in enumerate(values):
                self._step_table.setItem(row, col, QTableWidgetItem(text))

        self._outcomes_list.clear()
        self._outcomes_list.addItem(
            f"Steps: {preview.total_steps} total, {preview.mutating_step_count} mutating."
        )
        if preview.approval_required_steps:
            self._outcomes_list.addItem(
                f"Approval-gated steps: {', '.join(preview.approval_required_steps)}"
            )
        if preview.denied_steps:
            self._outcomes_list.addItem(f"Denied steps: {', '.join(preview.denied_steps)}")

    def update_progress(self, event: WorkflowProgressEvent) -> None:
        """Apply live WorkflowProgressEvent updates to status, progress bar, and cancel button."""
        self._events_count += 1
        self._active_run_id = event.run_id
        self._run_status_label.setText(f"Status: {event.status.value}")
        self._summary_label.setText(event.message)
        self._progress_bar.setValue(max(0, min(100, event.percent)))
        is_running = event.status.value == "running"
        self._cancel_button.setEnabled(is_running)

    def set_checkpoint(self, checkpoint: WorkflowCheckpoint | None) -> None:
        """Display latest verified checkpoint ID, step, and digest prefix."""
        self._latest_checkpoint = checkpoint
        if checkpoint is None:
            self._checkpoint_label.setText("Checkpoint: none")
            return
        digest_short = checkpoint.state_digest[:12]
        self._checkpoint_label.setText(
            f"Checkpoint: {checkpoint.checkpoint_id} @ {checkpoint.step_id} "
            f"({len(checkpoint.completed_step_ids)} done, sha256:{digest_short})"
        )

    def set_result(self, result: WorkflowExecutionResult) -> None:
        """Render finalized workflow step outcomes, checkpoints, and postconditions."""
        self._last_result = result
        self._active_run_id = result.run_id
        self._cancel_button.setEnabled(False)
        can_resume = result.status.value in (
            "cancelled",
            "partially_completed",
            "failed",
            "paused",
        )
        self._resume_button.setEnabled(can_resume)

        done_cnt = len(result.completed_steps)
        total_cnt = len(result.step_records)
        pct = int((done_cnt / total_cnt) * 100) if total_cnt > 0 else 0
        self._progress_bar.setValue(max(0, min(100, pct)))
        self._run_status_label.setText(
            f"Status: {result.status.value} ({done_cnt}/{total_cnt} completed)"
        )
        self._summary_label.setText(result.summary_text)

        if result.latest_checkpoint_id:
            self._checkpoint_label.setText(
                f"Checkpoint: {result.latest_checkpoint_id} ({done_cnt}/{total_cnt} saved)"
            )

        self._step_table.setRowCount(total_cnt)
        for row, rec in enumerate(result.step_records):
            detail = rec.error or (
                f"ckpt:{rec.checkpoint_id}" if rec.checkpoint_id else f"attempts:{rec.attempts}"
            )
            values = (
                rec.step_id,
                rec.tool_name,
                rec.status.value,
                f"order #{rec.step_order}",
                detail,
            )
            for col, text in enumerate(values):
                self._step_table.setItem(row, col, QTableWidgetItem(text))

        self._outcomes_list.clear()
        self._outcomes_list.addItem(
            f"Completed ({done_cnt}): "
            f"{', '.join(result.completed_steps) if result.completed_steps else 'none'}"
        )
        if result.resumed_from_checkpoint_steps:
            self._outcomes_list.addItem(
                f"Resumed ({len(result.resumed_from_checkpoint_steps)}): "
                f"{', '.join(result.resumed_from_checkpoint_steps)}"
            )
        self._outcomes_list.addItem(
            f"Incomplete ({len(result.incomplete_steps)}): "
            f"{', '.join(result.incomplete_steps) if result.incomplete_steps else 'none'}"
        )
        for pc in result.postcondition_results:
            mark = "PASS" if pc.passed else "FAIL"
            self._outcomes_list.addItem(f"[{mark}] {pc.check_id}: {pc.detail}")

    def set_runs(self, runs: tuple[WorkflowRunRecord, ...]) -> None:
        """Populate persisted workflow runs list for inspection or checkpoint resume."""
        self._runs_list.clear()
        for r in runs:
            item = self._runs_list.addItem(f"{r.run_id} | {r.status.value} | {r.workflow_name}")
            row_idx = self._runs_list.count() - 1
            list_item = self._runs_list.item(row_idx)
            if list_item is not None:
                list_item.setData(Qt.ItemDataRole.UserRole, r.run_id)
            _ = item
        if runs:
            self._resume_button.setEnabled(True)

    def set_summary(self, text: str) -> None:
        """Update the workflow summary text."""
        self._summary_label.setText(text)

    def set_run_state(
        self,
        status_text: str | None = None,
        *,
        cancel_enabled: bool | None = None,
    ) -> None:
        """Update the workflow run status label and cancel button state."""
        if status_text is not None:
            self._run_status_label.setText(status_text)
        if cancel_enabled is not None:
            self._cancel_button.setEnabled(cancel_enabled)
