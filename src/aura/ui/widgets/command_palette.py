"""Fuzzy-searchable Command Palette dialog (Ctrl+K) for AURA AI desktop UI."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.ui.theme_palette import get_palette

_ENTRY_ROLE = Qt.ItemDataRole.UserRole + 101


@dataclass(frozen=True, slots=True)
class CommandEntry:
    """Single executable entry shown inside the Command Palette."""

    entry_id: str
    title: str
    category: str
    callback: Callable[[], object]
    subtitle: str = ""
    keywords: str = ""


def fuzzy_score(query: str, text: str) -> int | None:
    """Return a higher score for stronger matches, or None when query does not match."""
    q = query.strip().lower()
    if not q:
        return 0
    target = text.lower()
    if not target:
        return None

    if target == q:
        return 1000
    if target.startswith(q):
        return 800 - (len(target) - len(q))

    idx = target.find(q)
    if idx != -1:
        return 600 - idx

    # Subsequence match (e.g., "thm" -> "Toggle Theme")
    pos = 0
    score = 300
    consecutive = 0
    for ch in q:
        found = target.find(ch, pos)
        if found == -1:
            return None
        if found == pos:
            consecutive += 1
            score += 15 * consecutive
        else:
            consecutive = 0
            score -= found - pos
        if found == 0 or target[found - 1] in " -_/():":
            score += 20
        pos = found + 1
    return max(1, score)


class CommandPaletteDialog(QDialog):
    """Modal quick-launcher dialog for jumping to pages, chats, projects, and actions."""

    def __init__(
        self,
        entries: Sequence[CommandEntry],
        parent: QWidget | None = None,
        *,
        is_dark: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("commandPaletteDialog")
        self.setWindowTitle("Command Palette")
        self.setModal(True)
        self.resize(560, 420)

        self._entries: list[CommandEntry] = list(entries)
        self._last_executed: CommandEntry | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("commandPaletteSearch")
        self._search_input.setPlaceholderText(
            "Type a command, page, project, or conversation... (Esc to close)"
        )
        self._search_input.textChanged.connect(self._apply_filter)
        self._search_input.returnPressed.connect(self.execute_selected)
        self._search_input.installEventFilter(self)
        layout.addWidget(self._search_input)

        self._results_list = QListWidget(self)
        self._results_list.setObjectName("commandPaletteList")
        self._results_list.itemActivated.connect(lambda _item: self.execute_selected())
        self._results_list.itemClicked.connect(lambda _item: self.execute_selected())
        layout.addWidget(self._results_list, 1)

        self._hint_label = QLabel("Up/Down to navigate  |  Enter to run  |  Esc to close", self)
        self._hint_label.setStyleSheet("font-size: 11px; color: #64748B;")
        layout.addWidget(self._hint_label)

        self.apply_theme(is_dark)
        self._apply_filter("")
        self._search_input.setFocus()

    @property
    def search_input(self) -> QLineEdit:
        """Expose search input for tests and keyboard focus."""
        return self._search_input

    @property
    def results_list(self) -> QListWidget:
        """Expose results list for inspection and tests."""
        return self._results_list

    @property
    def last_executed(self) -> CommandEntry | None:
        """Return the last executed command entry, if any."""
        return self._last_executed

    def visible_entries(self) -> list[CommandEntry]:
        """Return currently displayed entries in ranked order."""
        items: list[CommandEntry] = []
        for idx in range(self._results_list.count()):
            item = self._results_list.item(idx)
            entry = item.data(_ENTRY_ROLE)
            if isinstance(entry, CommandEntry):
                items.append(entry)
        return items

    def _apply_filter(self, query: str) -> None:
        scored: list[tuple[int, int, CommandEntry]] = []
        for original_idx, entry in enumerate(self._entries):
            haystack = f"{entry.title} {entry.category} {entry.subtitle} {entry.keywords}"
            score = fuzzy_score(query, haystack)
            if score is None:
                continue
            title_bonus = fuzzy_score(query, entry.title) or 0
            scored.append((score + title_bonus, -original_idx, entry))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        self._results_list.clear()
        for _, _, entry in scored:
            label = f"[{entry.category}]  {entry.title}"
            if entry.subtitle:
                label = f"{label}  —  {entry.subtitle}"
            item = QListWidgetItem(label)
            item.setData(_ENTRY_ROLE, entry)
            self._results_list.addItem(item)

        if self._results_list.count() > 0:
            self._results_list.setCurrentRow(0)

    def execute_selected(self) -> bool:
        """Execute the currently highlighted command and close the dialog."""
        item = self._results_list.currentItem()
        if item is None:
            return False
        entry = item.data(_ENTRY_ROLE)
        if not isinstance(entry, CommandEntry):
            return False
        self._last_executed = entry
        self.accept()
        entry.callback()
        return True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if watched is self._search_input and isinstance(event, QKeyEvent):
            if event.type() == QEvent.Type.KeyPress:
                key = event.key()
                count = self._results_list.count()
                if key == Qt.Key.Key_Down and count > 0:
                    row = (self._results_list.currentRow() + 1) % count
                    self._results_list.setCurrentRow(row)
                    return True
                if key == Qt.Key.Key_Up and count > 0:
                    row = (self._results_list.currentRow() - 1) % count
                    self._results_list.setCurrentRow(row)
                    return True
                if key == Qt.Key.Key_Escape:
                    self.reject()
                    return True
        return super().eventFilter(watched, event)

    def apply_theme(self, is_dark: bool) -> None:
        """Apply Dark or Light palette styling to the Command Palette dialog."""
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QDialog#commandPaletteDialog {{"
            f" background-color: {p.panel_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border_strong};"
            f"}}"
            f"QLineEdit#commandPaletteSearch {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.selected_border};"
            f" border-radius: 8px;"
            f" padding: 8px 10px;"
            f" font-size: 13px;"
            f"}}"
            f"QListWidget#commandPaletteList {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border};"
            f" border-radius: 8px;"
            f"}}"
            f"QListWidget#commandPaletteList::item {{"
            f" padding: 7px 10px;"
            f" color: {p.text_primary};"
            f"}}"
            f"QListWidget#commandPaletteList::item:selected {{"
            f" background-color: {p.selected_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.selected_border};"
            f" border-radius: 6px;"
            f"}}"
        )
        self._hint_label.setStyleSheet(
            f"font-size: 11px; color: {p.text_muted}; background: transparent;"
        )
