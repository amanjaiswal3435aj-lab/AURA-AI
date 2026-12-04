"""Conversation sidebar widget supporting creation, selection, search, and deletion."""

from collections.abc import Sequence
from uuid import UUID

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.conversation.contracts import ConversationRecord

_CONV_ID_ROLE = int(Qt.ItemDataRole.UserRole)


class ConversationSidebar(QWidget):
    """Sidebar listing persisted conversations with search and CRUD controls."""

    conversation_selected = Signal(object)
    new_conversation_requested = Signal()
    delete_conversation_requested = Signal(object)
    search_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._conversations: dict[UUID, ConversationRecord] = {}
        self._active_id: UUID | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Conversations")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._new_button = QPushButton("+ New")
        self._new_button.setProperty("role", "primary")
        self._new_button.clicked.connect(self.new_conversation_requested.emit)
        header.addWidget(self._new_button)
        layout.addLayout(header)

        search_row = QHBoxLayout()
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search messages...")
        self._search_input.returnPressed.connect(self._emit_search)
        search_row.addWidget(self._search_input, 1)

        self._search_button = QPushButton("Find")
        self._search_button.clicked.connect(self._emit_search)
        search_row.addWidget(self._search_button)
        layout.addLayout(search_row)

        self._list_widget = QListWidget()
        self._list_widget.setAlternatingRowColors(True)
        self._list_widget.currentItemChanged.connect(self._on_current_item_changed)
        layout.addWidget(self._list_widget, 1)

        footer = QHBoxLayout()
        self._count_label = QLabel("0 conversations")
        self._count_label.setProperty("role", "muted")
        footer.addWidget(self._count_label)
        footer.addStretch(1)

        self._delete_button = QPushButton("Delete")
        self._delete_button.setEnabled(False)
        self._delete_button.clicked.connect(self._emit_delete)
        footer.addWidget(self._delete_button)
        layout.addLayout(footer)

    @property
    def active_conversation_id(self) -> UUID | None:
        """Return currently selected conversation UUID, if any."""
        return self._active_id

    @property
    def conversation_count(self) -> int:
        """Return number of conversations currently displayed."""
        return self._list_widget.count()

    def _emit_search(self) -> None:
        self.search_requested.emit(self._search_input.text().strip())

    def _emit_delete(self) -> None:
        if self._active_id is not None:
            self.delete_conversation_requested.emit(self._active_id)

    def _on_current_item_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        if current is None:
            self._active_id = None
            self._delete_button.setEnabled(False)
            return
        raw_id = current.data(_CONV_ID_ROLE)
        if isinstance(raw_id, UUID):
            self._active_id = raw_id
            self._delete_button.setEnabled(True)
            self.conversation_selected.emit(raw_id)

    def set_conversations(
        self,
        conversations: Sequence[ConversationRecord],
        *,
        select_id: UUID | None = None,
    ) -> None:
        """Replace displayed conversation list while preserving selection cleanly."""
        target_id = select_id if select_id is not None else self._active_id
        self._conversations = {c.conversation_id: c for c in conversations}

        self._list_widget.blockSignals(True)
        try:
            self._list_widget.clear()
            selected_row = -1
            for row, conv in enumerate(conversations):
                label = conv.title or "Untitled conversation"
                item = QListWidgetItem(f"{label} ({conv.message_count})")
                item.setData(_CONV_ID_ROLE, conv.conversation_id)
                item.setToolTip(f"{label} — {conv.message_count} messages")
                self._list_widget.addItem(item)
                if target_id is not None and conv.conversation_id == target_id:
                    selected_row = row

            if selected_row >= 0:
                self._list_widget.setCurrentRow(selected_row)
                self._active_id = target_id
                self._delete_button.setEnabled(True)
            else:
                self._active_id = None
                self._delete_button.setEnabled(False)
        finally:
            self._list_widget.blockSignals(False)

        count = len(conversations)
        suffix = "conversation" if count == 1 else "conversations"
        self._count_label.setText(f"{count} {suffix}")

    def select_conversation(self, conversation_id: UUID) -> bool:
        """Programmatically select a conversation in the list."""
        for idx in range(self._list_widget.count()):
            item = self._list_widget.item(idx)
            if item.data(_CONV_ID_ROLE) == conversation_id:
                self._list_widget.setCurrentRow(idx)
                return True
        return False

    def clear_search(self) -> None:
        """Clear the sidebar search input."""
        self._search_input.clear()
