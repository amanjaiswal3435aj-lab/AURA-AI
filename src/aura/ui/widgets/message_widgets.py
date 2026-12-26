"""Rich Markdown, syntax-highlighted code cards, thinking traces, tool cards, and branching."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QRegularExpression, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from aura.ui.theme_palette import get_palette, status_badge_colors
from aura.ui.widgets.conversation_branches import BranchRenderItem

_FENCE = chr(96) * 3
_THINK_TAG_RE = re.compile(
    r"<(think|reasoning)>(.*?)(?:</\1>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_CODE_FENCE_RE = re.compile(
    _FENCE + r"([a-zA-Z0-9_+#.-]*)[ \t]*\r?\n(.*?)(?:\r?\n" + _FENCE + r"[ \t]*(?=\r?\n|\Z)|\Z)",
    re.DOTALL,
)

_LANGUAGE_EXTENSIONS: dict[str, str] = {
    "python": ".py",
    "py": ".py",
    "javascript": ".js",
    "js": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "json": ".json",
    "powershell": ".ps1",
    "ps1": ".ps1",
    "bash": ".sh",
    "sh": ".sh",
    "html": ".html",
    "css": ".css",
    "sql": ".sql",
    "markdown": ".md",
    "md": ".md",
    "yaml": ".yaml",
    "yml": ".yml",
    "toml": ".toml",
}


@dataclass(frozen=True, slots=True)
class MarkdownBlock:
    """Plain or Markdown-formatted prose segment."""

    text: str


@dataclass(frozen=True, slots=True)
class CodeBlock:
    """Fenced code block parsed from a message."""

    language: str
    code: str
    is_complete: bool = True


@dataclass(frozen=True, slots=True)
class ThinkingBlock:
    """Collapsible model reasoning / thinking trace block."""

    content: str
    is_complete: bool = True


MessageBlock = MarkdownBlock | CodeBlock | ThinkingBlock


def parse_message_blocks(content: str) -> list[MessageBlock]:
    """Split raw message text into ThinkingBlock, CodeBlock, and MarkdownBlock items."""
    if not content:
        return []

    blocks: list[MessageBlock] = []
    pos = 0
    for match in _THINK_TAG_RE.finditer(content):
        if match.start() > pos:
            blocks.extend(_parse_markdown_and_code(content[pos : match.start()]))
        tag_name = match.group(1)
        inner = match.group(2).strip()
        is_complete = match.group(0).lower().endswith(f"</{tag_name.lower()}>")
        if inner or not is_complete:
            blocks.append(ThinkingBlock(content=inner, is_complete=is_complete))
        pos = match.end()

    if pos < len(content):
        blocks.extend(_parse_markdown_and_code(content[pos:]))

    return blocks


def _parse_markdown_and_code(segment: str) -> list[MarkdownBlock | CodeBlock]:
    items: list[MarkdownBlock | CodeBlock] = []
    pos = 0
    for match in _CODE_FENCE_RE.finditer(segment):
        if match.start() > pos:
            lead = segment[pos : match.start()].strip()
            if lead:
                items.append(MarkdownBlock(text=lead))
        lang = (match.group(1) or "text").strip().lower()
        code = match.group(2)
        is_complete = match.group(0).rstrip().endswith(_FENCE)
        items.append(CodeBlock(language=lang, code=code, is_complete=is_complete))
        pos = match.end()

    if pos < len(segment):
        tail = segment[pos:].strip()
        if tail:
            items.append(MarkdownBlock(text=tail))
    return items


def markdown_to_safe_html(text: str, *, is_dark: bool = False) -> str:
    """Convert a subset of Markdown into HTML-escaped rich text safe for Qt labels."""
    p = get_palette(is_dark)
    code_style = (
        f"background:{p.inline_code_bg};color:{p.inline_code_fg};padding:1px 4px;border-radius:4px;"
    )
    lines = text.splitlines()
    rendered: list[str] = []
    in_list = False

    def _inline(raw: str) -> str:
        escaped = html.escape(raw)
        escaped = re.sub(
            r"`([^`]+)`",
            rf'<code style="{code_style}">\1</code>',
            escaped,
        )
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
        escaped = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", escaped)
        return escaped

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_list:
                rendered.append("</ul>")
                in_list = False
            rendered.append("<br/>")
            continue

        if stripped.startswith("### "):
            if in_list:
                rendered.append("</ul>")
                in_list = False
            rendered.append(
                '<div style="font-size:13px;font-weight:700;margin:6px 0 2px;">'
                f"{_inline(stripped[4:])}</div>"
            )
            continue
        if stripped.startswith("## "):
            if in_list:
                rendered.append("</ul>")
                in_list = False
            rendered.append(
                '<div style="font-size:14px;font-weight:700;margin:8px 0 3px;">'
                f"{_inline(stripped[3:])}</div>"
            )
            continue
        if stripped.startswith("# "):
            if in_list:
                rendered.append("</ul>")
                in_list = False
            rendered.append(
                '<div style="font-size:15px;font-weight:700;margin:8px 0 4px;">'
                f"{_inline(stripped[2:])}</div>"
            )
            continue

        if stripped.startswith(("- ", "* ")):
            if not in_list:
                rendered.append('<ul style="margin:4px 0 4px 18px;padding:0;">')
                in_list = True
            rendered.append(f"<li>{_inline(stripped[2:])}</li>")
            continue

        if in_list:
            rendered.append("</ul>")
            in_list = False
        rendered.append(f"<div>{_inline(line)}</div>")

    if in_list:
        rendered.append("</ul>")

    return "".join(rendered)


def suggested_extension_for_language(language: str) -> str:
    """Return a default filename extension for a fenced code language."""
    return _LANGUAGE_EXTENSIONS.get(language.strip().lower(), ".txt")


class _CodeSyntaxHighlighter(QSyntaxHighlighter):
    """Lightweight multi-language syntax highlighter for CodeBlockCard."""

    def __init__(self, document: QTextDocument, language: str = "text") -> None:
        super().__init__(document)
        self._rules: list[tuple[QRegularExpression, QTextCharFormat]] = []
        self._build_rules(language.strip().lower())

    def _fmt(self, color: str, *, bold: bool = False, italic: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if bold:
            fmt.setFontWeight(QFont.Weight.Bold)
        if italic:
            fmt.setFontItalic(True)
        return fmt

    def _build_rules(self, language: str) -> None:
        keyword_fmt = self._fmt("#60A5FA", bold=True)
        string_fmt = self._fmt("#34D399")
        comment_fmt = self._fmt("#94A3B8", italic=True)
        number_fmt = self._fmt("#FBBF24")
        func_fmt = self._fmt("#C084FC")

        keywords = (
            "def",
            "class",
            "return",
            "import",
            "from",
            "as",
            "if",
            "elif",
            "else",
            "for",
            "while",
            "try",
            "except",
            "finally",
            "with",
            "yield",
            "async",
            "await",
            "pass",
            "break",
            "continue",
            "True",
            "False",
            "None",
            "and",
            "or",
            "not",
            "in",
            "is",
            "function",
            "const",
            "let",
            "var",
            "export",
            "interface",
            "type",
            "new",
            "SELECT",
            "FROM",
            "WHERE",
            "INSERT",
            "UPDATE",
            "DELETE",
            "JOIN",
            "GROUP",
            "ORDER",
        )
        kw_pattern = r"\b(?:" + "|".join(keywords) + r")\b"
        self._rules.append((QRegularExpression(kw_pattern), keyword_fmt))
        self._rules.append((QRegularExpression(r"\b\d+(?:\.\d+)?\b"), number_fmt))
        self._rules.append((QRegularExpression(r"\b[A-Za-z_][A-Za-z0-9_]*(?=\s*\()"), func_fmt))
        self._rules.append((QRegularExpression(r'"[^"\\]*(?:\\.[^"\\]*)*"'), string_fmt))
        self._rules.append((QRegularExpression(r"'[^'\\]*(?:\\.[^'\\]*)*'"), string_fmt))

        c_like = {"js", "javascript", "ts", "typescript", "c", "cpp", "java", "rust", "go", "css"}
        if language in c_like:
            self._rules.append((QRegularExpression(r"//[^\n]*"), comment_fmt))
        else:
            self._rules.append((QRegularExpression(r"#[^\n]*"), comment_fmt))

    def highlightBlock(self, text: str) -> None:  # noqa: N802 - Qt override
        for pattern, fmt in self._rules:
            matches = pattern.globalMatch(text)
            while matches.hasNext():
                m = matches.next()
                self.setFormat(m.capturedStart(), m.capturedLength(), fmt)


class CodeBlockCard(QFrame):
    """Syntax-highlighted code block with Copy, Save, Run in Sandbox, and Canvas actions."""

    copy_requested = Signal(str)
    save_requested = Signal(str, str)
    run_in_sandbox_requested = Signal(str, str)
    open_in_canvas_requested = Signal(str, str)

    def __init__(
        self,
        code: str,
        language: str = "text",
        *,
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("codeBlockCard")
        self._language = (language or "text").strip().lower()
        self._code = code
        self._is_dark = is_dark

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._header = QFrame(self)
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(10, 6, 10, 6)
        header_layout.setSpacing(6)

        self._lang_label = QLabel(self._language.upper(), self._header)
        header_layout.addWidget(self._lang_label)
        header_layout.addStretch(1)

        self._save_button = QPushButton("Save", self._header)
        self._save_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_button.clicked.connect(
            lambda: self.save_requested.emit(self._language, self._code)
        )
        header_layout.addWidget(self._save_button)

        self._canvas_button = QPushButton("Canvas", self._header)
        self._canvas_button.setToolTip("Open this snippet in the side-by-side Canvas editor")
        self._canvas_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._canvas_button.clicked.connect(
            lambda: self.open_in_canvas_requested.emit(self._language, self._code)
        )
        header_layout.addWidget(self._canvas_button)

        self._run_button = QPushButton("Run", self._header)
        self._run_button.setToolTip("Requires approval ([Ask First]) before execution")
        self._run_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._run_button.clicked.connect(
            lambda: self.run_in_sandbox_requested.emit(self._language, self._code)
        )
        header_layout.addWidget(self._run_button)

        self._copy_button = QPushButton(" Copy", self._header)
        self._copy_button.setToolTip("Copy code")
        self._copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_button.clicked.connect(self.copy_code)
        header_layout.addWidget(self._copy_button)

        layout.addWidget(self._header)

        code_body = QHBoxLayout()
        code_body.setContentsMargins(0, 0, 0, 0)
        code_body.setSpacing(0)

        font = QFont("Cascadia Code", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)

        line_count = max(1, len(self._code.splitlines()))
        self._line_numbers = QLabel(
            "\n".join(str(n) for n in range(1, line_count + 1)),
            self,
        )
        self._line_numbers.setFont(font)
        self._line_numbers.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop
        )
        self._line_numbers.setFixedWidth(34)
        code_body.addWidget(self._line_numbers)

        self._editor = QPlainTextEdit(self)
        self._editor.setReadOnly(True)
        self._editor.setPlainText(self._code)
        self._editor.setFont(font)
        self._highlighter = _CodeSyntaxHighlighter(self._editor.document(), self._language)
        self._adjust_editor_height()
        code_body.addWidget(self._editor, 1)
        layout.addLayout(code_body)

        self.apply_theme(is_dark)

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QFrame#codeBlockCard {{"
            f" background-color: {p.code_bg};"
            f" border: 1px solid {p.code_border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._header.setStyleSheet(
            f"QFrame {{"
            f" background-color: {p.code_header_bg};"
            f" border-top-left-radius: 8px;"
            f" border-top-right-radius: 8px;"
            f" border-bottom: 1px solid {p.code_border};"
            f"}}"
        )
        self._lang_label.setStyleSheet(
            f"color: {p.text_muted}; font-size: 11px; font-weight: 700;"
            " letter-spacing: 0.5px; background: transparent;"
        )
        from aura.ui.widgets.studio_icons import render_studio_icon

        ghost_btn = (
            f"QPushButton {{ background: transparent; color: {p.text_muted}; border: none;"
            f" border-radius: 5px; padding: 2px 6px; font-size: 11px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {p.hover_bg}; color: {p.text_primary}; }}"
        )
        for btn in (self._save_button, self._canvas_button):
            btn.setStyleSheet(ghost_btn)
        self._copy_button.setStyleSheet(
            f"QPushButton {{ background: {p.elevated_bg}; color: {p.text_secondary};"
            f" border: 1px solid {p.code_border}; border-radius: 5px;"
            " padding: 3px 9px; font-size: 11px; font-weight: 600; }"
            f"QPushButton:hover {{ border-color: {p.accent}; color: {p.text_primary}; }}"
        )
        self._copy_button.setIcon(render_studio_icon("copy", color=p.text_secondary, size=12))
        self._run_button.setText(" Run")
        self._run_button.setIcon(render_studio_icon("play", color="#FFFFFF", size=11))
        self._run_button.setStyleSheet(
            f"QPushButton {{ background: {p.accent}; color: #FFFFFF; border: none;"
            " border-radius: 5px; padding: 3px 10px; font-size: 11px; font-weight: 700; }"
            f"QPushButton:hover {{ background: {p.accent_hover}; }}"
        )
        self._line_numbers.setStyleSheet(
            f"background-color: {p.code_bg}; color: #52606C;"
            " padding: 10px 6px 8px 4px; border-bottom-left-radius: 8px;"
        )
        self._editor.setStyleSheet(
            f"QPlainTextEdit {{"
            f" background-color: {p.code_bg};"
            f" color: {p.code_fg};"
            f" border: none;"
            f" border-bottom-right-radius: 8px;"
            f" padding: 8px 10px 8px 4px;"
            f"}}"
        )

    @property
    def language(self) -> str:
        return self._language

    @property
    def code(self) -> str:
        return self._code

    @property
    def copy_button(self) -> QPushButton:
        return self._copy_button

    @property
    def save_button(self) -> QPushButton:
        return self._save_button

    @property
    def run_button(self) -> QPushButton:
        return self._run_button

    @property
    def canvas_button(self) -> QPushButton:
        return self._canvas_button

    def set_code(self, code: str, language: str | None = None) -> None:
        self._code = code
        if language is not None:
            self._language = (language or "text").strip().lower()
            self._lang_label.setText(self._language.upper())
        self._editor.setPlainText(self._code)
        self._adjust_editor_height()

    def _adjust_editor_height(self) -> None:
        line_count = max(1, self._code.count("\n") + 1)
        line_height = max(16, self._editor.fontMetrics().lineSpacing())
        target_height = min(360, (line_count * line_height) + 24)
        self._editor.setFixedHeight(target_height)

    def copy_code(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._code)
        self._copy_button.setText("Copied!")
        QTimer.singleShot(1400, lambda: self._copy_button.setText("Copy"))
        self.copy_requested.emit(self._code)

    def save_to_path(self, destination: Path) -> Path:
        """Write code content to destination path using UTF-8."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self._code, encoding="utf-8")
        return destination


class ThinkingTraceCard(QFrame):
    """Collapsible reasoning / thinking trace block."""

    def __init__(
        self,
        content: str,
        *,
        is_complete: bool = True,
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("thinkingTraceCard")
        self._content = content
        self._is_complete = is_complete
        self._is_dark = is_dark
        self._expanded = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)

        self._toggle_button = QPushButton(self)
        self._toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_button.clicked.connect(self.toggle_expanded)
        layout.addWidget(self._toggle_button)

        self._body = QLabel(self._content, self)
        self._body.setWordWrap(True)
        self._body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._body.setVisible(False)
        layout.addWidget(self._body)

        self.apply_theme(is_dark)
        self._sync_header()

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QFrame#thinkingTraceCard {{"
            f" background-color: {p.card_bg};"
            f" border: 1px solid {p.card_border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._toggle_button.setStyleSheet(
            f"QPushButton {{"
            f" text-align: left;"
            f" border: none;"
            f" background: transparent;"
            f" color: {p.text_secondary};"
            f" font-size: 12px;"
            f" font-weight: 600;"
            f" padding: 2px 0;"
            f"}}"
        )
        self._body.setStyleSheet(
            f"QLabel {{"
            f" color: {p.text_primary};"
            f" font-size: 12px;"
            f" background: transparent;"
            f" padding: 4px 2px;"
            f"}}"
        )

    @property
    def toggle_button(self) -> QPushButton:
        return self._toggle_button

    @property
    def content(self) -> str:
        return self._content

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        self._body.setVisible(expanded)
        self._sync_header()

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)

    def set_content(self, content: str, *, is_complete: bool = True) -> None:
        self._content = content
        self._is_complete = is_complete
        self._body.setText(content)
        self._sync_header()

    def _sync_header(self) -> None:
        arrow = "▾" if self._expanded else "▸"
        if self._is_complete:
            summary = f"{len(self._content)} chars"
            self._toggle_button.setText(f"{arrow} Thinking trace ({summary})")
        else:
            self._toggle_button.setText(f"{arrow} Thinking...")


class ToolExecutionCard(QFrame):
    """Collapsible tool execution card displaying inputs, outputs, latency, and status."""

    def __init__(
        self,
        tool_name: str,
        *,
        inputs: Mapping[str, object] | str | None = None,
        output: object = None,
        latency_ms: float | None = None,
        status: str = "PENDING",
        permission_tier: str = "[Auto]",
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("toolExecutionCard")
        self._tool_name = tool_name
        self._inputs = inputs
        self._output = output
        self._latency_ms = latency_ms
        self._status = status.strip().upper() or "PENDING"
        self._permission_tier = permission_tier
        self._is_dark = is_dark
        self._expanded = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)

        self._toggle_button = QPushButton(self)
        self._toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_button.clicked.connect(self.toggle_expanded)
        header.addWidget(self._toggle_button, 1)

        self._tier_label = QLabel(self._permission_tier, self)
        header.addWidget(self._tier_label)

        self._latency_label = QLabel(self)
        header.addWidget(self._latency_label)

        self._status_badge = QLabel(self)
        header.addWidget(self._status_badge)

        layout.addLayout(header)

        self._details = QPlainTextEdit(self)
        self._details.setReadOnly(True)
        font = QFont("Cascadia Code", 9)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self._details.setFont(font)
        self._details.setFixedHeight(140)
        self._details.setVisible(False)
        layout.addWidget(self._details)

        self.apply_theme(is_dark)

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QFrame#toolExecutionCard {{"
            f" background-color: {p.card_bg};"
            f" border: 1px solid {p.card_border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._toggle_button.setStyleSheet(
            f"QPushButton {{"
            f" text-align: left;"
            f" border: none;"
            f" background: transparent;"
            f" font-weight: 700;"
            f" font-size: 12px;"
            f" color: {p.text_primary};"
            f"}}"
        )
        self._tier_label.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {p.text_secondary};"
            " background: transparent;"
        )
        self._latency_label.setStyleSheet(
            f"font-size: 11px; color: {p.text_muted}; background: transparent;"
        )
        self._details.setStyleSheet(
            f"QPlainTextEdit {{"
            f" background-color: {p.code_bg};"
            f" color: {p.code_fg};"
            f" border: 1px solid {p.code_border};"
            f" border-radius: 6px;"
            f" padding: 6px;"
            f"}}"
        )
        self._sync_ui()

    @property
    def tool_name(self) -> str:
        return self._tool_name

    @property
    def status(self) -> str:
        return self._status

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        self._details.setVisible(expanded)
        self._sync_header_text()

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)

    def update_state(
        self,
        *,
        status: str | None = None,
        output: object = None,
        latency_ms: float | None = None,
    ) -> None:
        if status is not None:
            self._status = status.strip().upper() or self._status
        if output is not None:
            self._output = output
        if latency_ms is not None:
            self._latency_ms = latency_ms
        self._sync_ui()

    def _format_payload(self, value: object) -> str:
        if value is None:
            return "(none)"
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, indent=2, ensure_ascii=False, default=str)
        except TypeError:
            return str(value)

    def _sync_header_text(self) -> None:
        arrow = "▾" if self._expanded else "▸"
        self._toggle_button.setText(f"{arrow} Tool: {self._tool_name}")

    def _sync_ui(self) -> None:
        self._sync_header_text()
        if self._latency_ms is not None:
            self._latency_label.setText(f"{self._latency_ms:.0f} ms")
            self._latency_label.setVisible(True)
        else:
            self._latency_label.setVisible(False)

        fg, bg = status_badge_colors(self._status, is_dark=self._is_dark)
        self._status_badge.setText(self._status)
        self._status_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 5px;"
            " padding: 2px 7px; font-size: 11px; font-weight: 700;"
        )

        details_text = (
            f"Inputs:\n{self._format_payload(self._inputs)}\n\n"
            f"Output:\n{self._format_payload(self._output)}"
        )
        self._details.setPlainText(details_text)


class MessageBubbleWidget(QFrame):
    """Message bubble with rich Markdown, inline edit, and 1 / 2 branch switcher."""

    save_code_requested = Signal(str, str)
    run_in_sandbox_requested = Signal(str, str)
    open_in_canvas_requested = Signal(str, str)
    edit_submitted = Signal(str, str)
    branch_switch_requested = Signal(str, int)

    def __init__(
        self,
        speaker: str,
        content: str,
        *,
        is_dark: bool = False,
        node_id: str | None = None,
        branch_index: int = 1,
        branch_total: int = 1,
        editable: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("messageBubbleWidget")
        self._speaker = speaker
        self._content = content
        self._is_dark = is_dark
        self._node_id = node_id
        self._branch_index = max(1, branch_index)
        self._branch_total = max(1, branch_total)
        is_user = speaker.strip().lower() == "you"
        self._editable = (is_user and node_id is not None) if editable is None else editable
        self._editing = False
        self._code_cards: list[CodeBlockCard] = []
        self._thinking_cards: list[ThinkingTraceCard] = []
        self._streaming_label: QLabel | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(12, 10, 12, 10)
        self._layout.setSpacing(8)

        # Header row: Speaker + branch switcher (< 1 / 2 >) + inline Edit button
        header = QHBoxLayout()
        header.setSpacing(6)

        self._speaker_label = QLabel(speaker, self)
        header.addWidget(self._speaker_label)
        header.addStretch(1)

        self._prev_branch_btn = QPushButton("<", self)
        self._prev_branch_btn.setObjectName("branchPrevButton")
        self._prev_branch_btn.setToolTip("Switch to previous branch")
        self._prev_branch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prev_branch_btn.setFixedHeight(22)
        self._prev_branch_btn.clicked.connect(lambda: self._emit_branch_switch(-1))
        header.addWidget(self._prev_branch_btn)

        self._branch_label = QLabel(self)
        self._branch_label.setObjectName("branchCountLabel")
        header.addWidget(self._branch_label)

        self._next_branch_btn = QPushButton(">", self)
        self._next_branch_btn.setObjectName("branchNextButton")
        self._next_branch_btn.setToolTip("Switch to next branch")
        self._next_branch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._next_branch_btn.setFixedHeight(22)
        self._next_branch_btn.clicked.connect(lambda: self._emit_branch_switch(1))
        header.addWidget(self._next_branch_btn)

        self._edit_button = QPushButton("Edit", self)
        self._edit_button.setObjectName("messageEditButton")
        self._edit_button.setToolTip("Edit this message and create a new conversation branch")
        self._edit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._edit_button.setFixedHeight(22)
        self._edit_button.clicked.connect(self.begin_edit)
        self._edit_button.setVisible(self._editable)
        header.addWidget(self._edit_button)

        self._layout.addLayout(header)

        # Rendered message body
        self._body_container = QWidget(self)
        self._body_container.setStyleSheet("background: transparent;")
        self._body_layout = QVBoxLayout(self._body_container)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(8)
        self._layout.addWidget(self._body_container)

        # Hidden inline edit container
        self._edit_container = QWidget(self)
        self._edit_container.setVisible(False)
        edit_layout = QVBoxLayout(self._edit_container)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        edit_layout.setSpacing(6)

        self._edit_input = QPlainTextEdit(self._edit_container)
        self._edit_input.setObjectName("messageInlineEditInput")
        self._edit_input.setMaximumHeight(110)
        edit_layout.addWidget(self._edit_input)

        edit_actions = QHBoxLayout()
        edit_actions.addStretch(1)

        self._cancel_edit_btn = QPushButton("Cancel", self._edit_container)
        self._cancel_edit_btn.clicked.connect(self.cancel_edit)
        edit_actions.addWidget(self._cancel_edit_btn)

        self._save_edit_btn = QPushButton("Save & Branch", self._edit_container)
        self._save_edit_btn.setProperty("role", "primary")
        self._save_edit_btn.clicked.connect(self.submit_edit)
        edit_actions.addWidget(self._save_edit_btn)

        edit_layout.addLayout(edit_actions)
        self._layout.addWidget(self._edit_container)

        self._apply_chrome()
        self.set_branch_info(self._branch_index, self._branch_total)
        self.set_content(content)

    def _emit_branch_switch(self, delta: int) -> None:
        if self._node_id is not None:
            self.branch_switch_requested.emit(self._node_id, delta)

    def _apply_chrome(self) -> None:
        p = get_palette(self._is_dark)
        is_user = self._speaker.strip().lower() == "you"
        bg = p.user_bubble_bg if is_user else p.assistant_bubble_bg
        border = p.user_bubble_border if is_user else p.assistant_bubble_border
        speaker_color = p.user_speaker if is_user else p.assistant_speaker
        self.setStyleSheet(
            f"QFrame#messageBubbleWidget {{"
            f" background-color: {bg};"
            f" border: 1px solid {border};"
            f" border-radius: 10px;"
            f"}}"
        )
        self._speaker_label.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {speaker_color}; background: transparent;"
        )
        mini_btn_style = (
            f"QPushButton {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_secondary};"
            f" border: 1px solid {p.border};"
            f" border-radius: 5px;"
            f" padding: 1px 6px;"
            f" font-size: 11px;"
            f" font-weight: 600;"
            f"}}"
            f"QPushButton:hover {{"
            f" background-color: {p.hover_bg};"
            f" color: {p.text_primary};"
            f" border-color: {p.selected_border};"
            f"}}"
            f"QPushButton:disabled {{"
            f" color: {p.text_muted};"
            f" background-color: {p.panel_bg};"
            f" border-color: {p.border};"
            f"}}"
        )
        for btn in (self._prev_branch_btn, self._next_branch_btn, self._edit_button):
            btn.setStyleSheet(mini_btn_style)
        self._branch_label.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {p.text_secondary};"
            " background: transparent; padding: 0 2px;"
        )
        self._edit_input.setStyleSheet(
            f"QPlainTextEdit#messageInlineEditInput {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.selected_border};"
            f" border-radius: 6px;"
            f" padding: 6px;"
            f"}}"
        )

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        self._apply_chrome()
        if self._streaming_label is not None:
            p = get_palette(is_dark)
            self._streaming_label.setStyleSheet(
                f"font-size: 13px; color: {p.text_primary}; background: transparent;"
            )
            return
        self.set_content(self._content)

    def set_branch_info(self, index: int, total: int) -> None:
        self._branch_index = max(1, index)
        self._branch_total = max(1, total)
        show_switcher = self._branch_total > 1
        self._prev_branch_btn.setVisible(show_switcher)
        self._branch_label.setVisible(show_switcher)
        self._next_branch_btn.setVisible(show_switcher)
        self._branch_label.setText(f"{self._branch_index} / {self._branch_total}")
        self._prev_branch_btn.setEnabled(self._branch_index > 1)
        self._next_branch_btn.setEnabled(self._branch_index < self._branch_total)

    def begin_edit(self) -> None:
        if not self._editable:
            return
        self._editing = True
        self._edit_input.setPlainText(self._content)
        self._body_container.setVisible(False)
        self._edit_container.setVisible(True)
        self._edit_button.setVisible(False)
        self._edit_input.setFocus()

    def cancel_edit(self) -> None:
        self._editing = False
        self._edit_container.setVisible(False)
        self._body_container.setVisible(True)
        self._edit_button.setVisible(self._editable)

    def submit_edit(self) -> bool:
        if not self._editable or self._node_id is None:
            return False
        updated = self._edit_input.toPlainText().strip()
        if not updated:
            return False
        self._editing = False
        self._edit_container.setVisible(False)
        self._body_container.setVisible(True)
        self._edit_button.setVisible(self._editable)
        self.edit_submitted.emit(self._node_id, updated)
        return True

    def is_editing(self) -> bool:
        return self._editing

    @property
    def node_id(self) -> str | None:
        return self._node_id

    @property
    def branch_index(self) -> int:
        return self._branch_index

    @property
    def branch_total(self) -> int:
        return self._branch_total

    @property
    def speaker(self) -> str:
        return self._speaker

    @property
    def content(self) -> str:
        return self._content

    @property
    def code_cards(self) -> list[CodeBlockCard]:
        return list(self._code_cards)

    @property
    def thinking_cards(self) -> list[ThinkingTraceCard]:
        return list(self._thinking_cards)

    @property
    def edit_button(self) -> QPushButton:
        return self._edit_button

    @property
    def prev_branch_button(self) -> QPushButton:
        return self._prev_branch_btn

    @property
    def next_branch_button(self) -> QPushButton:
        return self._next_branch_btn

    @property
    def branch_label(self) -> QLabel:
        return self._branch_label

    @property
    def edit_input(self) -> QPlainTextEdit:
        return self._edit_input

    @property
    def save_edit_button(self) -> QPushButton:
        return self._save_edit_btn

    @property
    def cancel_edit_button(self) -> QPushButton:
        return self._cancel_edit_btn

    def _clear_body(self) -> None:
        self._code_cards.clear()
        self._thinking_cards.clear()
        self._streaming_label = None
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def set_streaming_text(self, content: str) -> None:
        """Update text in-place during streaming without rebuilding rich widgets."""
        self._content = content
        p = get_palette(self._is_dark)
        if self._streaming_label is None:
            self._clear_body()
            label = QLabel(content, self._body_container)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setStyleSheet(
                f"font-size: 13px; color: {p.text_primary}; background: transparent;"
            )
            self._body_layout.addWidget(label)
            self._streaming_label = label
        else:
            self._streaming_label.setText(content)

    def set_content(self, content: str) -> None:
        self._content = content
        self._clear_body()
        p = get_palette(self._is_dark)

        blocks = parse_message_blocks(content)
        if not blocks and content:
            blocks = [MarkdownBlock(text=content)]

        for block in blocks:
            if isinstance(block, ThinkingBlock):
                card = ThinkingTraceCard(
                    block.content,
                    is_complete=block.is_complete,
                    is_dark=self._is_dark,
                    parent=self._body_container,
                )
                self._thinking_cards.append(card)
                self._body_layout.addWidget(card)
            elif isinstance(block, CodeBlock):
                card = CodeBlockCard(
                    block.code,
                    language=block.language,
                    is_dark=self._is_dark,
                    parent=self._body_container,
                )
                card.save_requested.connect(self.save_code_requested.emit)
                card.run_in_sandbox_requested.connect(self.run_in_sandbox_requested.emit)
                card.open_in_canvas_requested.connect(self.open_in_canvas_requested.emit)
                self._code_cards.append(card)
                self._body_layout.addWidget(card)
            else:
                label = QLabel(
                    markdown_to_safe_html(block.text, is_dark=self._is_dark),
                    self._body_container,
                )
                label.setTextFormat(Qt.TextFormat.RichText)
                label.setWordWrap(True)
                label.setOpenExternalLinks(True)
                label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                label.setStyleSheet(
                    f"font-size: 13px; color: {p.text_primary}; background: transparent;"
                )
                self._body_layout.addWidget(label)


class RichTranscriptView(QScrollArea):
    """Scrollable rich transcript hosting message bubbles and tool execution cards."""

    save_code_requested = Signal(str, str)
    run_in_sandbox_requested = Signal(str, str)
    open_in_canvas_requested = Signal(str, str)
    message_edit_submitted = Signal(str, str)
    branch_switch_requested = Signal(str, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("richTranscriptView")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._is_dark = False

        self._container = QWidget(self)
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(12, 12, 12, 12)
        self._layout.setSpacing(10)

        self._placeholder = QLabel(
            "Start a conversation or switch to <b>Agent (Tools)</b> mode "
            "to run policy-controlled tasks.",
            self._container,
        )
        self._placeholder.setWordWrap(True)
        self._layout.addWidget(self._placeholder)
        self._layout.addStretch(1)

        self.setWidget(self._container)

        self._entries: list[tuple[str, str]] = []
        self._bubbles: list[MessageBubbleWidget] = []
        self._tool_cards: list[ToolExecutionCard] = []
        self._streaming_bubble: MessageBubbleWidget | None = None
        self._stream_chunks: list[str] = []
        self._scroll_pending: bool = False
        self._stream_flush_timer = QTimer(self)
        self._stream_flush_timer.setSingleShot(True)
        self._stream_flush_timer.setInterval(33)
        self._stream_flush_timer.timeout.connect(self._flush_stream_render)

        self.apply_theme(False)

    @property
    def is_dark(self) -> bool:
        return self._is_dark

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self._container.setStyleSheet(f"background-color: {p.surface_bg};")
        self._placeholder.setStyleSheet(
            f"color: {p.text_muted}; font-size: 13px; padding: 6px; background: transparent;"
        )
        for bubble in self._bubbles:
            bubble.apply_theme(is_dark)
        for card in self._tool_cards:
            card.apply_theme(is_dark)

    @property
    def message_bubbles(self) -> list[MessageBubbleWidget]:
        return list(self._bubbles)

    @property
    def tool_cards(self) -> list[ToolExecutionCard]:
        return list(self._tool_cards)

    def clear_transcript(self) -> None:
        self._stream_flush_timer.stop()
        self._entries.clear()
        self._bubbles.clear()
        self._tool_cards.clear()
        self._streaming_bubble = None
        self._stream_chunks.clear()
        self._scroll_pending = False
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None and widget is not self._placeholder:
                widget.deleteLater()
        self._placeholder.setVisible(True)
        self._layout.addWidget(self._placeholder)
        self._layout.addStretch(1)

    def set_entries(self, entries: Sequence[tuple[str, str]]) -> None:
        self._container.setUpdatesEnabled(False)
        try:
            self.clear_transcript()
            for speaker, content in entries:
                self.append_entry(speaker, content, auto_scroll=False)
        finally:
            self._container.setUpdatesEnabled(True)
        if entries:
            self._scroll_to_bottom(force=True)

    def set_branch_nodes(self, items: Sequence[BranchRenderItem]) -> None:
        """Render a full active conversation path with node IDs and 1 / N switchers."""
        self._container.setUpdatesEnabled(False)
        try:
            self.clear_transcript()
            for item in items:
                self.append_entry(
                    item.speaker,
                    item.content,
                    node_id=item.node_id,
                    branch_index=item.branch_index,
                    branch_total=item.branch_total,
                    auto_scroll=False,
                )
        finally:
            self._container.setUpdatesEnabled(True)
        if items:
            self._scroll_to_bottom(force=True)

    def append_entry(
        self,
        speaker: str,
        content: str,
        *,
        node_id: str | None = None,
        branch_index: int = 1,
        branch_total: int = 1,
        auto_scroll: bool = True,
    ) -> MessageBubbleWidget:
        self._placeholder.setVisible(False)
        self._entries.append((speaker, content))
        bubble = MessageBubbleWidget(
            speaker,
            content,
            is_dark=self._is_dark,
            node_id=node_id,
            branch_index=branch_index,
            branch_total=branch_total,
            parent=self._container,
        )
        bubble.save_code_requested.connect(self.save_code_requested.emit)
        bubble.run_in_sandbox_requested.connect(self.run_in_sandbox_requested.emit)
        bubble.open_in_canvas_requested.connect(self.open_in_canvas_requested.emit)
        bubble.edit_submitted.connect(self.message_edit_submitted.emit)
        bubble.branch_switch_requested.connect(self.branch_switch_requested.emit)
        self._bubbles.append(bubble)
        insert_pos = max(0, self._layout.count() - 1)
        self._layout.insertWidget(insert_pos, bubble)
        if auto_scroll:
            self._scroll_to_bottom(force=True)
        return bubble

    def begin_stream(
        self,
        speaker: str = "AURA",
        *,
        node_id: str | None = None,
        branch_index: int = 1,
        branch_total: int = 1,
    ) -> MessageBubbleWidget:
        self._stream_chunks.clear()
        bubble = self.append_entry(
            speaker,
            "",
            node_id=node_id,
            branch_index=branch_index,
            branch_total=branch_total,
        )
        self._streaming_bubble = bubble
        return bubble

    def _materialize_stream_text(self) -> str:
        """Join buffered stream chunks into the active entry once per flush or read."""
        if not self._entries:
            return ""
        speaker, existing = self._entries[-1]
        if self._stream_chunks:
            existing = existing + "".join(self._stream_chunks)
            self._stream_chunks.clear()
            self._entries[-1] = (speaker, existing)
        return existing

    def _flush_stream_render(self) -> None:
        if self._streaming_bubble is None or not self._entries:
            return
        current_text = self._materialize_stream_text()
        self._streaming_bubble.set_streaming_text(current_text)
        self._scroll_to_bottom(force=False)

    def append_stream_delta(self, delta: str) -> None:
        if not delta:
            return
        if self._streaming_bubble is None:
            self.begin_stream("AURA")
        self._stream_chunks.append(delta)
        if not self._stream_flush_timer.isActive():
            self._stream_flush_timer.start()

    def finish_stream(self, final_text: str | None = None) -> None:
        self._stream_flush_timer.stop()
        if self._streaming_bubble is not None and self._entries:
            existing = self._materialize_stream_text()
            speaker, _ = self._entries[-1]
            resolved = final_text if final_text is not None else existing
            self._entries[-1] = (speaker, resolved)
            self._streaming_bubble.set_content(resolved)
        self._stream_chunks.clear()
        self._streaming_bubble = None
        self._scroll_to_bottom(force=True)

    def abort_stream(self, notice: str = "[Generation cancelled]") -> None:
        self._stream_flush_timer.stop()
        if self._streaming_bubble is not None and self._entries:
            existing = self._materialize_stream_text()
            speaker, _ = self._entries[-1]
            updated = f"{existing}\n{notice}".strip() if existing else notice
            self._entries[-1] = (speaker, updated)
            self._streaming_bubble.set_content(updated)
        else:
            self.append_entry("System", notice)
        self._stream_chunks.clear()
        self._streaming_bubble = None
        self._scroll_to_bottom(force=True)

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
        self._placeholder.setVisible(False)
        card = ToolExecutionCard(
            tool_name,
            inputs=inputs,
            output=output,
            latency_ms=latency_ms,
            status=status,
            permission_tier=permission_tier,
            is_dark=self._is_dark,
            parent=self._container,
        )
        self._tool_cards.append(card)
        insert_pos = max(0, self._layout.count() - 1)
        self._layout.insertWidget(insert_pos, card)
        self._scroll_to_bottom()
        return card

    def plain_text(self) -> str:
        """Return a deterministic plain-text transcript compatible with tests and search."""
        if self._stream_chunks and self._entries:
            self._materialize_stream_text()
        parts = [f"{speaker}:\n{content}" for speaker, content in self._entries]
        return "\n\n".join(parts)

    def toPlainText(self) -> str:  # noqa: N802 - QTextBrowser compatibility
        """Alias for plain_text() so existing transcript callers stay compatible."""
        return self.plain_text()

    def _is_near_bottom(self, threshold_px: int = 80) -> bool:
        bar = self.verticalScrollBar()
        if bar is None:
            return True
        return (bar.maximum() - bar.value()) <= threshold_px

    def _perform_scroll_to_bottom(self) -> None:
        self._scroll_pending = False
        bar = self.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def _scroll_to_bottom(self, *, force: bool = True) -> None:
        if not force and not self._is_near_bottom():
            return
        if self._scroll_pending:
            return
        self._scroll_pending = True
        QTimer.singleShot(0, self._perform_scroll_to_bottom)
