"""Interactive Memory Dashboard for Phase 10 structured memory and conversation checkpoints."""

from collections.abc import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from aura.conversation.contracts import ConversationRecord, ConversationSearchHit
from aura.memory.contracts import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryRecord,
    MemoryStats,
)


class MemoryEditorDialog(QDialog):
    """Compact modal dialog for adding or editing a user memory item."""

    def __init__(
        self,
        *,
        record: MemoryRecord | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit Memory" if record is not None else "Add Memory")
        self.resize(460, 340)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self._category_combo = QComboBox()
        for cat in MemoryCategory:
            self._category_combo.addItem(cat.value, cat.value)
        if record is not None:
            idx = self._category_combo.findData(record.category.value)
            if idx >= 0:
                self._category_combo.setCurrentIndex(idx)
        else:
            idx = self._category_combo.findData(MemoryCategory.SEMANTIC.value)
            if idx >= 0:
                self._category_combo.setCurrentIndex(idx)
        form.addRow("Category:", self._category_combo)

        self._title_edit = QLineEdit(record.title if record is not None else "")
        self._title_edit.setPlaceholderText("Short descriptive title...")
        form.addRow("Title:", self._title_edit)

        self._content_edit = QPlainTextEdit(record.content if record is not None else "")
        self._content_edit.setPlaceholderText("Explicit fact, preference, or project context...")
        self._content_edit.setMaximumHeight(120)
        form.addRow("Content:", self._content_edit)

        self._importance_spin = QDoubleSpinBox()
        self._importance_spin.setRange(0.0, 1.0)
        self._importance_spin.setSingleStep(0.05)
        self._importance_spin.setDecimals(2)
        self._importance_spin.setValue(record.importance if record is not None else 0.70)
        form.addRow("Importance:", self._importance_spin)

        self._tags_edit = QLineEdit(", ".join(record.tags) if record is not None else "")
        self._tags_edit.setPlaceholderText("Comma-separated tags (optional)")
        form.addRow("Tags:", self._tags_edit)

        self._project_edit = QLineEdit(record.project_key or "" if record is not None else "")
        self._project_edit.setPlaceholderText("Project key (optional)")
        form.addRow("Project:", self._project_edit)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_payload(self) -> dict[str, object]:
        """Return validated form values for creating or updating a memory."""
        raw_tags = [t.strip() for t in self._tags_edit.text().split(",") if t.strip()]
        project_key = self._project_edit.text().strip() or None
        return {
            "category": str(self._category_combo.currentData()),
            "title": self._title_edit.text().strip(),
            "content": self._content_edit.toPlainText().strip(),
            "importance": float(self._importance_spin.value()),
            "tags": tuple(raw_tags),
            "project_key": project_key,
        }


class MemoryDashboardView(QWidget):
    """Inspect, review, edit, export, and delete Phase 10 memories and conversation history."""

    refresh_requested = Signal()
    search_requested = Signal(str)
    memory_filter_requested = Signal(str, str, str)
    memory_add_requested = Signal(dict)
    memory_edit_requested = Signal(str, dict)
    memory_review_requested = Signal(str, bool)
    memory_delete_requested = Signal(str)
    memory_export_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._conversations: tuple[ConversationRecord, ...] = ()
        self._hits: tuple[ConversationSearchHit, ...] = ()
        self._memory_records: tuple[MemoryRecord, ...] = ()
        self._memory_stats: MemoryStats | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        title = QLabel("Memory Dashboard")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._export_json_btn = QPushButton("Export JSON")
        self._export_json_btn.clicked.connect(lambda: self._on_export_clicked("json"))
        header.addWidget(self._export_json_btn)

        self._export_md_btn = QPushButton("Export MD")
        self._export_md_btn.clicked.connect(lambda: self._on_export_clicked("markdown"))
        header.addWidget(self._export_md_btn)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self._refresh_button)
        layout.addLayout(header)

        self._tabs = QTabWidget()
        layout.addWidget(self._tabs, 1)

        # --- Tab 1: Structured Memory (Phase 10) ---
        structured_tab = QWidget()
        s_layout = QVBoxLayout(structured_tab)
        s_layout.setContentsMargins(6, 6, 6, 6)
        s_layout.setSpacing(6)

        self._memory_stats_label = QLabel("0 memories | 0 approved | 0 pending review")
        self._memory_stats_label.setProperty("role", "muted")
        self._memory_stats_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        s_layout.addWidget(self._memory_stats_label)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)

        self._category_filter = QComboBox()
        self._category_filter.setMaximumWidth(150)
        self._category_filter.addItem("All Categories", "")
        for cat in MemoryCategory:
            self._category_filter.addItem(cat.value, cat.value)
        self._category_filter.currentIndexChanged.connect(self._emit_memory_filter)
        filter_row.addWidget(self._category_filter)

        self._status_filter = QComboBox()
        self._status_filter.setMaximumWidth(145)
        self._status_filter.addItem("All Statuses", "")
        for status in MemoryApprovalStatus:
            self._status_filter.addItem(status.value, status.value)
        self._status_filter.currentIndexChanged.connect(self._emit_memory_filter)
        filter_row.addWidget(self._status_filter)

        self._memory_search_input = QLineEdit()
        self._memory_search_input.setPlaceholderText("Filter structured memories...")
        self._memory_search_input.returnPressed.connect(self._emit_memory_filter)
        filter_row.addWidget(self._memory_search_input, 1)

        self._filter_btn = QPushButton("Filter")
        self._filter_btn.clicked.connect(self._emit_memory_filter)
        filter_row.addWidget(self._filter_btn)
        s_layout.addLayout(filter_row)

        self._memory_table = QTableWidget(0, 6)
        self._memory_table.setHorizontalHeaderLabels(
            ["Category", "Status", "Origin", "Conf", "Title", "Content"]
        )
        self._memory_table.setAlternatingRowColors(True)
        self._memory_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._memory_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._memory_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._memory_table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.ResizeMode.Stretch
        )
        self._memory_table.itemSelectionChanged.connect(self._on_memory_selection_changed)
        s_layout.addWidget(self._memory_table, 2)

        self._detail_label = QLabel("Select a memory item to inspect provenance and confidence.")
        self._detail_label.setProperty("role", "muted")
        self._detail_label.setWordWrap(True)
        self._detail_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        s_layout.addWidget(self._detail_label)

        action_row = QHBoxLayout()
        action_row.setSpacing(6)

        self._add_btn = QPushButton("Add")
        self._add_btn.setProperty("role", "primary")
        self._add_btn.clicked.connect(self._on_add_clicked)
        action_row.addWidget(self._add_btn)

        self._edit_btn = QPushButton("Edit")
        self._edit_btn.setEnabled(False)
        self._edit_btn.clicked.connect(self._on_edit_clicked)
        action_row.addWidget(self._edit_btn)

        self._approve_btn = QPushButton("Approve")
        self._approve_btn.setEnabled(False)
        self._approve_btn.clicked.connect(lambda: self._emit_review(True))
        action_row.addWidget(self._approve_btn)

        self._reject_btn = QPushButton("Reject")
        self._reject_btn.setEnabled(False)
        self._reject_btn.clicked.connect(lambda: self._emit_review(False))
        action_row.addWidget(self._reject_btn)

        self._delete_btn = QPushButton("Delete")
        self._delete_btn.setProperty("role", "danger")
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self._on_delete_clicked)
        action_row.addWidget(self._delete_btn)

        action_row.addStretch(1)
        s_layout.addLayout(action_row)

        self._tabs.addTab(structured_tab, "Structured Memory")

        # --- Tab 2: Conversation Memory (existing checkpoints & message search) ---
        conv_tab = QWidget()
        c_layout = QVBoxLayout(conv_tab)
        c_layout.setContentsMargins(6, 6, 6, 6)
        c_layout.setSpacing(6)

        self._stats_label = QLabel("0 conversations | 0 messages | 0 summarized")
        self._stats_label.setProperty("role", "muted")
        c_layout.addWidget(self._stats_label)

        self._summary_table = QTableWidget(0, 4)
        self._summary_table.setHorizontalHeaderLabels(
            ["Conversation", "Messages", "Checkpoint", "Rolling Summary"]
        )
        self._summary_table.setAlternatingRowColors(True)
        self._summary_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._summary_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch
        )
        c_layout.addWidget(self._summary_table, 2)

        search_row = QHBoxLayout()
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search persisted conversation memory...")
        self._search_input.returnPressed.connect(self._emit_search)
        search_row.addWidget(self._search_input, 1)

        self._search_button = QPushButton("Search Memory")
        self._search_button.setProperty("role", "primary")
        self._search_button.clicked.connect(self._emit_search)
        search_row.addWidget(self._search_button)
        c_layout.addLayout(search_row)

        self._results_list = QListWidget()
        c_layout.addWidget(self._results_list, 1)

        self._tabs.addTab(conv_tab, "Conversation History")

    @property
    def summary_row_count(self) -> int:
        """Return number of conversations displayed in memory summary table."""
        return self._summary_table.rowCount()

    @property
    def search_hit_count(self) -> int:
        """Return number of displayed conversation memory search hits."""
        return self._results_list.count()

    @property
    def memory_item_count(self) -> int:
        """Return number of Phase 10 structured memory rows currently displayed."""
        return self._memory_table.rowCount()

    @property
    def selected_memory_record(self) -> MemoryRecord | None:
        """Return the currently selected structured MemoryRecord, if any."""
        row = self._memory_table.currentRow()
        if 0 <= row < len(self._memory_records):
            return self._memory_records[row]
        return None

    def select_memory_row(self, row: int) -> None:
        """Select a structured memory row programmatically."""
        if 0 <= row < self._memory_table.rowCount():
            self._memory_table.selectRow(row)

    def _emit_search(self) -> None:
        query = self._search_input.text().strip()
        if query:
            self.search_requested.emit(query)

    def _emit_memory_filter(self) -> None:
        category = str(self._category_filter.currentData() or "")
        status = str(self._status_filter.currentData() or "")
        query = self._memory_search_input.text().strip()
        self.memory_filter_requested.emit(category, status, query)

    def _on_memory_selection_changed(self) -> None:
        rec = self.selected_memory_record
        has_sel = rec is not None
        self._edit_btn.setEnabled(has_sel)
        self._delete_btn.setEnabled(has_sel)
        can_review = rec is not None and rec.approval_status != MemoryApprovalStatus.EXPIRED
        self._approve_btn.setEnabled(
            can_review and rec is not None and rec.approval_status != MemoryApprovalStatus.APPROVED
        )
        self._reject_btn.setEnabled(
            can_review and rec is not None and rec.approval_status != MemoryApprovalStatus.REJECTED
        )
        if rec is None:
            self._detail_label.setText("Select a memory item to inspect provenance and confidence.")
            return

        src = rec.provenance.source_type
        if rec.provenance.source_id:
            src = f"{src} ({rec.provenance.source_id})"
        unc = f" | Uncertainty: {rec.uncertainty_note}" if rec.uncertainty_note else ""
        exp = (
            f" | Expires: {rec.expires_at.strftime('%Y-%m-%d %H:%M UTC')}"
            if rec.expires_at
            else " | Retention: permanent"
        )
        tags = f" | Tags: {', '.join(rec.tags)}" if rec.tags else ""
        self._detail_label.setText(
            f"ID: {rec.memory_id} | Source: {src} | Importance: {rec.importance:.2f}"
            f"{exp}{tags}{unc}"
        )

    def _on_add_clicked(self) -> None:
        dialog = MemoryEditorDialog(parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        def _on_accepted() -> None:
            payload = dialog.get_payload()
            if payload["title"] and payload["content"]:
                self.memory_add_requested.emit(payload)

        dialog.accepted.connect(_on_accepted)
        dialog.open()

    def _on_edit_clicked(self) -> None:
        rec = self.selected_memory_record
        if rec is None:
            return
        memory_id = rec.memory_id
        dialog = MemoryEditorDialog(record=rec, parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        def _on_accepted() -> None:
            payload = dialog.get_payload()
            if payload["title"] and payload["content"]:
                self.memory_edit_requested.emit(memory_id, payload)

        dialog.accepted.connect(_on_accepted)
        dialog.open()

    def _emit_review(self, approve: bool) -> None:
        rec = self.selected_memory_record
        if rec is not None:
            self.memory_review_requested.emit(rec.memory_id, approve)

    def _on_delete_clicked(self) -> None:
        rec = self.selected_memory_record
        if rec is not None:
            self.memory_delete_requested.emit(rec.memory_id)

    def _on_export_clicked(self, export_format: str) -> None:
        ext = "json" if export_format == "json" else "md"
        filt = "JSON Files (*.json)" if ext == "json" else "Markdown Files (*.md)"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            f"Export AURA Memories ({export_format.upper()})",
            f"aura_memories.{ext}",
            filt,
        )
        if dest:
            self.memory_export_requested.emit(export_format, dest)

    def set_memory_snapshot(
        self,
        records: Sequence[MemoryRecord],
        stats: MemoryStats | None = None,
    ) -> None:
        """Populate Phase 10 structured memory table and status summary."""
        self._memory_records = tuple(records)
        self._memory_stats = stats

        if stats is not None:
            self._memory_stats_label.setText(
                f"{stats.total_count} total | {stats.approved_count} approved | "
                f"{stats.pending_review_count} pending review | "
                f"{stats.rejected_count} rejected | {stats.expired_count} expired"
            )
        else:
            self._memory_stats_label.setText(f"{len(self._memory_records)} memories shown")

        self._memory_table.setRowCount(len(self._memory_records))
        for row, rec in enumerate(self._memory_records):
            values = (
                rec.category.value,
                rec.approval_status.value,
                rec.origin.value,
                f"{rec.confidence:.2f}",
                rec.title,
                rec.content,
            )
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setData(int(Qt.ItemDataRole.UserRole), rec.memory_id)
                item.setToolTip(rec.content)
                self._memory_table.setItem(row, col, item)
        self._on_memory_selection_changed()

    def set_conversations(self, conversations: Sequence[ConversationRecord]) -> None:
        """Populate conversation memory statistics and rolling summary checkpoints."""
        self._conversations = tuple(conversations)
        total_msgs = sum(c.message_count for c in self._conversations)
        summarized = sum(1 for c in self._conversations if c.summary)
        self._stats_label.setText(
            f"{len(self._conversations)} conversations | "
            f"{total_msgs} messages | {summarized} summarized"
        )

        self._summary_table.setRowCount(len(self._conversations))
        for row, conv in enumerate(self._conversations):
            values = (
                conv.title or "Untitled conversation",
                str(conv.message_count),
                f"seq <= {conv.summary_through_sequence}",
                conv.summary or "(no rolling summary yet)",
            )
            for col, text in enumerate(values):
                self._summary_table.setItem(row, col, QTableWidgetItem(text))

    def set_search_hits(self, hits: Sequence[ConversationSearchHit]) -> None:
        """Display conversation memory search results."""
        self._hits = tuple(hits)
        self._results_list.clear()
        if not self._hits:
            self._results_list.addItem("No matching messages found.")
            return
        for hit in self._hits:
            title = hit.conversation_title or str(hit.conversation_id)[:8]
            seq = getattr(hit, "sequence", getattr(hit, "message_sequence", "?"))
            raw_text = (
                getattr(hit, "snippet", None)
                or getattr(hit, "content", None)
                or getattr(hit, "message_content", None)
                or ""
            )
            snippet = " ".join(str(raw_text).split())[:140]
            self._results_list.addItem(f"[{title} #{seq}] {snippet}")
