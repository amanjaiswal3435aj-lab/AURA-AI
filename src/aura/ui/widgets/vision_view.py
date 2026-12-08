"""Interactive Phase 14C Multimodal Intelligence & Visual Privacy dashboard widget."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.multimodal.contracts import (
    MultimodalAuditEntry,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisResult,
    VisionProviderSpec,
    VisualTaskKind,
)
from aura.multimodal.engine import MultimodalEngine


class VisionView(QWidget):
    """UI widget for visual QA, authorized screenshots, PDF pages, and fix approvals."""

    analyze_requested = Signal(str, str, int, str, bool)
    approve_fix_requested = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pending_fix_ids: list[str] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Multimodal Intelligence & Visual Privacy")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._provider_status_label = QLabel("0 local / 0 cloud providers")
        self._provider_status_label.setProperty("role", "muted")
        header.addWidget(self._provider_status_label)
        layout.addLayout(header)

        row1 = QHBoxLayout()
        self._task_combo = QComboBox()
        for kind in VisualTaskKind:
            self._task_combo.addItem(kind.value)
        row1.addWidget(self._task_combo, 1)

        self._file_input = QLineEdit()
        self._file_input.setPlaceholderText("Approved image or PDF path...")
        row1.addWidget(self._file_input, 3)

        self._page_spin = QSpinBox()
        self._page_spin.setRange(1, 5000)
        self._page_spin.setValue(1)
        self._page_spin.setPrefix("Page ")
        row1.addWidget(self._page_spin)

        self._auth_checkbox = QCheckBox("Authorize Screenshot")
        self._auth_checkbox.setChecked(False)
        row1.addWidget(self._auth_checkbox)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        self._prompt_input = QLineEdit()
        self._prompt_input.setPlaceholderText(
            "Ask a visual question or voice prompt (e.g., Explain the error shown on my screen.)"
        )
        row2.addWidget(self._prompt_input, 4)

        self._analyze_button = QPushButton("Analyze Visual Input")
        self._analyze_button.clicked.connect(self._on_analyze_clicked)
        row2.addWidget(self._analyze_button)

        self._approve_fix_button = QPushButton("Approve Selected Fix")
        self._approve_fix_button.setEnabled(False)
        self._approve_fix_button.clicked.connect(self._on_approve_fix_clicked)
        row2.addWidget(self._approve_fix_button)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        row2.addWidget(self._refresh_button)
        layout.addLayout(row2)

        self._scope_label = QLabel(
            "Local-first routing active; cloud vision is disabled by default."
        )
        self._scope_label.setProperty("role", "muted")
        self._scope_label.setWordWrap(True)
        layout.addWidget(self._scope_label)

        self._output_box = QPlainTextEdit()
        self._output_box.setReadOnly(True)
        self._output_box.setPlaceholderText(
            "Visual analysis answers, spoken summaries, and error explanations appear here."
        )
        layout.addWidget(self._output_box, 1)

        self._fixes_table = QTableWidget(0, 4)
        self._fixes_table.setHorizontalHeaderLabels(
            ["Action ID", "Proposed Fix", "Description", "Approval Gate"]
        )
        self._fixes_table.setAlternatingRowColors(True)
        self._fixes_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._fixes_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._fixes_table, 1)

        audit_label = QLabel("Redacted Multimodal Audit Log (Digests Only)")
        audit_label.setProperty("role", "muted")
        layout.addWidget(audit_label)
        self._audit_list = QListWidget()
        layout.addWidget(self._audit_list, 1)

    @property
    def pending_fix_count(self) -> int:
        return self._fixes_table.rowCount()

    @property
    def audit_row_count(self) -> int:
        return self._audit_list.count()

    def _on_analyze_clicked(self) -> None:
        task_kind = self._task_combo.currentText().strip()
        file_path = self._file_input.text().strip()
        page_number = int(self._page_spin.value())
        prompt = self._prompt_input.text().strip() or "Analyze the provided visual input."
        authorized = self._auth_checkbox.isChecked()
        self.analyze_requested.emit(task_kind, file_path, page_number, prompt, authorized)

    def _on_approve_fix_clicked(self) -> None:
        row = self._fixes_table.currentRow()
        if row < 0 and self._pending_fix_ids:
            row = 0
        if 0 <= row < len(self._pending_fix_ids):
            self.approve_fix_requested.emit(self._pending_fix_ids[row])

    def set_snapshot(
        self,
        providers: tuple[VisionProviderSpec, ...],
        pending_fixes: tuple[ProposedFixAction, ...],
        audit_entries: tuple[MultimodalAuditEntry, ...],
    ) -> None:
        """Update provider counts, pending approval-gated fixes, and redacted audit log."""
        local_n = sum(1 for p in providers if p.locality is ProviderLocality.LOCAL)
        cloud_n = sum(1 for p in providers if p.locality is ProviderLocality.CLOUD)
        self._provider_status_label.setText(f"{local_n} local / {cloud_n} cloud providers")

        self._pending_fix_ids = [fix.action_id for fix in pending_fixes]
        self._fixes_table.setRowCount(len(pending_fixes))
        for row, fix in enumerate(pending_fixes):
            gate = "approved" if fix.approved else "awaiting_approval"
            values = (fix.action_id, fix.title, fix.description, gate)
            for col, text in enumerate(values):
                self._fixes_table.setItem(row, col, QTableWidgetItem(text))
        self._approve_fix_button.setEnabled(bool(pending_fixes))

        self._audit_list.clear()
        for entry in reversed(audit_entries[-100:]):
            digest_short = entry.image_digest[:12] if entry.image_digest else "no-digest"
            self._audit_list.addItem(
                f"[{entry.outcome}] {entry.task_kind.value} ({entry.source_kind.value}, "
                f"{digest_short}) via {entry.provider_id}: {entry.detail}"
            )

    def set_analysis_result(self, result: VisionAnalysisResult) -> None:
        """Render a completed verifiable visual analysis result."""
        self._scope_label.setText(
            f"Scope: {result.input_scope} | Provider: {result.provider_id} "
            f"({result.provider_locality.value}) | SHA-256: {result.image_digest[:16]}"
        )
        lines = [result.answer]
        if result.error_findings:
            lines.append("")
            lines.append("Detected Errors:")
            for ef in result.error_findings:
                lines.append(f"- {ef.error_type}: {ef.message} ({ef.explanation})")
        if result.spoken_summary:
            lines.append("")
            lines.append(f"Spoken Summary: {result.spoken_summary}")
        self._output_box.setPlainText("\n".join(lines))

    def sync_from_engine(self, engine: MultimodalEngine) -> None:
        """Populate providers, pending fixes, and redacted audits from MultimodalEngine."""
        self.set_snapshot(
            engine.router.list_specs(),
            engine.pending_fixes(),
            engine.audit_entries(),
        )
