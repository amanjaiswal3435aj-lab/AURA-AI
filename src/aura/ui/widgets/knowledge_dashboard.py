"""Personal Knowledge Management & Hybrid RAG desktop dashboard widget."""

from collections.abc import Sequence
from typing import Any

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
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.knowledge.retrieval import SearchMode


class KnowledgeDashboardView(QWidget):
    """Desktop PKM view for indexing, hybrid search, grounded Q&A, and privacy posture."""

    refresh_requested = Signal()
    index_directory_requested = Signal(str, bool)
    search_requested = Signal(str, str)
    ask_requested = Signal(str, bool)
    delete_document_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._documents: tuple[Any, ...] = ()
        self._search_hits: tuple[Any, ...] = ()
        self._last_answer: Any = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Knowledge & Hybrid RAG")
        title.setProperty("role", "title")
        header.addWidget(title)

        self._privacy_badge = QLabel("Cloud Privacy: Local-Only (Default)")
        self._privacy_badge.setProperty("role", "muted")
        header.addWidget(self._privacy_badge)

        header.addStretch(1)

        self._llm_synthesis_checkbox = QCheckBox("Enable LLM Synthesis")
        self._llm_synthesis_checkbox.setChecked(True)
        header.addWidget(self._llm_synthesis_checkbox)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self._refresh_button)
        layout.addLayout(header)

        self._stats_label = QLabel("0 documents | 0 chunks | 0 embeddings")
        self._stats_label.setProperty("role", "muted")
        layout.addWidget(self._stats_label)

        index_row = QHBoxLayout()
        self._dir_input = QLineEdit()
        self._dir_input.setPlaceholderText("Approved folder path to index or refresh...")
        self._dir_input.returnPressed.connect(self._emit_index_directory)
        index_row.addWidget(self._dir_input, 1)

        self._recursive_checkbox = QCheckBox("Recursive")
        self._recursive_checkbox.setChecked(True)
        index_row.addWidget(self._recursive_checkbox)

        self._index_button = QPushButton("Index Directory")
        self._index_button.setProperty("role", "primary")
        self._index_button.clicked.connect(self._emit_index_directory)
        index_row.addWidget(self._index_button)
        layout.addLayout(index_row)

        search_row = QHBoxLayout()
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText(
            "Search indexed notes, code, PDFs, or spreadsheets..."
        )
        self._search_input.returnPressed.connect(self._emit_search)
        search_row.addWidget(self._search_input, 1)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Hybrid (RRF)", SearchMode.HYBRID.value)
        self._mode_combo.addItem("Keyword (FTS5)", SearchMode.KEYWORD.value)
        self._mode_combo.addItem("Semantic", SearchMode.SEMANTIC.value)
        search_row.addWidget(self._mode_combo)

        self._search_button = QPushButton("Search")
        self._search_button.clicked.connect(self._emit_search)
        search_row.addWidget(self._search_button)

        self._ask_button = QPushButton("Ask Grounded")
        self._ask_button.setProperty("role", "primary")
        self._ask_button.clicked.connect(self._emit_ask)
        search_row.addWidget(self._ask_button)
        layout.addLayout(search_row)

        self._docs_table = QTableWidget(0, 5)
        self._docs_table.setHorizontalHeaderLabels(
            ["Document ID", "Path", "Format", "Chunks", "Status"]
        )
        self._docs_table.setAlternatingRowColors(True)
        self._docs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._docs_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._docs_table, 1)

        delete_row = QHBoxLayout()
        self._delete_id_input = QLineEdit()
        self._delete_id_input.setPlaceholderText("Document ID to remove (e.g., doc_...)")
        self._delete_id_input.returnPressed.connect(self._emit_delete)
        delete_row.addWidget(self._delete_id_input, 1)

        self._delete_button = QPushButton("Remove Document")
        self._delete_button.setProperty("role", "danger")
        self._delete_button.clicked.connect(self._emit_delete)
        delete_row.addWidget(self._delete_button)
        layout.addLayout(delete_row)

        hits_label = QLabel("Search & Citation Matches")
        hits_label.setProperty("role", "muted")
        layout.addWidget(hits_label)

        self._hits_list = QListWidget()
        self._hits_list.setMaximumHeight(110)
        layout.addWidget(self._hits_list)

        answer_label = QLabel("Grounded Answer")
        answer_label.setProperty("role", "muted")
        layout.addWidget(answer_label)

        self._answer_view = QPlainTextEdit()
        self._answer_view.setReadOnly(True)
        self._answer_view.setMaximumHeight(120)
        self._answer_view.setPlaceholderText("Grounded answers with source citations appear here.")
        layout.addWidget(self._answer_view)

    @property
    def document_row_count(self) -> int:
        """Return number of indexed documents shown in the table."""
        return self._docs_table.rowCount()

    @property
    def hit_count(self) -> int:
        """Return number of search or citation matches displayed."""
        return self._hits_list.count()

    @property
    def llm_synthesis_enabled(self) -> bool:
        """Return whether LLM synthesis is toggled on."""
        return self._llm_synthesis_checkbox.isChecked()

    def set_llm_synthesis_enabled(self, enabled: bool) -> None:
        """Set the LLM synthesis toggle state."""
        self._llm_synthesis_checkbox.setChecked(enabled)

    @property
    def privacy_status_text(self) -> str:
        """Return current remote cloud privacy indicator text."""
        return self._privacy_badge.text()

    @property
    def answer_text(self) -> str:
        """Return current grounded answer text."""
        return self._answer_view.toPlainText()

    def set_privacy_posture(self, *, allow_cloud_sensitive_data: bool) -> None:
        """Update the remote cloud privacy indicator clearly."""
        if allow_cloud_sensitive_data:
            self._privacy_badge.setText("Cloud Privacy: Cloud Opt-In Enabled")
            self._privacy_badge.setToolTip(
                "Remote cloud providers are permitted when explicitly configured."
            )
        else:
            self._privacy_badge.setText("Cloud Privacy: Local-Only (Default)")
            self._privacy_badge.setToolTip(
                "Personal documents are blocked from remote cloud providers by default."
            )

    def _emit_index_directory(self) -> None:
        directory = self._dir_input.text().strip()
        if directory:
            self.index_directory_requested.emit(directory, self._recursive_checkbox.isChecked())

    def _emit_search(self) -> None:
        query = self._search_input.text().strip()
        if query:
            mode = str(self._mode_combo.currentData() or SearchMode.HYBRID.value)
            self.search_requested.emit(query, mode)

    def _emit_ask(self) -> None:
        question = self._search_input.text().strip()
        if question:
            self.ask_requested.emit(question, self._llm_synthesis_checkbox.isChecked())

    def _emit_delete(self) -> None:
        doc_id = self._delete_id_input.text().strip()
        if doc_id:
            self._delete_id_input.clear()
            self.delete_document_requested.emit(doc_id)

    def set_stats(self, stats: Any) -> None:
        """Update summary metrics for indexed documents, chunks, and embeddings."""
        doc_count = getattr(stats, "document_count", 0)
        chunk_count = getattr(stats, "chunk_count", 0)
        emb_count = getattr(stats, "embedding_count", chunk_count)
        self._stats_label.setText(
            f"{doc_count} documents | {chunk_count} chunks | {emb_count} embeddings"
        )

    def set_documents(self, documents: Sequence[Any]) -> None:
        """Render indexed documents into the PKM table."""
        self._documents = tuple(documents)
        self._docs_table.setRowCount(len(self._documents))
        for row, doc in enumerate(self._documents):
            doc_id = str(getattr(doc, "document_id", getattr(doc, "id", "")))
            rel_path = str(getattr(doc, "relative_path", None) or getattr(doc, "file_path", ""))
            raw_fmt = getattr(doc, "format_kind", getattr(doc, "format", ""))
            fmt_val = raw_fmt.value if hasattr(raw_fmt, "value") else str(raw_fmt)
            chunks_val = str(getattr(doc, "chunk_count", 0))
            raw_status = getattr(doc, "status", "indexed")
            status_val = raw_status.value if hasattr(raw_status, "value") else str(raw_status)
            values = (doc_id, rel_path, fmt_val, chunks_val, status_val)
            for col, text in enumerate(values):
                self._docs_table.setItem(row, col, QTableWidgetItem(text))

    def set_search_hits(self, hits: Sequence[Any]) -> None:
        """Render retrieval hits into the matches list."""
        self._search_hits = tuple(hits)
        self._hits_list.clear()
        if not self._search_hits:
            self._hits_list.addItem("No matching knowledge chunks.")
            return
        for hit in self._search_hits:
            loc_raw = getattr(hit, "location_label", "")
            loc = f" ({loc_raw})" if loc_raw else ""
            snippet_raw = str(getattr(hit, "snippet", getattr(hit, "text", "")))
            snippet = " ".join(snippet_raw.split())
            rel_path = str(getattr(hit, "relative_path", getattr(hit, "file_path", "")))
            score = float(getattr(hit, "score", 0.0))
            self._hits_list.addItem(f"[{score:.3f}] {rel_path}{loc}: {snippet}")

    def set_grounded_answer(self, answer: Any) -> None:
        """Render a grounded answer and its citations."""
        self._last_answer = answer
        answer_str = str(getattr(answer, "answer", answer))
        self._answer_view.setPlainText(answer_str)
        self._hits_list.clear()
        citations = tuple(getattr(answer, "citations", ()) or ())
        if not citations:
            grounded = bool(getattr(answer, "grounded", False))
            self._hits_list.addItem(
                "Grounded" if grounded else "Ungrounded response (no verified citations)."
            )
            return
        for cite in citations:
            cid = str(getattr(cite, "citation_id", "S"))
            rel_path = str(getattr(cite, "relative_path", getattr(cite, "file_path", "")))
            loc_raw = getattr(cite, "location_label", "")
            loc = f" ({loc_raw})" if loc_raw else ""
            self._hits_list.addItem(f"[{cid}] {rel_path}{loc}")
