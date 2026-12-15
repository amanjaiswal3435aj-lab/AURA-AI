"""Side-by-side Canvas editor with live Markdown/code preview and export."""

from __future__ import annotations

import html
from pathlib import Path

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from aura.ui.theme_palette import get_palette
from aura.ui.widgets.message_widgets import (
    _CodeSyntaxHighlighter,
    markdown_to_safe_html,
    suggested_extension_for_language,
)

CANVAS_LANGUAGES: tuple[str, ...] = (
    "markdown",
    "python",
    "javascript",
    "typescript",
    "json",
    "html",
    "css",
    "sql",
    "powershell",
    "bash",
    "yaml",
    "text",
)


class CanvasPane(QFrame):
    """Toggleable side-by-side editor for long-form Markdown docs and code."""

    close_requested = Signal()
    send_to_chat_requested = Signal(str)
    exported = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("canvasPane")
        self._is_dark = False
        self._highlighter: _CodeSyntaxHighlighter | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        # Row 1: Title, Language selector, Close button
        top_row = QHBoxLayout()
        top_row.setSpacing(6)

        self._title_edit = QLineEdit("Untitled Document", self)
        self._title_edit.setObjectName("canvasTitleEdit")
        self._title_edit.setPlaceholderText("Document title...")
        top_row.addWidget(self._title_edit, 1)

        self._lang_combo = QComboBox(self)
        self._lang_combo.setObjectName("canvasLanguageCombo")
        for lang in CANVAS_LANGUAGES:
            self._lang_combo.addItem(lang.upper(), lang)
        self._lang_combo.currentIndexChanged.connect(self._on_language_changed)
        top_row.addWidget(self._lang_combo)

        self._close_btn = QPushButton("Close", self)
        self._close_btn.setToolTip("Hide Canvas split pane")
        self._close_btn.clicked.connect(self.close_requested.emit)
        top_row.addWidget(self._close_btn)
        root.addLayout(top_row)

        # Row 2: Edit / Preview mode switch + Export / Copy / Send to Chat
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)

        self._edit_mode_btn = QPushButton("Edit", self)
        self._edit_mode_btn.setCheckable(True)
        self._edit_mode_btn.setChecked(True)
        self._edit_mode_btn.setProperty("role", "mode_toggle")
        self._edit_mode_btn.clicked.connect(lambda: self.set_view_mode("edit"))
        toolbar.addWidget(self._edit_mode_btn)

        self._preview_mode_btn = QPushButton("Preview", self)
        self._preview_mode_btn.setCheckable(True)
        self._preview_mode_btn.setProperty("role", "mode_toggle")
        self._preview_mode_btn.clicked.connect(lambda: self.set_view_mode("preview"))
        toolbar.addWidget(self._preview_mode_btn)

        toolbar.addStretch(1)

        self._copy_btn = QPushButton("Copy", self)
        self._copy_btn.clicked.connect(self.copy_content)
        toolbar.addWidget(self._copy_btn)

        self._export_btn = QPushButton("Export", self)
        self._export_btn.clicked.connect(self._browse_export)
        toolbar.addWidget(self._export_btn)

        self._send_btn = QPushButton("Send to Chat", self)
        self._send_btn.setProperty("role", "primary")
        self._send_btn.setToolTip("Stage this canvas content in the chat input")
        self._send_btn.clicked.connect(self.send_to_chat)
        toolbar.addWidget(self._send_btn)
        root.addLayout(toolbar)

        # Body stack: Edit pane + Live Preview pane
        self._stack = QStackedWidget(self)

        self._editor = QPlainTextEdit(self)
        self._editor.setObjectName("canvasEditor")
        self._editor.setPlaceholderText(
            "Write Markdown notes, plans, or code side-by-side with AURA..."
        )
        font = QFont("Cascadia Code", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self._editor.setFont(font)
        self._editor.textChanged.connect(self._on_content_changed)
        self._stack.addWidget(self._editor)

        self._preview = QTextBrowser(self)
        self._preview.setObjectName("canvasPreview")
        self._preview.setOpenExternalLinks(True)
        self._preview.setReadOnly(True)
        self._stack.addWidget(self._preview)

        root.addWidget(self._stack, 1)

        # Footer metrics
        self._stats_label = QLabel("0 lines  |  0 words  |  0 chars", self)
        root.addWidget(self._stats_label)

        self._attach_highlighter("markdown")
        self.apply_theme(False)
        self._on_content_changed()

    @property
    def editor(self) -> QPlainTextEdit:
        return self._editor

    @property
    def preview(self) -> QTextBrowser:
        return self._preview

    @property
    def title(self) -> str:
        return self._title_edit.text().strip() or "Untitled Document"

    @property
    def language(self) -> str:
        return str(self._lang_combo.currentData() or "markdown")

    @property
    def content(self) -> str:
        return self._editor.toPlainText()

    @property
    def view_mode(self) -> str:
        return "preview" if self._stack.currentIndex() == 1 else "edit"

    def is_dark(self) -> bool:
        return self._is_dark

    def set_document(
        self,
        content: str,
        *,
        language: str = "markdown",
        title: str | None = None,
    ) -> None:
        """Load content, language, and optional title into the canvas editor."""
        if title is not None:
            self._title_edit.setText(title)
        self.set_language(language)
        self._editor.setPlainText(content)
        self.set_view_mode("edit")
        self._refresh_preview()
        self._update_stats()

    def set_language(self, language: str) -> None:
        normalized = (language or "markdown").strip().lower()
        alias_map = {"md": "markdown", "py": "python", "js": "javascript", "ts": "typescript"}
        normalized = alias_map.get(normalized, normalized)
        idx = self._lang_combo.findData(normalized)
        if idx < 0:
            self._lang_combo.addItem(normalized.upper(), normalized)
            idx = self._lang_combo.count() - 1
        self._lang_combo.setCurrentIndex(idx)
        self._attach_highlighter(normalized)
        self._refresh_preview()

    def set_view_mode(self, mode: str) -> None:
        show_preview = mode.strip().lower() == "preview"
        self._edit_mode_btn.setChecked(not show_preview)
        self._preview_mode_btn.setChecked(show_preview)
        self._stack.setCurrentIndex(1 if show_preview else 0)
        if show_preview:
            self._refresh_preview()

    def apply_theme(self, is_dark: bool) -> None:
        """Apply Midnight Slate (Dark) or Crisp Daylight (Light) styling."""
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QFrame#canvasPane {{"
            f" background-color: {p.panel_bg};"
            f" border: 1px solid {p.border};"
            f" border-radius: 10px;"
            f"}}"
        )
        self._editor.setStyleSheet(
            f"QPlainTextEdit#canvasEditor {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border};"
            f" border-radius: 8px;"
            f" padding: 8px;"
            f"}}"
        )
        self._preview.setStyleSheet(
            f"QTextBrowser#canvasPreview {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border};"
            f" border-radius: 8px;"
            f" padding: 10px;"
            f"}}"
        )
        self._stats_label.setStyleSheet(
            f"font-size: 11px; color: {p.text_muted}; background: transparent;"
        )
        self._refresh_preview()

    def copy_content(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.content)
        self._copy_btn.setText("Copied!")
        QTimer.singleShot(1400, lambda: self._copy_btn.setText("Copy"))

    def export_to_path(self, destination: Path) -> Path:
        """Write current canvas content to destination path using UTF-8."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self.content, encoding="utf-8")
        self.exported.emit(str(destination))
        return destination

    def _browse_export(self) -> None:
        ext = suggested_extension_for_language(self.language)
        safe_stem = (
            "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in self.title.lower()).strip(
                "_"
            )
            or "canvas_document"
        )
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Canvas Document",
            f"{safe_stem}{ext}",
            f"Document (*{ext});;All Files (*)",
        )
        if file_path:
            self.export_to_path(Path(file_path))

    def send_to_chat(self) -> str:
        """Emit formatted canvas content so ChatWorkspace stages it for follow-up."""
        body = self.content.strip()
        if not body:
            return ""
        lang = self.language
        if lang == "markdown":
            payload = f"Review or refine this document ({self.title}):\n\n{body}"
        else:
            payload = f"Review or refine this {lang} file ({self.title}):\n```{lang}\n{body}\n```"
        self.send_to_chat_requested.emit(payload)
        return payload

    def _attach_highlighter(self, language: str) -> None:
        if self._highlighter is not None:
            self._highlighter.setDocument(None)
            self._highlighter = None
        self._highlighter = _CodeSyntaxHighlighter(self._editor.document(), language)

    def _on_language_changed(self, _index: int) -> None:
        self._attach_highlighter(self.language)
        self._refresh_preview()

    def _on_content_changed(self) -> None:
        self._update_stats()
        if self.view_mode == "preview":
            self._refresh_preview()

    def _update_stats(self) -> None:
        text = self.content
        lines = text.count("\n") + 1 if text else 0
        words = len(text.split()) if text.strip() else 0
        self._stats_label.setText(f"{lines} lines  |  {words} words  |  {len(text)} chars")

    def _refresh_preview(self) -> None:
        p = get_palette(self._is_dark)
        text = self.content
        if not text.strip():
            self._preview.setHtml(
                f'<div style="color:{p.text_muted};font-style:italic;">'
                "Nothing to preview yet. Switch to Edit to start writing.</div>"
            )
            return

        if self.language == "markdown":
            rendered = markdown_to_safe_html(text, is_dark=self._is_dark)
            self._preview.setHtml(
                f'<div style="color:{p.text_primary};font-size:13px;line-height:1.45;">'
                f"{rendered}</div>"
            )
        else:
            escaped = html.escape(text)
            self._preview.setHtml(
                f'<pre style="background:{p.code_bg};color:{p.code_fg};'
                f"padding:10px;border-radius:6px;border:1px solid {p.code_border};"
                f'font-family:Cascadia Code,Consolas,monospace;font-size:12px;">'
                f"{escaped}</pre>"
            )
