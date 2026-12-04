"""Memory dashboard showing conversation summaries, checkpoints, and message search."""

from collections.abc import Sequence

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

from aura.conversation.contracts import ConversationRecord, ConversationSearchHit


class MemoryDashboardView(QWidget):
    """Inspect persisted conversation memory, rolling summaries, and search hits."""

    refresh_requested = Signal()
    search_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._conversations: tuple[ConversationRecord, ...] = ()
        self._hits: tuple[ConversationSearchHit, ...] = ()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Memory Dashboard")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self._refresh_button)
        layout.addLayout(header)

        self._stats_label = QLabel("0 conversations | 0 messages | 0 summarized")
        self._stats_label.setProperty("role", "muted")
        layout.addWidget(self._stats_label)

        self._summary_table = QTableWidget(0, 4)
        self._summary_table.setHorizontalHeaderLabels(
            ["Conversation", "Messages", "Checkpoint", "Rolling Summary"]
        )
        self._summary_table.setAlternatingRowColors(True)
        self._summary_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._summary_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._summary_table, 2)

        search_row = QHBoxLayout()
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search persisted conversation memory...")
        self._search_input.returnPressed.connect(self._emit_search)
        search_row.addWidget(self._search_input, 1)

        self._search_button = QPushButton("Search Memory")
        self._search_button.setProperty("role", "primary")
        self._search_button.clicked.connect(self._emit_search)
        search_row.addWidget(self._search_button)
        layout.addLayout(search_row)

        self._results_list = QListWidget()
        layout.addWidget(self._results_list, 1)

    @property
    def summary_row_count(self) -> int:
        """Return number of conversations displayed in memory summary table."""
        return self._summary_table.rowCount()

    @property
    def search_hit_count(self) -> int:
        """Return number of displayed memory search hits."""
        return self._results_list.count()

    def _emit_search(self) -> None:
        query = self._search_input.text().strip()
        if query:
            self.search_requested.emit(query)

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
        """Display memory search results."""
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
