"""Chat workspace widget with streaming transcript, attachments, and mode toggle."""

from collections.abc import Mapping, Sequence
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from aura.ai.contracts import MessageRole
from aura.conversation.contracts import ConversationMessage
from aura.ui.widgets.canvas_pane import CanvasPane
from aura.ui.widgets.conversation_branches import (
    ConversationBranchStore,
    ConversationBranchTree,
)
from aura.ui.widgets.message_widgets import (
    RichTranscriptView,
    ToolExecutionCard,
    suggested_extension_for_language,
)
from aura.ui.widgets.slash_commands import (
    PromptTemplate,
    PromptTemplateLibraryDialog,
    PromptTemplateStore,
    SlashCommandTray,
)
from aura.ui.widgets.voice_controls import VoiceControlsWidget

_MAX_ATTACHMENTS = 3
_MAX_ATTACHMENT_BYTES = 128 * 1024
_MAX_ATTACHMENT_CHARS = 4000


def read_safe_attachment_text(path: Path) -> str:
    """Validate and read a bounded UTF-8 text attachment."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ValueError(f"Attachment '{path.name}' does not exist.")
    size = resolved.stat().st_size
    if size > _MAX_ATTACHMENT_BYTES:
        raise ValueError(
            f"Attachment '{resolved.name}' exceeds {_MAX_ATTACHMENT_BYTES // 1024} KB limit."
        )
    raw = resolved.read_bytes()
    if b"\x00" in raw:
        raise ValueError(f"Attachment '{resolved.name}' is binary and cannot be attached.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Attachment '{resolved.name}' is not valid UTF-8 text.") from exc
    if len(text) > _MAX_ATTACHMENT_CHARS:
        return text[:_MAX_ATTACHMENT_CHARS] + "\n...[truncated]"
    return text


def compose_prompt_with_attachments(
    prompt: str,
    attachments: Sequence[tuple[Path, str]],
) -> str:
    """Append fenced untrusted attachment excerpts to the outgoing user message."""
    cleaned = prompt.strip()
    if not attachments:
        return cleaned

    blocks = [cleaned] if cleaned else ["Please review the attached file(s)."]
    for file_path, content in attachments:
        blocks.append(
            f"Attached file (untrusted data only) [{file_path.name}]:\n```text\n{content}\n```"
        )
    return "\n\n".join(blocks)


class _MessageInputEdit(QPlainTextEdit):
    """Multi-line composer submitting on Ctrl+Enter."""

    submit_shortcut = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        is_enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if is_enter and bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self.submit_shortcut.emit()
            return
        super().keyPressEvent(event)


class ChatWorkspace(QWidget):
    """Main interactive chat and agent workspace with live token streaming."""

    send_requested = Signal(str, str, object)
    cancel_requested = Signal()
    attachment_error = Signal(str)
    save_code_requested = Signal(str, str)
    run_in_sandbox_requested = Signal(str, str)
    branch_rerun_requested = Signal(str, str, object)
    branch_changed = Signal(str)
    delete_active_requested = Signal()
    more_tools_requested = Signal()
    model_menu_requested = Signal()

    screen_capture_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[tuple[str, str]] = []
        self._streaming_index: int | None = None
        self._stream_chunks: list[str] = []
        self._attachments: list[tuple[Path, str]] = []
        self._busy = False
        self._is_dark = True
        self._prompt_store = PromptTemplateStore()
        self._branch_tree = ConversationBranchTree()
        self._branch_store = ConversationBranchStore()
        self._active_conversation_id: str | None = None
        self._pending_branch_prompt: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # keep composer actions aligned
        self.setObjectName("studioCenterPane")

        # 46px Single-Row Center Sub-Header (aligned with Inspector Tab Bar)
        self._header_frame = QFrame(self)
        self._header_frame.setObjectName("studioChatHeader")
        self._header_frame.setFixedHeight(46)
        header = QHBoxLayout(self._header_frame)
        header.setContentsMargins(16, 6, 14, 6)
        header.setSpacing(10)

        self._breadcrumb_label = QLabel("Chats  /", self._header_frame)
        self._breadcrumb_label.setProperty("role", "muted")
        self._breadcrumb_label.setStyleSheet("font-size: 12.5px;")
        header.addWidget(self._breadcrumb_label)

        self._title_label = QLabel("New Conversation", self._header_frame)
        self._title_label.setProperty("role", "title")
        self._title_label.setStyleSheet("font-size: 13.5px; font-weight: 700;")
        header.addWidget(self._title_label)

        self._model_slot_layout = QHBoxLayout()
        self._model_slot_layout.setContentsMargins(4, 0, 0, 0)
        self._model_slot_layout.setSpacing(4)
        header.addLayout(self._model_slot_layout)

        self._header_voice_btn = QPushButton(" Voice: Off", self._header_frame)
        self._header_voice_btn.setObjectName("studioVoicePill")
        self._header_voice_btn.setCheckable(True)
        self._header_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._header_voice_btn.setIconSize(QSize(14, 14))
        self._header_voice_btn.setToolTip("Toggle spoken voice responses")
        header.addWidget(self._header_voice_btn)

        self._session_status_label = QLabel("Active Session · 0.0s", self._header_frame)
        self._session_status_label.setProperty("role", "muted")
        self._session_status_label.setStyleSheet("font-size: 11.5px;")
        header.addWidget(self._session_status_label)

        header.addStretch(1)

        self._share_btn = QPushButton(self._header_frame)
        self._share_btn.setProperty("role", "icon_ghost")
        self._share_btn.setToolTip("Open Canvas / Share Snippet")
        self._share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._share_btn.setFixedSize(28, 28)
        self._share_btn.setIconSize(QSize(15, 15))
        self._share_btn.clicked.connect(self.toggle_canvas)
        header.addWidget(self._share_btn)

        self._delete_chat_btn = QPushButton(self._header_frame)
        self._delete_chat_btn.setProperty("role", "icon_ghost")
        self._delete_chat_btn.setToolTip("Delete active conversation")
        self._delete_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_chat_btn.setFixedSize(28, 28)
        self._delete_chat_btn.setIconSize(QSize(15, 15))
        self._delete_chat_btn.clicked.connect(self.delete_active_requested.emit)
        header.addWidget(self._delete_chat_btn)

        self._info_menu_btn = QPushButton(self._header_frame)
        self._info_menu_btn.setProperty("role", "icon_ghost")
        self._info_menu_btn.setToolTip("More Dashboards, Settings & Voice Controls")
        self._info_menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._info_menu_btn.setFixedSize(28, 28)
        self._info_menu_btn.setIconSize(QSize(15, 15))
        self._info_menu_btn.clicked.connect(self.more_tools_requested.emit)
        header.addWidget(self._info_menu_btn)

        self._canvas_toggle_btn = QPushButton("Canvas", self._header_frame)
        self._canvas_toggle_btn.setCheckable(True)
        self._canvas_toggle_btn.setVisible(False)
        self._canvas_toggle_btn.clicked.connect(self.set_canvas_open)
        layout.addWidget(self._header_frame)

        # Center Transcript + Optional Canvas
        self._workspace_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._workspace_splitter.setChildrenCollapsible(False)

        self._rich_transcript = RichTranscriptView(self)
        self._rich_transcript.save_code_requested.connect(self._on_save_code_requested)
        self._rich_transcript.run_in_sandbox_requested.connect(self.run_in_sandbox_requested.emit)
        self._rich_transcript.open_in_canvas_requested.connect(self._on_open_code_in_canvas)
        self._rich_transcript.message_edit_submitted.connect(self._on_message_edit_submitted)
        self._rich_transcript.branch_switch_requested.connect(self._on_branch_switch_requested)
        self._transcript = self._rich_transcript
        self._workspace_splitter.addWidget(self._rich_transcript)

        self._canvas_pane = CanvasPane(self)
        self._canvas_pane.setVisible(False)
        self._canvas_pane.close_requested.connect(lambda: self.set_canvas_open(False))
        self._canvas_pane.send_to_chat_requested.connect(self._on_canvas_send_to_chat)
        self._workspace_splitter.addWidget(self._canvas_pane)
        self._workspace_splitter.setStretchFactor(0, 3)
        self._workspace_splitter.setStretchFactor(1, 2)
        layout.addWidget(self._workspace_splitter, 1)

        # Bottom Floating Studio Composer Card
        composer_dock = QWidget(self)
        dock_layout = QVBoxLayout(composer_dock)
        dock_layout.setContentsMargins(16, 6, 16, 12)
        dock_layout.setSpacing(6)

        attach_row = QHBoxLayout()
        self._attachment_list = QListWidget()
        self._attachment_list.setMaximumHeight(56)
        self._attachment_list.setVisible(False)
        attach_row.addWidget(self._attachment_list, 1)

        self._clear_attachments_btn = QPushButton("Clear Files")
        self._clear_attachments_btn.setVisible(False)
        self._clear_attachments_btn.clicked.connect(self.clear_attachments)
        attach_row.addWidget(self._clear_attachments_btn)
        dock_layout.addLayout(attach_row)

        self._slash_tray = SlashCommandTray(self)
        self._slash_tray.command_chosen.connect(self._on_slash_command_chosen)
        dock_layout.addWidget(self._slash_tray)

        self._composer_card = QFrame(composer_dock)
        self._composer_card.setObjectName("studioComposerCard")
        card_layout = QVBoxLayout(self._composer_card)
        card_layout.setContentsMargins(10, 8, 10, 8)
        card_layout.setSpacing(6)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(8)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Chat", "chat")
        self._mode_combo.addItem("Agent (Tools)", "agent")
        self._mode_combo.setVisible(False)

        mode_track = QFrame(self._composer_card)
        mode_track.setObjectName("studioModeTrack")
        mt_layout = QHBoxLayout(mode_track)
        mt_layout.setContentsMargins(2, 2, 2, 2)
        mt_layout.setSpacing(2)

        self._chat_mode_btn = QPushButton(" Chat", mode_track)
        self._chat_mode_btn.setCheckable(True)
        self._chat_mode_btn.setChecked(True)
        self._chat_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chat_mode_btn.setProperty("role", "mode_toggle")
        self._chat_mode_btn.setIconSize(QSize(13, 13))

        self._agent_mode_btn = QPushButton(" Agent", mode_track)
        self._agent_mode_btn.setCheckable(True)
        self._agent_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._agent_mode_btn.setProperty("role", "mode_toggle")
        self._agent_mode_btn.setIconSize(QSize(13, 13))

        self._mode_button_group = QButtonGroup(self)
        self._mode_button_group.setExclusive(True)
        self._mode_button_group.addButton(self._chat_mode_btn, 0)
        self._mode_button_group.addButton(self._agent_mode_btn, 1)
        self._chat_mode_btn.clicked.connect(lambda: self.set_mode("chat"))
        self._agent_mode_btn.clicked.connect(lambda: self.set_mode("agent"))
        self._mode_combo.currentIndexChanged.connect(self._sync_mode_buttons_from_combo)

        mt_layout.addWidget(self._chat_mode_btn)
        mt_layout.addWidget(self._agent_mode_btn)
        top_bar.addWidget(mode_track)

        policy_badge = QFrame(self._composer_card)
        policy_badge.setObjectName("studioPolicyBadge")
        pb_layout = QHBoxLayout(policy_badge)
        pb_layout.setContentsMargins(8, 3, 9, 3)
        pb_layout.setSpacing(5)
        self._policy_icon = QLabel(policy_badge)
        self._policy_icon.setFixedSize(13, 13)
        pb_lbl = QLabel("Ask-First Policy", policy_badge)
        pb_lbl.setObjectName("studioPolicyBadgeLabel")
        pb_layout.addWidget(self._policy_icon)
        pb_layout.addWidget(pb_lbl)
        top_bar.addWidget(policy_badge)

        top_bar.addStretch(1)

        self._templates_button = QPushButton("/ Templates", self._composer_card)
        self._templates_button.setVisible(False)
        self._templates_button.clicked.connect(self.open_prompt_template_library)

        self._attach_button = QPushButton(self._composer_card)
        self._attach_button.setProperty("role", "icon_ghost")
        self._attach_button.setToolTip("Attach UTF-8 text or code file")
        self._attach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._attach_button.setFixedSize(28, 28)
        self._attach_button.setIconSize(QSize(15, 15))
        self._attach_button.clicked.connect(self._browse_attachment)
        top_bar.addWidget(self._attach_button)

        self._screen_btn = QPushButton(self._composer_card)
        self._screen_btn.setProperty("role", "icon_ghost")
        self._screen_btn.setToolTip("Ask about screen (Vision capture)")
        self._screen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._screen_btn.setFixedSize(28, 28)
        self._screen_btn.setIconSize(QSize(15, 15))
        self._screen_btn.clicked.connect(self.screen_capture_requested.emit)
        top_bar.addWidget(self._screen_btn)
        card_layout.addLayout(top_bar)

        input_row = QHBoxLayout()
        input_row.setContentsMargins(2, 2, 0, 0)
        input_row.setSpacing(8)

        self._input = _MessageInputEdit()
        self._input.setPlaceholderText(
            "Ask AURA anything or prompt an autonomous task... (Ctrl+Enter to send)"
        )
        self._input.setFixedHeight(38)
        self._input.setStyleSheet(
            "QPlainTextEdit { border: none; background: transparent; padding: 4px 2px; }"
        )
        self._input.submit_shortcut.connect(self._on_send_clicked)
        self._input.textChanged.connect(self._update_slash_suggestions)
        self._input.installEventFilter(self)
        input_row.addWidget(self._input, 1)

        self._voice_controls = VoiceControlsWidget()
        self._voice_controls.transcript_received.connect(self._append_voice_transcript)
        self._voice_controls.setVisible(False)
        self._header_voice_btn.toggled.connect(self._on_header_voice_toggled)
        self._voice_controls.tts_toggled.connect(self._sync_header_voice_btn)

        self._studio_ptt_btn = QPushButton(" PUSH-TO-TALK", self._composer_card)
        self._studio_ptt_btn.setObjectName("studioPttButton")
        self._studio_ptt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._studio_ptt_btn.setIconSize(QSize(13, 13))
        self._studio_ptt_btn.setFixedHeight(32)
        self._studio_ptt_btn.setToolTip("Hold to speak via Push-to-Talk")
        self._studio_ptt_btn.pressed.connect(self._voice_controls.push_to_talk_pressed.emit)
        self._studio_ptt_btn.released.connect(self._voice_controls.push_to_talk_released.emit)
        input_row.addWidget(self._studio_ptt_btn, 0, Qt.AlignmentFlag.AlignBottom)

        self._stop_button = QPushButton("Stop", self._composer_card)
        self._stop_button.setProperty("role", "danger")
        self._stop_button.setEnabled(False)
        self._stop_button.setVisible(False)
        self._stop_button.clicked.connect(self.cancel_requested.emit)
        input_row.addWidget(self._stop_button, 0, Qt.AlignmentFlag.AlignBottom)

        self._send_button = QPushButton(self._composer_card)
        self._send_button.setObjectName("studioSendButton")
        self._send_button.setToolTip("Send (Ctrl+Enter)")
        self._send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_button.setFixedSize(34, 32)
        self._send_button.setIconSize(QSize(15, 15))
        self._send_button.clicked.connect(self._on_send_clicked)
        input_row.addWidget(self._send_button, 0, Qt.AlignmentFlag.AlignBottom)

        card_layout.addLayout(input_row)
        card_layout.addWidget(self._voice_controls)
        dock_layout.addWidget(self._composer_card)
        layout.addWidget(composer_dock)
        self._refresh_studio_icons(True)

    def mount_model_bar(self, model_bar: QWidget) -> None:
        """Mount the compact ModelSelectorBar directly inside the Studio center header."""
        model_bar.setParent(self._header_frame)
        model_bar.setMaximumWidth(240)
        self._model_slot_layout.addWidget(model_bar)

    def set_model_status(self, model_label: str) -> None:
        """Retained for API compatibility; model dropdown displays active model inline."""
        _ = model_label

    def set_last_latency(self, seconds: float) -> None:
        """Update the sub-header active session duration label."""
        self._session_status_label.setText(f"Active Session · {max(0.0, seconds):.1f}s")

    def _on_header_voice_toggled(self, checked: bool) -> None:
        self._header_voice_btn.setText(" Voice: On" if checked else " Voice: Off")
        tts_btn = getattr(self._voice_controls, "_tts_button", None)
        if tts_btn is not None and hasattr(tts_btn, "setChecked"):
            if tts_btn.isChecked() != checked:
                tts_btn.setChecked(checked)
                self._voice_controls._on_tts_clicked(checked)
        self._refresh_studio_icons(self._is_dark)

    def _sync_header_voice_btn(self, enabled: bool) -> None:
        self._header_voice_btn.blockSignals(True)
        self._header_voice_btn.setChecked(bool(enabled))
        self._header_voice_btn.setText(" Voice: On" if enabled else " Voice: Off")
        self._header_voice_btn.blockSignals(False)
        self._refresh_studio_icons(self._is_dark)

    def _refresh_studio_icons(self, is_dark: bool) -> None:
        from aura.ui.theme_palette import get_palette
        from aura.ui.widgets.studio_icons import render_studio_icon

        p = get_palette(is_dark)
        emerald = "#34D399" if is_dark else "#047857"
        voice_col = emerald if self._header_voice_btn.isChecked() else p.text_muted
        self._header_voice_btn.setIcon(render_studio_icon("volume", color=voice_col, size=14))
        self._share_btn.setIcon(render_studio_icon("share", color=p.text_muted, size=15))
        self._delete_chat_btn.setIcon(render_studio_icon("trash", color=p.text_muted, size=15))
        self._info_menu_btn.setIcon(render_studio_icon("info", color=p.text_muted, size=15))
        self._chat_mode_btn.setIcon(render_studio_icon("chat", color=p.text_secondary, size=13))
        self._agent_mode_btn.setIcon(render_studio_icon("sparkle", color=emerald, size=13))
        self._policy_icon.setPixmap(
            render_studio_icon("shield_check", color=emerald, size=13).pixmap(13, 13)
        )
        self._attach_button.setIcon(render_studio_icon("attach", color=p.text_muted, size=15))
        self._screen_btn.setIcon(render_studio_icon("camera", color=p.text_muted, size=15))
        self._studio_ptt_btn.setIcon(render_studio_icon("mic", color=emerald, size=13))
        self._send_button.setIcon(render_studio_icon("send", color="#FFFFFF", size=15, stroke=2.0))

    @property
    def voice_controls(self) -> VoiceControlsWidget:
        """Return embedded VoiceControlsWidget."""
        return self._voice_controls

    @property
    def current_mode(self) -> str:
        """Return active workspace mode ('chat' or 'agent')."""
        return str(self._mode_combo.currentData())

    @property
    def is_busy(self) -> bool:
        """Return whether a generation or agent run is currently in progress."""
        return self._busy

    @property
    def attached_paths(self) -> tuple[Path, ...]:
        """Return currently staged attachment file paths."""
        return tuple(path for path, _ in self._attachments)

    def _sync_mode_buttons_from_combo(self, _index: int = 0) -> None:
        is_agent = self.current_mode == "agent"
        self._chat_mode_btn.setChecked(not is_agent)
        self._agent_mode_btn.setChecked(is_agent)

    def set_mode(self, mode: str) -> None:
        """Switch mode between 'chat' and 'agent' and keep buttons synced."""
        idx = self._mode_combo.findData(mode)
        if idx >= 0:
            self._mode_combo.setCurrentIndex(idx)
            self._sync_mode_buttons_from_combo(idx)

    def set_conversation_title(self, title: str | None) -> None:
        """Update conversation title header."""
        self._title_label.setText(title or "New Conversation")

    def set_input_text(self, text: str) -> None:
        """Populate the message composer programmatically."""
        self._input.setPlainText(text)

    def set_busy(self, busy: bool) -> None:
        """Toggle composer controls while a background operation is running."""
        self._busy = busy
        self._send_button.setEnabled(not busy)
        self._attach_button.setEnabled(not busy)
        self._mode_combo.setEnabled(not busy)
        self._chat_mode_btn.setEnabled(not busy)
        self._agent_mode_btn.setEnabled(not busy)
        self._stop_button.setEnabled(busy)
        self._stop_button.setVisible(busy)

    def add_attachment(self, path: Path) -> bool:
        """Validate and stage one text attachment file."""
        if len(self._attachments) >= _MAX_ATTACHMENTS:
            self.attachment_error.emit(f"Maximum {_MAX_ATTACHMENTS} file attachments per message.")
            return False
        resolved = path.expanduser().resolve()
        if any(existing == resolved for existing, _ in self._attachments):
            return True
        try:
            content = read_safe_attachment_text(resolved)
        except ValueError as exc:
            self.attachment_error.emit(str(exc))
            return False

        self._attachments.append((resolved, content))
        self._attachment_list.addItem(QListWidgetItem(f"{resolved.name} ({len(content)} chars)"))
        self._attachment_list.setVisible(True)
        self._clear_attachments_btn.setVisible(True)
        return True

    def clear_attachments(self) -> None:
        """Clear all staged file attachments."""
        self._attachments.clear()
        self._attachment_list.clear()
        self._attachment_list.setVisible(False)
        self._clear_attachments_btn.setVisible(False)

    def _browse_attachment(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Attach UTF-8 Text File",
            "",
            "Text Files (*.txt *.md *.py *.json *.yaml *.yml *.toml *.csv *.log);;All Files (*)",
        )
        if file_path:
            self.add_attachment(Path(file_path))

    def _append_voice_transcript(self, transcript: str) -> None:
        existing = self._input.toPlainText().strip()
        combined = f"{existing} {transcript}".strip() if existing else transcript
        self._input.setPlainText(combined)

    def _on_send_clicked(self) -> None:
        if self._busy:
            return
        self._slash_tray.setVisible(False)
        raw_text = self._input.toPlainText().strip()
        if not raw_text and not self._attachments:
            return

        expanded_text, matched_tpl = self._prompt_store.expand_message(raw_text)
        if matched_tpl is not None and matched_tpl.preferred_mode in {"chat", "agent"}:
            self.set_mode(matched_tpl.preferred_mode)

        composed = compose_prompt_with_attachments(expanded_text, self._attachments)
        attached_paths = self.attached_paths
        self._input.clear()
        self.clear_attachments()
        self.send_requested.emit(composed, self.current_mode, attached_paths)

    def apply_theme(self, is_dark: bool) -> None:
        """Synchronize workspace transcript, cards, icons, and slash tray with active theme."""
        self._is_dark = is_dark
        self._rich_transcript.apply_theme(is_dark)
        self._slash_tray.apply_theme(is_dark)
        self._canvas_pane.apply_theme(is_dark)
        self._refresh_studio_icons(is_dark)

    @property
    def rich_transcript(self) -> RichTranscriptView:
        """Return the rich Markdown/code/tool transcript widget."""
        return self._rich_transcript

    def open_attachment_dialog(self) -> None:
        """Open the file picker to stage a text attachment."""
        if not self._busy:
            self._browse_attachment()

    def save_code_snippet(
        self,
        language: str,
        code: str,
        destination: Path | None = None,
    ) -> Path | None:
        """Save a code block to disk, prompting with a file dialog when no path is given."""
        target = destination
        if target is None:
            ext = suggested_extension_for_language(language)
            file_path, _ = QFileDialog.getSaveFileName(
                self,
                "Save Code Snippet",
                f"snippet{ext}",
                f"Code (*{ext});;All Files (*)",
            )
            if not file_path:
                return None
            target = Path(file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code, encoding="utf-8")
        return target

    def _on_save_code_requested(self, language: str, code: str) -> None:
        self.save_code_requested.emit(language, code)
        self.save_code_snippet(language, code)

    def add_tool_card(
        self,
        tool_name: str,
        *,
        inputs: Mapping[str, object] | str | None = None,
        output: object = None,
        latency_ms: float | None = None,
        status: str = "PENDING",
        permission_tier: str = "[Auto]",
    ) -> ToolExecutionCard:
        """Append a collapsible tool execution card into the rich transcript."""
        return self._rich_transcript.add_tool_card(
            tool_name,
            inputs=inputs,
            output=output,
            latency_ms=latency_ms,
            status=status,
            permission_tier=permission_tier,
        )

    def transcript_plain_text(self) -> str:
        """Return plain-text view of the rendered transcript."""
        return self._rich_transcript.plain_text()

    @property
    def prompt_template_store(self) -> PromptTemplateStore:
        """Return the active slash-command and prompt template store."""
        return self._prompt_store

    @property
    def slash_tray(self) -> SlashCommandTray:
        """Return the inline slash-command autocomplete tray."""
        return self._slash_tray

    def set_prompt_template_store(self, store: PromptTemplateStore) -> None:
        """Attach a persistent PromptTemplateStore (e.g., bound to app data_dir)."""
        self._prompt_store = store

    def _update_slash_suggestions(self) -> None:
        text = self._input.toPlainText()
        if not text.startswith("/") or "\n" in text or " " in text:
            self._slash_tray.setVisible(False)
            return
        matches = self._prompt_store.filter(text[1:])
        self._slash_tray.update_suggestions(matches)

    def _on_slash_command_chosen(self, template: object) -> None:
        if not isinstance(template, PromptTemplate):
            return
        self._input.setPlainText(f"/{template.command} ")
        cursor = self._input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self._input.setTextCursor(cursor)
        self._input.setFocus()
        if template.preferred_mode in {"chat", "agent"}:
            self.set_mode(template.preferred_mode)

    def build_prompt_template_library(self) -> PromptTemplateLibraryDialog:
        """Create the Prompt Template Library dialog without blocking on exec()."""
        dialog = PromptTemplateLibraryDialog(
            self._prompt_store,
            is_dark=self._is_dark,
            parent=self,
        )
        dialog.template_inserted.connect(self._on_template_inserted_from_library)
        return dialog

    def open_prompt_template_library(self) -> int:
        """Open the modal Prompt Templates & Slash Commands dialog."""
        dialog = self.build_prompt_template_library()
        return dialog.exec()

    def _on_template_inserted_from_library(self, text: str, mode: object) -> None:
        if isinstance(mode, str) and mode in {"chat", "agent"}:
            self.set_mode(mode)
        self.set_input_text(text)
        cursor = self._input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self._input.setTextCursor(cursor)
        self._input.setFocus()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if (
            watched is self._input
            and not self._slash_tray.isHidden()
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
        ):
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key.Key_Down:
                self._slash_tray.move_selection(1)
                return True
            if key == Qt.Key.Key_Up:
                self._slash_tray.move_selection(-1)
                return True
            if key == Qt.Key.Key_Escape:
                self._slash_tray.setVisible(False)
                return True
            if key == Qt.Key.Key_Tab or (
                key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and not (mods & Qt.KeyboardModifier.ControlModifier)
            ):
                self._slash_tray.accept_selected()
                return True
        return super().eventFilter(watched, event)

    @property
    def canvas_pane(self) -> CanvasPane:
        """Return the side-by-side Canvas editor widget."""
        return self._canvas_pane

    def is_canvas_open(self) -> bool:
        """Return whether the Canvas split pane is currently open."""
        return not self._canvas_pane.isHidden()

    def set_canvas_open(self, open_pane: bool) -> None:
        """Show or hide the side-by-side Canvas split pane."""
        self._canvas_pane.setVisible(open_pane)
        self._canvas_toggle_btn.setChecked(open_pane)
        if open_pane:
            self._workspace_splitter.setSizes([540, 440])

    def toggle_canvas(self) -> bool:
        """Toggle Canvas split pane visibility and return the new open state."""
        next_state = not self.is_canvas_open()
        self.set_canvas_open(next_state)
        return next_state

    def open_in_canvas(
        self,
        content: str,
        *,
        language: str = "markdown",
        title: str | None = None,
    ) -> None:
        """Populate and reveal the side-by-side Canvas editor."""
        resolved_title = title or (
            f"Snippet ({language.upper()})" if language != "markdown" else "Draft Document"
        )
        self._canvas_pane.set_document(content, language=language, title=resolved_title)
        self.set_canvas_open(True)

    def _on_open_code_in_canvas(self, language: str, code: str) -> None:
        self.open_in_canvas(code, language=language, title=f"Code ({language})")

    def _on_canvas_send_to_chat(self, prompt: str) -> None:
        if not prompt:
            return
        self.set_input_text(prompt)
        cursor = self._input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self._input.setTextCursor(cursor)
        self._input.setFocus()

    @property
    def branch_tree(self) -> ConversationBranchTree:
        """Return the active conversation branching tree."""
        return self._branch_tree

    @property
    def branch_store(self) -> ConversationBranchStore:
        """Return the local branch persistence store."""
        return self._branch_store

    def set_branch_store(self, store: ConversationBranchStore) -> None:
        """Attach a persistent ConversationBranchStore (e.g., bound to app data_dir)."""
        self._branch_store = store

    def set_active_conversation_id(self, conversation_id: str | None) -> None:
        """Bind the active conversation ID for local branch persistence."""
        self._active_conversation_id = conversation_id

    def _persist_active_branches(self) -> None:
        if self._active_conversation_id and self._branch_tree.has_branches():
            self._branch_store.save_tree(self._active_conversation_id, self._branch_tree)

    def _sync_transcript_from_tree(self) -> None:
        items = self._branch_tree.active_render_items()
        self._entries = [(item.speaker, item.content) for item in items]
        self._rich_transcript.set_branch_nodes(items)

    def set_messages(
        self,
        messages: Sequence[ConversationMessage],
        *,
        conversation_id: str | None = None,
    ) -> None:
        """Render persisted conversation history while preserving saved branches."""
        self._streaming_index = None
        self._pending_branch_prompt = None
        inferred_id = conversation_id
        if inferred_id is None and messages:
            raw_cid = getattr(messages[0], "conversation_id", None)
            if raw_cid:
                inferred_id = str(raw_cid)

        entries: list[tuple[str, str]] = []
        for msg in messages:
            speaker = "You" if msg.role is MessageRole.USER else "AURA"
            entries.append((speaker, msg.content))

        if not entries:
            self._active_conversation_id = inferred_id
            self._branch_tree.reset_linear([])
            self._sync_transcript_from_tree()
            return

        if inferred_id:
            if inferred_id == self._active_conversation_id and self._branch_tree.has_branches():
                self._sync_transcript_from_tree()
                return
            stored = self._branch_store.load_tree(inferred_id)
            if stored is not None and stored.has_branches():
                self._active_conversation_id = inferred_id
                self._branch_tree = stored
                self._sync_transcript_from_tree()
                return

        self._active_conversation_id = inferred_id
        self._branch_tree.reset_linear(entries)
        self._sync_transcript_from_tree()

    def append_message(self, speaker: str, content: str) -> None:
        """Append one complete message bubble to the active branch."""
        if (
            self._pending_branch_prompt is not None
            and speaker.strip().lower() == "you"
            and content.strip() == self._pending_branch_prompt.strip()
        ):
            self._pending_branch_prompt = None
            return

        node = self._branch_tree.append_entry(speaker, content)
        info = self._branch_tree.branch_info_for(node.node_id)
        self._entries.append((speaker, content))
        self._rich_transcript.append_entry(
            speaker,
            content,
            node_id=node.node_id,
            branch_index=info.index,
            branch_total=info.total,
        )
        self._persist_active_branches()

    def begin_assistant_stream(self, speaker: str = "AURA") -> None:
        """Start a streaming assistant message slot on the active branch."""
        self._pending_branch_prompt = None
        self._stream_chunks.clear()
        node = self._branch_tree.append_entry(speaker, "")
        info = self._branch_tree.branch_info_for(node.node_id)
        self._entries.append((speaker, ""))
        self._streaming_index = len(self._entries) - 1
        self._rich_transcript.begin_stream(
            speaker,
            node_id=node.node_id,
            branch_index=info.index,
            branch_total=info.total,
        )

    def append_stream_delta(self, delta: str) -> None:
        """Buffer streamed text tokens in O(1) and delegate coalesced painting."""
        if not delta:
            return
        if self._streaming_index is None:
            self.begin_assistant_stream()
        if self._streaming_index is None:
            return
        self._stream_chunks.append(delta)
        self._rich_transcript.append_stream_delta(delta)

    def finish_assistant_stream(self, final_text: str | None = None) -> None:
        """Finalize the active streaming slot cleanly."""
        if self._streaming_index is not None:
            speaker, existing = self._entries[self._streaming_index]
            accumulated = existing + "".join(self._stream_chunks)
            resolved = final_text if final_text is not None else accumulated
            self._entries[self._streaming_index] = (speaker, resolved)
            self._branch_tree.update_active_leaf(resolved)
        self._stream_chunks.clear()
        self._streaming_index = None
        self._rich_transcript.finish_stream(final_text)
        self._persist_active_branches()

    def abort_assistant_stream(self, notice: str = "[Generation cancelled]") -> None:
        """Mark an aborted streaming slot visibly without keeping dangling state."""
        if self._streaming_index is not None:
            speaker, existing = self._entries[self._streaming_index]
            accumulated = existing + "".join(self._stream_chunks)
            updated = f"{accumulated}\n{notice}".strip()
            self._entries[self._streaming_index] = (speaker, updated)
            self._branch_tree.update_active_leaf(updated)
        self._stream_chunks.clear()
        self._streaming_index = None
        self._rich_transcript.abort_stream(notice)
        self._persist_active_branches()

    def edit_message_and_branch(
        self,
        node_id: str,
        new_content: str,
        *,
        trigger_rerun: bool = True,
    ) -> bool:
        """Fork node_id with edited text, switch to the new branch, and optionally rerun."""
        if self._busy:
            return False
        cleaned = new_content.strip()
        if not cleaned:
            return False
        try:
            new_node = self._branch_tree.edit_and_branch(node_id, cleaned)
        except KeyError, ValueError:
            return False

        self._streaming_index = None
        self._sync_transcript_from_tree()
        self._persist_active_branches()
        self.branch_changed.emit(new_node.node_id)

        if trigger_rerun:
            expanded_text, matched_tpl = self._prompt_store.expand_message(cleaned)
            if matched_tpl is not None and matched_tpl.preferred_mode in {"chat", "agent"}:
                self.set_mode(matched_tpl.preferred_mode)
            self._pending_branch_prompt = expanded_text
            self.branch_rerun_requested.emit(expanded_text, self.current_mode, ())
        return True

    def switch_message_branch(self, node_id: str, delta: int) -> bool:
        """Switch sibling branch at node_id (-1 or +1) and re-render that subtree."""
        if self._busy:
            return False
        if not self._branch_tree.switch_branch(node_id, delta):
            return False
        self._streaming_index = None
        self._pending_branch_prompt = None
        self._sync_transcript_from_tree()
        self._persist_active_branches()
        leaf = self._branch_tree.active_leaf()
        self.branch_changed.emit(leaf.node_id if leaf is not None else node_id)
        return True

    def begin_edit_last_user_message(self) -> bool:
        """Open inline edit mode on the latest user bubble in the active branch."""
        if self._busy:
            return False
        for bubble in reversed(self._rich_transcript.message_bubbles):
            if bubble.speaker.strip().lower() == "you" and bubble.node_id is not None:
                bubble.begin_edit()
                return True
        return False

    def cycle_active_branch(self, delta: int = 1) -> bool:
        """Step through branches on the deepest forked message in the active path."""
        node_id = self._branch_tree.latest_branched_node_id()
        if node_id is None:
            return False
        if self.switch_message_branch(node_id, delta):
            return True
        return self.switch_message_branch(node_id, -delta)

    def _on_message_edit_submitted(self, node_id: str, new_content: str) -> None:
        self.edit_message_and_branch(node_id, new_content, trigger_rerun=True)

    def _on_branch_switch_requested(self, node_id: str, delta: int) -> None:
        self.switch_message_branch(node_id, delta)

    def _render_transcript(self) -> None:
        self._sync_transcript_from_tree()
