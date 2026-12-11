"""Chat workspace widget with streaming transcript, attachments, and mode toggle."""

import html
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from aura.ai.contracts import MessageRole
from aura.conversation.contracts import ConversationMessage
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

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[tuple[str, str]] = []
        self._streaming_index: int | None = None
        self._attachments: list[tuple[Path, str]] = []
        self._busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        header = QHBoxLayout()
        self._title_label = QLabel("New Conversation")
        self._title_label.setProperty("role", "title")
        header.addWidget(self._title_label)
        header.addStretch(1)

        mode_label = QLabel("Mode:")
        mode_label.setProperty("role", "muted")
        header.addWidget(mode_label)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Chat", "chat")
        self._mode_combo.addItem("Agent (Tools)", "agent")
        self._mode_combo.setVisible(False)

        self._chat_mode_btn = QPushButton("Chat")
        self._chat_mode_btn.setCheckable(True)
        self._chat_mode_btn.setChecked(True)
        self._chat_mode_btn.setProperty("role", "mode_toggle")

        self._agent_mode_btn = QPushButton("Agent (Tools)")
        self._agent_mode_btn.setCheckable(True)
        self._agent_mode_btn.setProperty("role", "mode_toggle")

        self._mode_button_group = QButtonGroup(self)
        self._mode_button_group.setExclusive(True)
        self._mode_button_group.addButton(self._chat_mode_btn, 0)
        self._mode_button_group.addButton(self._agent_mode_btn, 1)
        self._chat_mode_btn.clicked.connect(lambda: self.set_mode("chat"))
        self._agent_mode_btn.clicked.connect(lambda: self.set_mode("agent"))
        self._mode_combo.currentIndexChanged.connect(self._sync_mode_buttons_from_combo)

        header.addWidget(self._chat_mode_btn)
        header.addWidget(self._agent_mode_btn)
        layout.addLayout(header)

        self._transcript = QTextBrowser()
        self._transcript.setOpenExternalLinks(False)
        self._transcript.setReadOnly(True)
        layout.addWidget(self._transcript, 1)

        attach_row = QHBoxLayout()
        self._attachment_list = QListWidget()
        self._attachment_list.setMaximumHeight(56)
        self._attachment_list.setVisible(False)
        attach_row.addWidget(self._attachment_list, 1)

        self._clear_attachments_btn = QPushButton("Clear Files")
        self._clear_attachments_btn.setVisible(False)
        self._clear_attachments_btn.clicked.connect(self.clear_attachments)
        attach_row.addWidget(self._clear_attachments_btn)
        layout.addLayout(attach_row)

        self._input = _MessageInputEdit()
        self._input.setPlaceholderText("Ask AURA anything... (Ctrl+Enter to send)")
        self._input.setMaximumHeight(96)
        self._input.submit_shortcut.connect(self._on_send_clicked)
        layout.addWidget(self._input)

        self._voice_controls = VoiceControlsWidget()
        self._voice_controls.transcript_received.connect(self._append_voice_transcript)
        layout.addWidget(self._voice_controls)

        controls = QHBoxLayout()
        self._attach_button = QPushButton("Attach File")
        self._attach_button.clicked.connect(self._browse_attachment)
        controls.addWidget(self._attach_button)
        controls.addStretch(1)

        self._stop_button = QPushButton("Stop")
        self._stop_button.setProperty("role", "danger")
        self._stop_button.setEnabled(False)
        self._stop_button.clicked.connect(self.cancel_requested.emit)
        controls.addWidget(self._stop_button)

        self._send_button = QPushButton("Send")
        self._send_button.setProperty("role", "primary")
        self._send_button.clicked.connect(self._on_send_clicked)
        controls.addWidget(self._send_button)
        layout.addLayout(controls)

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
        raw_text = self._input.toPlainText().strip()
        if not raw_text and not self._attachments:
            return

        composed = compose_prompt_with_attachments(raw_text, self._attachments)
        attached_paths = self.attached_paths
        self._input.clear()
        self.clear_attachments()
        self.send_requested.emit(composed, self.current_mode, attached_paths)

    def set_messages(self, messages: Sequence[ConversationMessage]) -> None:
        """Render persisted conversation history into the transcript."""
        self._streaming_index = None
        self._entries = []
        for msg in messages:
            speaker = "You" if msg.role is MessageRole.USER else "AURA"
            self._entries.append((speaker, msg.content))
        self._render_transcript()

    def append_message(self, speaker: str, content: str) -> None:
        """Append one complete message bubble to the transcript."""
        self._entries.append((speaker, content))
        self._render_transcript()

    def begin_assistant_stream(self, speaker: str = "AURA") -> None:
        """Start a streaming assistant message slot."""
        self._entries.append((speaker, ""))
        self._streaming_index = len(self._entries) - 1
        self._render_transcript()

    def append_stream_delta(self, delta: str) -> None:
        """Append a streamed text token to the active assistant message."""
        if self._streaming_index is None:
            self.begin_assistant_stream()
        idx = self._streaming_index
        if idx is None:
            return
        speaker, existing = self._entries[idx]
        self._entries[idx] = (speaker, existing + delta)
        self._render_transcript()

    def finish_assistant_stream(self, final_text: str | None = None) -> None:
        """Finalize the active streaming slot cleanly."""
        if self._streaming_index is not None and final_text is not None:
            speaker, _ = self._entries[self._streaming_index]
            self._entries[self._streaming_index] = (speaker, final_text)
        self._streaming_index = None
        self._render_transcript()

    def abort_assistant_stream(self, notice: str = "[Generation cancelled]") -> None:
        """Mark an aborted streaming slot visibly without keeping dangling state."""
        if self._streaming_index is not None:
            speaker, existing = self._entries[self._streaming_index]
            updated = f"{existing}\n{notice}".strip()
            self._entries[self._streaming_index] = (speaker, updated)
        self._streaming_index = None
        self._render_transcript()

    def transcript_plain_text(self) -> str:
        """Return plain-text view of the rendered transcript."""
        return self._transcript.toPlainText()

    def _render_transcript(self) -> None:
        if not self._entries:
            self._transcript.setHtml(
                "<p style='color:#8896AB;'>Start a conversation or switch to "
                "<b>Agent (Tools)</b> mode to run policy-controlled tasks.</p>"
            )
            return

        blocks: list[str] = []
        for speaker, content in self._entries:
            escaped_speaker = html.escape(speaker)
            escaped_body = html.escape(content).replace("\n", "<br>")
            blocks.append(
                f"<div style='margin-bottom:10px;'>"
                f"<b>{escaped_speaker}:</b><br>{escaped_body}"
                f"</div>"
            )
        self._transcript.setHtml("".join(blocks))
        scrollbar = self._transcript.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())
