"""Conversation sidebar with Pinned, Recent Chats, Projects, Locked, and Archived sections."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.conversation.contracts import ConversationRecord
from aura.ui.theme_palette import get_palette

_log = logging.getLogger(__name__)

_CONV_ID_ROLE = int(Qt.ItemDataRole.UserRole)
_PROJECT_NAME_ROLE = int(Qt.ItemDataRole.UserRole) + 1


@dataclass
class ConversationUiMeta:
    """Local UI metadata for sidebar conversation organization and safety flags."""

    custom_title: str = ""
    project: str = ""
    pinned: bool = False
    locked: bool = False
    archived: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "custom_title": self.custom_title,
            "project": self.project,
            "pinned": self.pinned,
            "locked": self.locked,
            "archived": self.archived,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ConversationUiMeta:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            custom_title=str(raw.get("custom_title") or "").strip(),
            project=str(raw.get("project") or "").strip(),
            pinned=bool(raw.get("pinned", False)),
            locked=bool(raw.get("locked", False)),
            archived=bool(raw.get("archived", False)),
        )


@dataclass
class _RowEntry:
    conv: ConversationRecord
    meta: ConversationUiMeta = field(default_factory=ConversationUiMeta)


class _ConversationRowWidget(QWidget):
    """Sidebar row showing conversation title/badges, hover/click reaction, and '...' button."""

    menu_requested = Signal(object, object)  # (UUID, QPushButton)
    row_clicked = Signal(object)  # UUID

    def __init__(
        self,
        conversation_id: UUID,
        display_title: str,
        subtitle_text: str,
        tooltip_text: str,
        is_pinned: bool,
        is_locked: bool,
        is_archived: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumHeight(46)
        self._conversation_id = conversation_id
        self._hovered = False
        self._selected = False
        self._clicked_pulse = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setSingleShot(True)
        self._pulse_timer.setInterval(220)
        self._pulse_timer.timeout.connect(self._clear_pulse)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 5, 6, 5)
        layout.setSpacing(6)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        prefix = ""
        if is_pinned:
            prefix += "📌 "
        if is_locked:
            prefix += "🔒 "
        if is_archived:
            prefix += "🗄 "

        self.title_label = QLabel(f"{prefix}{display_title}")
        self.title_label.setToolTip(tooltip_text)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.meta_label = QLabel(subtitle_text)
        self.meta_label.setProperty("role", "muted")
        self.meta_label.setToolTip(tooltip_text)
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        text_col.addWidget(self.title_label)
        text_col.addWidget(self.meta_label)
        layout.addLayout(text_col, 1)

        self.more_button = QPushButton("⋯")
        self.more_button.setObjectName("conversationMoreButton")
        self.more_button.setAccessibleName(f"More actions for {display_title}")
        self.more_button.setToolTip("Conversation actions")
        self.more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_button.setFixedSize(26, 26)
        self.more_button.clicked.connect(self._emit_menu)
        layout.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self._apply_visual_state()

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        self._apply_visual_state()

    def flash_clicked(self) -> None:
        self._clicked_pulse = True
        self._apply_visual_state()
        self._pulse_timer.start()

    def _clear_pulse(self) -> None:
        self._clicked_pulse = False
        self._apply_visual_state()

    def set_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        self._apply_visual_state()

    def _resolve_is_dark(self) -> bool:
        if hasattr(self, "_is_dark"):
            return bool(self._is_dark)
        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, "_is_dark"):
                return bool(parent._is_dark)
            parent = parent.parentWidget()
        return False

    def _is_in_studio_mode(self) -> bool:
        parent = self.parentWidget()
        while parent is not None:
            if getattr(parent, "_studio_mode", False):
                return True
            parent = parent.parentWidget()
        return False

    def _apply_visual_state(self) -> None:
        p = get_palette(self._resolve_is_dark())
        studio = self._is_in_studio_mode()
        self.meta_label.setVisible(not studio)
        self.more_button.setVisible((not studio) or self._hovered)
        if self._clicked_pulse or self._selected:
            bg = p.selected_bg
            border = "transparent" if studio else p.selected_border
            title_color = p.text_primary
        elif self._hovered:
            bg = p.hover_bg
            border = "transparent" if studio else p.border_strong
            title_color = p.text_primary
        else:
            bg = "transparent"
            border = "transparent"
            title_color = p.text_secondary if studio else p.text_primary

        self.setStyleSheet(
            f"_ConversationRowWidget {{"
            f" background-color: {bg};"
            f" border: 1px solid {border};"
            f" border-radius: 7px;"
            f"}}"
        )
        weight = "600" if (self._selected or not studio) else "400"
        self.title_label.setStyleSheet(
            f"font-size: 12.5px; font-weight: {weight}; color: {title_color};"
            " background: transparent;"
        )
        self.meta_label.setStyleSheet(
            f"font-size: 11px; color: {p.text_muted}; background: transparent;"
        )

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hovered = True
        self._apply_visual_state()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hovered = False
        self._apply_visual_state()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.flash_clicked()
            self.row_clicked.emit(self._conversation_id)
        super().mousePressEvent(event)

    def _emit_menu(self) -> None:
        self.flash_clicked()
        self.menu_requested.emit(self._conversation_id, self.more_button)


class _AttachPlusButton(QPushButton):
    """Compact '+' button that shows 'Add file' just below after a brief hover delay."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("+", parent)
        self.setObjectName("searchAttachPlusButton")
        self.setAccessibleName("Add file")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(28, 28)
        self.setStyleSheet(
            "QPushButton {"
            " border: 1px solid rgba(148, 163, 184, 0.30);"
            " border-radius: 6px;"
            " font-size: 16px;"
            " font-weight: 700;"
            " padding: 0;"
            " background: rgba(15, 23, 42, 0.45);"
            " color: #E2E8F0;"
            "}"
            "QPushButton:hover {"
            " border: 1px solid #38BDF8;"
            " background: rgba(56, 189, 248, 0.22);"
            " color: #FFFFFF;"
            "}"
            "QPushButton:pressed {"
            " background: rgba(56, 189, 248, 0.36);"
            " color: #FFFFFF;"
            "}"
        )

        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(900)
        self._hover_timer.timeout.connect(self._show_add_file_hint)

        self._hint_popup = QLabel("Add file", None, Qt.WindowType.ToolTip)
        self._hint_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._hint_popup.setStyleSheet(
            "QLabel {"
            " background-color: #0F172A;"
            " color: #F8FAFC;"
            " border: 1px solid #38BDF8;"
            " border-radius: 6px;"
            " padding: 4px 8px;"
            " font-size: 11px;"
            " font-weight: 600;"
            "}"
        )
        self._hint_popup.hide()
        self.clicked.connect(self._hide_add_file_hint)

    def _show_add_file_hint(self) -> None:
        if not self.isVisible() or not self.underMouse():
            return
        self._hint_popup.adjustSize()
        below_pos = self.mapToGlobal(self.rect().bottomLeft())
        self._hint_popup.move(below_pos.x(), below_pos.y() + 4)
        self._hint_popup.show()

    def _hide_add_file_hint(self) -> None:
        self._hover_timer.stop()
        self._hint_popup.hide()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hover_timer.start(900)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hide_add_file_hint()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hide_add_file_hint()
        super().hideEvent(event)


class ConversationSidebar(QWidget):
    """Sidebar grouping conversations into Pinned, Recent Chats, Projects, Locked, and Archived."""

    conversation_selected = Signal(object)
    new_conversation_requested = Signal()
    delete_conversation_requested = Signal(object)
    search_requested = Signal(str)
    conversation_renamed = Signal(object, str)
    conversation_meta_changed = Signal(object)
    conversation_shared = Signal(object, str)
    project_selected = Signal(str)
    attach_file_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        meta_file: Path | None = None,
    ) -> None:
        super().__init__(parent)
        default_dir = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AURA AI"
        )
        self._meta_file = meta_file or (default_dir / "conversation_ui_meta.json")
        self._conversations: dict[UUID, ConversationRecord] = {}
        self._ordered_ids: list[UUID] = []
        self._meta_by_id: dict[UUID, ConversationUiMeta] = {}
        self._projects: list[str] = []

        self._recent_preview_limit: int = 5
        self._show_all_recent: bool = False
        self._active_id: UUID | None = None
        self._load_meta()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self._studio_mode: bool = False
        self._header_container = QWidget(self)
        header = QHBoxLayout(self._header_container)
        header.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Conversations")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._new_button = QPushButton("+ New")
        self._new_button.setProperty("role", "primary")
        self._new_button.clicked.connect(self.new_conversation_requested.emit)
        header.addWidget(self._new_button)
        layout.addWidget(self._header_container)

        self._filter_container = QWidget(self)
        filter_row = QHBoxLayout(self._filter_container)
        filter_row.setContentsMargins(0, 0, 0, 0)
        self._view_filter = QComboBox()
        self._view_filter.addItem("Active Chats", "active")
        self._view_filter.addItem("Archived Chats", "archived")
        self._view_filter.addItem("All Chats", "all")
        self._view_filter.currentIndexChanged.connect(lambda _idx: self._rebuild_list())
        filter_row.addWidget(self._view_filter, 1)

        self._project_filter = QComboBox()
        self._project_filter.addItem("All Projects", "")
        for proj in self._projects:
            self._project_filter.addItem(f"📁 {proj}", proj)
        self._project_filter.currentIndexChanged.connect(self._on_project_combo_changed)
        filter_row.addWidget(self._project_filter, 1)
        layout.addWidget(self._filter_container)

        self._search_container = QWidget(self)
        search_row = QHBoxLayout(self._search_container)
        search_row.setContentsMargins(0, 0, 0, 0)
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search messages...")
        self._search_input.returnPressed.connect(self._emit_search)
        search_row.addWidget(self._search_input, 1)

        self._search_button = QPushButton("Find")
        self._search_button.clicked.connect(self._emit_search)
        search_row.addWidget(self._search_button)

        self._attach_file_button = _AttachPlusButton(self)
        self._attach_file_button.clicked.connect(self.attach_file_requested.emit)
        search_row.addWidget(self._attach_file_button)
        layout.addWidget(self._search_container)

        # Pinned section (shown whenever pinned conversations exist)
        self._pinned_header = QLabel("Pinned")
        self._pinned_header.setStyleSheet(
            "font-size: 10.5px; font-weight: 700; letter-spacing: 0.7px; color: #6E8091;"
        )
        self._pinned_header.setVisible(False)
        layout.addWidget(self._pinned_header)

        self._pinned_list = self._make_conv_list_widget(max_height=130)
        self._pinned_list.setVisible(False)
        layout.addWidget(self._pinned_list)

        # Recent Chats section
        self._recent_header = QLabel("Recent Chats")
        self._recent_header.setStyleSheet(
            "font-size: 10.5px; font-weight: 700; letter-spacing: 0.7px; color: #6E8091;"
        )
        layout.addWidget(self._recent_header)

        self._list_widget = self._make_conv_list_widget()
        self._list_widget.setSizeAdjustPolicy(QListWidget.SizeAdjustPolicy.AdjustIgnored)
        layout.addWidget(self._list_widget, 0)

        self._show_more_button = QPushButton("Show more")
        self._show_more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._show_more_button.setVisible(False)
        self._show_more_button.setStyleSheet(
            "QPushButton {"
            " border: 1px solid rgba(148, 163, 184, 0.25);"
            " border-radius: 6px;"
            " padding: 4px 10px;"
            " font-size: 11px;"
            " font-weight: 600;"
            " color: #475569;"
            " background: transparent;"
            "}"
            "QPushButton:hover {"
            " border: 1px solid #38BDF8;"
            " color: #F8FAFC;"
            " background: rgba(56, 189, 248, 0.14);"
            "}"
        )
        self._show_more_button.clicked.connect(self.toggle_show_more_recent)
        layout.addWidget(self._show_more_button)

        # Projects section
        self._projects_header_widget = QWidget(self)
        projects_header_row = QHBoxLayout(self._projects_header_widget)
        projects_header_row.setContentsMargins(0, 0, 0, 0)
        projects_header = QLabel("Projects")
        projects_header.setStyleSheet(
            "font-size: 10.5px; font-weight: 700; letter-spacing: 0.7px; color: #6E8091;"
        )
        projects_header_row.addWidget(projects_header)
        projects_header_row.addStretch(1)

        self._add_project_button = QPushButton("+ Project")
        self._add_project_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_project_button.setStyleSheet(
            "QPushButton {"
            " border: 1px solid rgba(148, 163, 184, 0.25); border-radius: 5px;"
            " padding: 2px 8px; font-size: 11px; font-weight: 600;"
            "}"
            "QPushButton:hover {"
            " border: 1px solid #10B981; background: rgba(16, 185, 129, 0.16);"
            "}"
        )
        self._add_project_button.clicked.connect(self.create_project)
        projects_header_row.addWidget(self._add_project_button)
        layout.addWidget(self._projects_header_widget)

        self._projects_list = QListWidget()
        self._projects_list.setMaximumHeight(112)
        self._projects_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self._projects_list.setStyleSheet(
            "QListWidget { border-radius: 8px; padding: 2px; }"
            "QListWidget::item { padding: 5px 8px; border-radius: 6px; }"
            "QListWidget::item:hover {"
            " background: rgba(148, 163, 184, 0.14); color: #F8FAFC;"
            "}"
            "QListWidget::item:selected {"
            " background: rgba(56, 189, 248, 0.20); color: #FFFFFF;"
            "}"
        )
        self._projects_list.itemClicked.connect(self._on_project_item_clicked)
        layout.addWidget(self._projects_list, 1)

        # Locked Chats section (shown whenever locked conversations exist)
        self._locked_header = QLabel("Locked Chats")
        self._locked_header.setStyleSheet(
            "font-size: 11px; font-weight: 700; letter-spacing: 0.4px; color: #FBBF24;"
        )
        self._locked_header.setVisible(False)
        layout.addWidget(self._locked_header)

        self._locked_list = self._make_conv_list_widget(max_height=120)
        self._locked_list.setVisible(False)
        layout.addWidget(self._locked_list)

        # Archived Chats section (shown whenever archived conversations exist)
        self._archived_header = QLabel("Archived Chats")
        self._archived_header.setStyleSheet(
            "font-size: 11px; font-weight: 700; letter-spacing: 0.4px; color: #475569;"
        )
        self._archived_header.setVisible(False)
        layout.addWidget(self._archived_header)

        self._archived_list = self._make_conv_list_widget(max_height=120)
        self._archived_list.setVisible(False)
        layout.addWidget(self._archived_list)

        layout.addStretch(1)

        footer = QHBoxLayout()
        self._count_label = QLabel("0 conversations")
        self._count_label.setProperty("role", "muted")
        footer.addWidget(self._count_label)
        footer.addStretch(1)
        layout.addLayout(footer)

        self._selected_project: str = ""
        self._rebuild_projects_list()

    def set_studio_mode(self, enabled: bool) -> None:
        """Compact Studio sidebar mode for embedding inside the unified left rail."""
        self._studio_mode = enabled
        for attr in ("_header_container", "_filter_container", "_search_container"):
            widget = getattr(self, attr, None)
            if widget is not None:
                widget.setVisible(not enabled)
        if enabled:
            self.layout().setContentsMargins(8, 6, 8, 4)
            self.layout().setSpacing(5)
            self._pinned_header.setText("PINNED")
            self._recent_header.setText("RECENT THREADS")
            self._projects_header_widget.setVisible(False)
            self._projects_list.setVisible(False)
            self._count_label.setVisible(False)
            for lw in self._all_conv_lists():
                lw.setAlternatingRowColors(False)
                lw.setStyleSheet(
                    "QListWidget { background: transparent; border: none; padding: 0px; }"
                )
        else:
            self.layout().setContentsMargins(8, 8, 8, 8)
            self.layout().setSpacing(6)
            self._pinned_header.setText("Pinned")
            self._recent_header.setText("Recent Chats")
            self._projects_header_widget.setVisible(True)
            self._projects_list.setVisible(True)
            self._count_label.setVisible(True)

    def _make_conv_list_widget(self, *, max_height: int | None = None) -> QListWidget:
        widget = QListWidget()
        widget.setAlternatingRowColors(True)
        widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        widget.customContextMenuRequested.connect(
            lambda pos, lw=widget: self._on_context_menu(lw, pos)
        )
        widget.currentItemChanged.connect(self._on_current_item_changed)
        if max_height is not None:
            widget.setMaximumHeight(max_height)
        return widget

    def _all_conv_lists(self) -> tuple[QListWidget, ...]:
        return (
            self._pinned_list,
            self._list_widget,
            self._locked_list,
            self._archived_list,
        )

    def _load_meta(self) -> None:
        if not self._meta_file.exists():
            return
        try:
            payload = json.loads(self._meta_file.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        raw_projects = payload.get("projects")
        if isinstance(raw_projects, list):
            self._projects = [str(p).strip() for p in raw_projects if str(p).strip()]
        raw_convs = payload.get("conversations")
        if isinstance(raw_convs, dict):
            for k, v in raw_convs.items():
                try:
                    uid = UUID(str(k))
                except ValueError:
                    continue
                meta = ConversationUiMeta.from_dict(v)
                self._meta_by_id[uid] = meta
                if meta.project and meta.project not in self._projects:
                    self._projects.append(meta.project)

    def _save_meta(self) -> None:
        try:
            self._meta_file.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "projects": sorted(set(self._projects), key=str.lower),
                "conversations": {
                    str(uid): meta.to_dict()
                    for uid, meta in self._meta_by_id.items()
                    if (
                        meta.custom_title
                        or meta.project
                        or meta.pinned
                        or meta.locked
                        or meta.archived
                    )
                },
            }
            self._meta_file.write_text(
                json.dumps(data, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except Exception as exc:
            _log.debug("Failed to persist sidebar metadata: %s", exc)

    def select_project(self, project_name: str) -> None:
        """Select a project and refresh sidebar project/session lists."""
        if hasattr(self, "_selected_project"):
            self._selected_project = project_name
        if hasattr(self, "_rebuild_projects_list"):
            self._rebuild_projects_list()
        if hasattr(self, "_rebuild_list"):
            self._rebuild_list()

    def _sync_project_filter(self) -> None:
        self._project_filter.blockSignals(True)
        try:
            self._project_filter.clear()
            self._project_filter.addItem("All Projects", "")
            for proj in sorted(set(self._projects), key=str.lower):
                self._project_filter.addItem(f"📁 {proj}", proj)
            idx = self._project_filter.findData(self._selected_project)
            self._project_filter.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._project_filter.blockSignals(False)

    def _rebuild_projects_list(self) -> None:
        counts: dict[str, int] = {}
        for cid in self._ordered_ids:
            if cid not in self._conversations:
                continue
            meta = self._meta_by_id.get(cid)
            if meta and meta.project:
                counts[meta.project] = counts.get(meta.project, 0) + 1

        sorted_projects = sorted(set(self._projects) | set(counts.keys()), key=str.lower)

        self._projects_list.blockSignals(True)
        try:
            self._projects_list.clear()
            all_item = QListWidgetItem(f"📁 All Projects ({len(self._ordered_ids)})")
            all_item.setData(_PROJECT_NAME_ROLE, "")
            self._projects_list.addItem(all_item)
            if self._selected_project == "":
                self._projects_list.setCurrentRow(0)

            for proj in sorted_projects:
                p_item = QListWidgetItem(f"📁 {proj} ({counts.get(proj, 0)})")
                p_item.setData(_PROJECT_NAME_ROLE, proj)
                p_item.setToolTip(f"Filter chats by project '{proj}'")
                self._projects_list.addItem(p_item)
                if self._selected_project == proj:
                    self._projects_list.setCurrentRow(self._projects_list.count() - 1)
        finally:
            self._projects_list.blockSignals(False)

    def create_project(self, project_name: str | None = None) -> str:
        """Create a new project entry in the Projects section."""
        if project_name is None:
            entered, ok = QInputDialog.getText(
                self,
                "New project",
                "Project name:",
                QLineEdit.EchoMode.Normal,
                "",
            )
            if not ok:
                return ""
            project_name = entered

        cleaned = " ".join(project_name.strip().split())
        if not cleaned:
            return ""
        if cleaned not in self._projects:
            self._projects.append(cleaned)
        self._selected_project = cleaned
        self._save_meta()
        self._sync_project_filter()
        self._rebuild_projects_list()
        self._rebuild_list()
        self.project_selected.emit(cleaned)
        return cleaned

    def _on_project_combo_changed(self, _idx: int) -> None:
        self._selected_project = str(self._project_filter.currentData() or "")
        self._rebuild_projects_list()
        self._rebuild_list()
        self.project_selected.emit(self._selected_project)

    def _on_project_item_clicked(self, item: QListWidgetItem) -> None:
        proj = str(item.data(_PROJECT_NAME_ROLE) or "")
        self._selected_project = proj
        self._sync_project_filter()
        self._rebuild_list()
        self.project_selected.emit(proj)

    def meta_for(self, conversation_id: UUID) -> ConversationUiMeta:
        return self._meta_by_id.setdefault(conversation_id, ConversationUiMeta())

    def display_title_for(self, conv: ConversationRecord) -> str:
        meta = self._meta_by_id.get(conv.conversation_id)
        if meta and meta.custom_title:
            return meta.custom_title
        return conv.title or "Untitled conversation"

    def is_locked(self, conversation_id: UUID) -> bool:
        meta = self._meta_by_id.get(conversation_id)
        return bool(meta and meta.locked)

    @property
    def active_conversation_id(self) -> UUID | None:
        """Return currently selected conversation UUID, if any."""
        return self._active_id

    @property
    def conversation_count(self) -> int:
        """Return number of conversations currently displayed in Recent Chats."""
        return self._list_widget.count()

    @property
    def pinned_count(self) -> int:
        """Return number of conversations currently displayed in Pinned."""
        return self._pinned_list.count()

    @property
    def locked_count(self) -> int:
        """Return number of conversations currently displayed in Locked Chats."""
        return self._locked_list.count()

    @property
    def archived_count(self) -> int:
        """Return number of conversations currently displayed in Archived Chats."""
        return self._archived_list.count()

    @property
    def project_count(self) -> int:
        """Return number of custom projects currently listed in the Projects section."""
        return len(set(self._projects))

    def _on_row_widget_clicked(self, conversation_id: UUID) -> None:
        self._active_id = conversation_id
        self._sync_row_selection_visuals(conversation_id)
        self.select_conversation(conversation_id)
        self._count_label.setToolTip(f"Selected conversation {conversation_id}")
        self.conversation_selected.emit(conversation_id)

    def _sync_row_selection_visuals(self, selected_id: UUID | None) -> None:
        for lw in self._all_conv_lists():
            for idx in range(lw.count()):
                item = lw.item(idx)
                widget = lw.itemWidget(item)
                if isinstance(widget, _ConversationRowWidget):
                    widget.set_selected(item.data(_CONV_ID_ROLE) == selected_id)

    def _emit_search(self) -> None:
        self.search_requested.emit(self._search_input.text().strip())

    def _request_delete_conversation(self, conversation_id: UUID) -> None:
        if self.is_locked(conversation_id):
            QMessageBox.information(
                self,
                "Conversation locked",
                "This conversation is locked. Open its '⋯' menu and choose 'Unlock' before "
                "deleting it.",
            )
            return
        self.delete_conversation_requested.emit(conversation_id)

    def _on_current_item_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        if current is None:
            return
        raw_id = current.data(_CONV_ID_ROLE)
        if isinstance(raw_id, UUID):
            self._active_id = raw_id
            self._sync_row_selection_visuals(raw_id)
            self.conversation_selected.emit(raw_id)

    def _on_context_menu(self, list_widget: QListWidget, pos) -> None:
        item = list_widget.itemAt(pos)
        if item is None:
            return
        raw_id = item.data(_CONV_ID_ROLE)
        if isinstance(raw_id, UUID):
            self.open_item_menu(raw_id, list_widget.mapToGlobal(pos))

    def _open_button_menu(self, conversation_id: UUID, button: QPushButton) -> None:
        anchor = button.mapToGlobal(button.rect().bottomRight())
        self.open_item_menu(conversation_id, anchor)

    def open_item_menu(self, conversation_id: UUID, global_pos) -> None:
        """Display the ChatGPT-style action menu for a conversation row."""
        conv = self._conversations.get(conversation_id)
        if conv is None:
            return
        meta = self.meta_for(conversation_id)

        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu {"
            " background-color: #0F172A;"
            " color: #E2E8F0;"
            " border: 1px solid rgba(148, 163, 184, 0.30);"
            " border-radius: 8px;"
            " padding: 6px;"
            " font-family: 'Segoe UI';"
            " font-size: 13px;"
            "}"
            "QMenu::item {"
            " padding: 7px 14px;"
            " border-radius: 6px;"
            " margin: 2px 0;"
            " background: transparent;"
            "}"
            "QMenu::item:hover,"
            "QMenu::item:selected {"
            " background-color: rgba(56, 189, 248, 0.22);"
            " color: #FFFFFF;"
            " border: 1px solid rgba(125, 211, 252, 0.45);"
            "}"
            "QMenu::item:disabled {"
            " color: #64748B;"
            " background: transparent;"
            "}"
            "QMenu::separator {"
            " height: 1px;"
            " background: rgba(148, 163, 184, 0.20);"
            " margin: 4px 6px;"
            "}"
        )

        rename_action = QAction("Rename", menu)
        rename_action.triggered.connect(lambda: self.rename_conversation(conversation_id))

        move_project_action = QAction("Move to project", menu)
        move_project_action.triggered.connect(
            lambda: self.move_conversation_to_project(conversation_id)
        )

        pin_action = QAction("Unpin" if meta.pinned else "Pin", menu)
        pin_action.triggered.connect(lambda: self.toggle_pin(conversation_id))

        share_action = QAction("Share", menu)
        share_action.triggered.connect(lambda: self.share_conversation(conversation_id))

        lock_action = QAction("Unlock" if meta.locked else "Lock", menu)
        lock_action.triggered.connect(lambda: self.toggle_lock(conversation_id))

        archive_action = QAction("Unarchive" if meta.archived else "Archive", menu)
        archive_action.triggered.connect(lambda: self.toggle_archive(conversation_id))

        delete_action = QAction("Delete", menu)
        delete_action.setEnabled(not meta.locked)
        delete_action.triggered.connect(lambda: self._request_delete_conversation(conversation_id))

        menu.addAction(rename_action)
        menu.addAction(move_project_action)
        menu.addAction(pin_action)
        menu.addAction(share_action)
        menu.addAction(lock_action)
        menu.addAction(archive_action)
        menu.addSeparator()
        menu.addAction(delete_action)

        for act in menu.actions():
            if not act.isSeparator() and act.isEnabled():
                act.hovered.connect(
                    lambda _a=act: menu.setCursor(Qt.CursorShape.PointingHandCursor)
                )
        menu.exec(global_pos)

    def rename_conversation(
        self,
        conversation_id: UUID,
        new_title: str | None = None,
    ) -> str | None:
        """Set or update the display name of an untitled or named conversation."""
        conv = self._conversations.get(conversation_id)
        if conv is None:
            return None
        meta = self.meta_for(conversation_id)
        current_name = self.display_title_for(conv)

        if new_title is None:
            entered, ok = QInputDialog.getText(
                self,
                "Name / Rename conversation",
                "Conversation name:",
                QLineEdit.EchoMode.Normal,
                current_name,
            )
            if not ok:
                return None
            new_title = entered

        cleaned = " ".join(new_title.strip().split())
        if not cleaned:
            return None

        meta.custom_title = cleaned
        self._save_meta()
        self._rebuild_list(select_id=conversation_id)
        self.conversation_renamed.emit(conversation_id, cleaned)
        self.conversation_meta_changed.emit(conversation_id)
        return cleaned

    def move_conversation_to_project(
        self,
        conversation_id: UUID,
        project_name: str | None = None,
    ) -> str:
        """Assign a conversation to a project group (or clear with empty string)."""
        if conversation_id not in self._conversations:
            return ""
        meta = self.meta_for(conversation_id)

        if project_name is None:
            choices = ["-- No Project (Clear) --"] + sorted(set(self._projects), key=str.lower)
            default_idx = 0
            if meta.project and meta.project in choices:
                default_idx = choices.index(meta.project)
            chosen, ok = QInputDialog.getItem(
                self,
                "Move to project",
                "Select a project or type a new project name:",
                choices,
                default_idx,
                True,
            )
            if not ok:
                return meta.project
            project_name = "" if chosen == "-- No Project (Clear) --" else chosen

        cleaned = " ".join(project_name.strip().split())
        meta.project = cleaned
        if cleaned and cleaned not in self._projects:
            self._projects.append(cleaned)
        self._save_meta()
        self._sync_project_filter()
        self._rebuild_projects_list()
        self._rebuild_list(select_id=conversation_id)
        self.conversation_meta_changed.emit(conversation_id)
        return cleaned

    def toggle_pin(self, conversation_id: UUID) -> bool:
        """Toggle pinned state for a conversation and place pinned chats in Pinned."""
        if conversation_id not in self._conversations:
            return False
        meta = self.meta_for(conversation_id)
        meta.pinned = not meta.pinned
        self._save_meta()
        self._rebuild_list(select_id=conversation_id)
        self.conversation_meta_changed.emit(conversation_id)
        return meta.pinned

    def toggle_lock(self, conversation_id: UUID) -> bool:
        """Toggle lock state protecting a conversation and listing it in Locked Chats."""
        if conversation_id not in self._conversations:
            return False
        meta = self.meta_for(conversation_id)
        meta.locked = not meta.locked
        self._save_meta()
        self._rebuild_list(select_id=conversation_id)
        self.conversation_meta_changed.emit(conversation_id)
        return meta.locked

    def toggle_archive(self, conversation_id: UUID) -> bool:
        """Toggle archived state for a conversation and place it in Archived Chats."""
        if conversation_id not in self._conversations:
            return False
        meta = self.meta_for(conversation_id)
        meta.archived = not meta.archived
        self._save_meta()
        self._rebuild_list(select_id=conversation_id)
        self.conversation_meta_changed.emit(conversation_id)
        return meta.archived

    def share_conversation(self, conversation_id: UUID) -> str:
        """Format conversation details and copy a shareable summary to the clipboard."""
        conv = self._conversations.get(conversation_id)
        if conv is None:
            return ""
        meta = self.meta_for(conversation_id)
        title = self.display_title_for(conv)
        lines = [
            f"# {title}",
            f"- Conversation ID: `{conv.conversation_id}`",
            f"- Messages: {conv.message_count}",
        ]
        if meta.project:
            lines.append(f"- Project: {meta.project}")
        if conv.summary:
            lines.extend(["", "## Summary", conv.summary.strip()])
        payload = "\n".join(lines)

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(payload)

        self.conversation_shared.emit(conversation_id, payload)
        QMessageBox.information(
            self,
            "Share ready",
            f"Copied a shareable summary of '{title}' to the clipboard.",
        )
        return payload

    def set_conversations(
        self,
        conversations: Sequence[ConversationRecord],
        *,
        select_id: UUID | None = None,
    ) -> None:
        """Replace displayed conversation list while preserving selection cleanly."""
        target_id = select_id if select_id is not None else self._active_id
        self._conversations = {c.conversation_id: c for c in conversations}
        self._ordered_ids = [c.conversation_id for c in conversations]
        self._rebuild_projects_list()
        self._rebuild_list(select_id=target_id)

    def _populate_list_widget(
        self,
        list_widget: QListWidget,
        entries: Sequence[_RowEntry],
        target_id: UUID | None,
    ) -> int:
        matched_row = -1
        list_widget.blockSignals(True)
        try:
            list_widget.clear()
            for row, entry in enumerate(entries):
                conv = entry.conv
                meta = entry.meta
                label = meta.custom_title or conv.title or "Untitled conversation"
                parts = [f"{conv.message_count} msg"]
                if meta.project:
                    parts.append(f"📁 {meta.project}")
                if meta.locked:
                    parts.append("Locked")
                if meta.archived:
                    parts.append("Archived")
                subtitle = " · ".join(parts)
                tooltip = f"{label} — {conv.message_count} messages"
                if meta.project:
                    tooltip += f" — Project: {meta.project}"

                item = QListWidgetItem(list_widget)
                item.setData(_CONV_ID_ROLE, conv.conversation_id)
                item.setToolTip(tooltip)

                row_widget = _ConversationRowWidget(
                    conversation_id=conv.conversation_id,
                    display_title=label,
                    subtitle_text=subtitle,
                    tooltip_text=tooltip,
                    is_pinned=meta.pinned,
                    is_locked=meta.locked,
                    is_archived=meta.archived,
                    parent=list_widget,
                )
                row_widget.set_selected(target_id is not None and conv.conversation_id == target_id)
                row_widget.menu_requested.connect(self._open_button_menu)
                row_widget.row_clicked.connect(self._on_row_widget_clicked)
                item.setSizeHint(row_widget.sizeHint())
                row_hint = row_widget.sizeHint()
                row_h = max(46, row_hint.height() + 4)
                row_widget.setMinimumHeight(row_h)
                item.setSizeHint(QSize(max(120, row_hint.width()), row_h))
                list_widget.setItemWidget(item, row_widget)

                if target_id is not None and conv.conversation_id == target_id:
                    matched_row = row

            if matched_row >= 0:
                list_widget.setCurrentRow(matched_row)
        finally:
            list_widget.blockSignals(False)
        return matched_row

    def toggle_show_more_recent(self) -> None:
        """Toggle between previewing top Recent Chats and showing all matching Recent Chats."""
        self._show_all_recent = not self._show_all_recent
        self._rebuild_list()

    @property
    def showing_all_recent(self) -> bool:
        """Return whether all matching Recent Chats are currently expanded."""
        return self._show_all_recent

    def _rebuild_list(self, *, select_id: UUID | None = None) -> None:
        target_id = select_id if select_id is not None else self._active_id
        view_mode = str(self._view_filter.currentData() or "active")
        selected_project = self._selected_project

        pinned_entries: list[_RowEntry] = []
        recent_entries: list[_RowEntry] = []
        locked_entries: list[_RowEntry] = []
        archived_entries: list[_RowEntry] = []

        for cid in self._ordered_ids:
            conv = self._conversations.get(cid)
            if conv is None:
                continue
            meta = self.meta_for(cid)
            if selected_project and meta.project != selected_project:
                continue

            entry = _RowEntry(conv=conv, meta=meta)
            if meta.pinned:
                pinned_entries.append(entry)
            if meta.locked:
                locked_entries.append(entry)
            if meta.archived:
                archived_entries.append(entry)

            if view_mode == "active" and meta.archived:
                continue
            if view_mode == "archived" and not meta.archived:
                continue
            if not meta.pinned:
                recent_entries.append(entry)

        has_pinned = len(pinned_entries) > 0
        self._pinned_header.setVisible(has_pinned)
        self._pinned_list.setVisible(has_pinned)
        self._populate_list_widget(self._pinned_list, pinned_entries, target_id)

        total_recent = len(recent_entries)
        has_extra_recent = total_recent > self._recent_preview_limit
        if has_extra_recent and not self._show_all_recent:
            displayed_recent = recent_entries[: self._recent_preview_limit]
            hidden_count = total_recent - len(displayed_recent)
            row_h = self._list_widget.sizeHintForRow(0)
            if row_h <= 0:
                row_h = 44
            self._list_widget.setMaximumHeight((row_h * len(displayed_recent)) + 10)
            self._show_more_button.setText(f"Show more (+{hidden_count} more)")
            self._show_more_button.setVisible(True)
        elif has_extra_recent and self._show_all_recent:
            displayed_recent = recent_entries
            self._list_widget.setMaximumHeight(16777215)
            self._show_more_button.setText("Show less")
            self._show_more_button.setVisible(True)
        else:
            displayed_recent = recent_entries
            self._list_widget.setMaximumHeight(16777215)
            self._show_more_button.setVisible(False)
        self._populate_list_widget(self._list_widget, displayed_recent, target_id)

        has_locked = len(locked_entries) > 0
        self._locked_header.setVisible(has_locked)
        self._locked_list.setVisible(has_locked)
        self._populate_list_widget(self._locked_list, locked_entries, target_id)

        has_archived = len(archived_entries) > 0
        self._archived_header.setVisible(has_archived)
        self._archived_list.setVisible(has_archived)
        self._populate_list_widget(self._archived_list, archived_entries, target_id)

        if target_id is not None and any(
            target_id == item.data(_CONV_ID_ROLE)
            for lw in self._all_conv_lists()
            for idx in range(lw.count())
            for item in [lw.item(idx)]
        ):
            self._active_id = target_id
        elif len(recent_entries) > 0:
            self._active_id = recent_entries[0].conv.conversation_id
        else:
            self._active_id = None

        self._sync_row_selection_visuals(self._active_id)

        total_visible = len(recent_entries) + len(pinned_entries)
        suffix = "conversation" if total_visible == 1 else "conversations"
        self._count_label.setText(f"{total_visible} {suffix}")
        for row in self.findChildren(_ConversationRowWidget):
            row.set_theme(getattr(self, "_is_dark", False))

    def select_conversation(self, conversation_id: UUID) -> bool:
        """Programmatically select a conversation across sidebar lists."""
        for lw in self._all_conv_lists():
            for idx in range(lw.count()):
                item = lw.item(idx)
                if item.data(_CONV_ID_ROLE) == conversation_id:
                    lw.setCurrentRow(idx)
                    self._active_id = conversation_id
                    self._sync_row_selection_visuals(conversation_id)
                    return True
        return False

    def clear_search(self) -> None:
        """Clear the sidebar search input."""
        self._search_input.clear()

    def apply_theme(self, is_dark: bool) -> None:
        """Apply cohesive Dark or Light theme colors across sidebar rows and controls."""
        self._is_dark = is_dark
        p = get_palette(is_dark)
        for row in self.findChildren(_ConversationRowWidget):
            row.set_theme(is_dark)
        show_more = getattr(self, "_show_more_btn", None)
        if show_more is not None:
            show_more.setStyleSheet(
                f"QPushButton {{ background: {p.surface_bg}; color: {p.text_secondary};"
                f" border: 1px solid {p.border}; border-radius: 7px; padding: 5px 10px;"
                f" font-size: 12px; font-weight: 600; }}"
                f"QPushButton:hover {{ background: {p.hover_bg}; color: {p.text_primary};"
                f" border-color: {p.border_strong}; }}"
            )
        projects_list = getattr(self, "_projects_list", None)
        if projects_list is not None:
            projects_list.setStyleSheet(
                f"QListWidget {{ background: {p.surface_bg}; color: {p.text_primary};"
                f" border: 1px solid {p.border}; border-radius: 8px; padding: 4px; }}"
                f"QListWidget::item {{ color: {p.text_primary}; padding: 6px 8px;"
                f" border-radius: 6px; }}"
                f"QListWidget::item:hover {{ background: {p.hover_bg}; }}"
                f"QListWidget::item:selected {{ background: {p.selected_bg};"
                f" color: {p.text_primary}; border: 1px solid {p.selected_border}; }}"
            )
