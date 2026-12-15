"""Unit tests for Rich Markdown, CodeBlockCard, ThinkingTraceCard, and ToolExecutionCard."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.ui.widgets.message_widgets import (
    CodeBlock,
    CodeBlockCard,
    MarkdownBlock,
    RichTranscriptView,
    ThinkingBlock,
    ThinkingTraceCard,
    ToolExecutionCard,
    markdown_to_safe_html,
    parse_message_blocks,
)


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_parse_message_blocks_handles_thinking_markdown_and_code() -> None:
    raw = (
        "<think>Check requirements first.</think>\n"
        "Here is your script:\n"
        "```python\n"
        "print('hello aura')\n"
        "```\n"
        "Done!"
    )
    blocks = parse_message_blocks(raw)
    assert len(blocks) == 4
    assert isinstance(blocks[0], ThinkingBlock)
    assert blocks[0].content == "Check requirements first."
    assert blocks[0].is_complete is True
    assert isinstance(blocks[1], MarkdownBlock)
    assert isinstance(blocks[2], CodeBlock)
    assert blocks[2].language == "python"
    assert "print('hello aura')" in blocks[2].code
    assert isinstance(blocks[3], MarkdownBlock)


def test_parse_message_blocks_handles_streaming_unclosed_blocks() -> None:
    streaming = "<think>Still reasoning..."
    blocks = parse_message_blocks(streaming)
    assert len(blocks) == 1
    assert isinstance(blocks[0], ThinkingBlock)
    assert blocks[0].is_complete is False

    partial_code = "Intro\n```python\nx = 42"
    code_blocks = parse_message_blocks(partial_code)
    assert len(code_blocks) == 2
    assert isinstance(code_blocks[1], CodeBlock)
    assert code_blocks[1].is_complete is False
    assert code_blocks[1].code == "x = 42"


def test_markdown_to_safe_html_escapes_raw_html() -> None:
    rendered = markdown_to_safe_html("**Safe** <script>alert(1)</script> `code`")
    assert "<b>Safe</b>" in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<script>" not in rendered
    assert "<code" in rendered


def test_code_block_card_copy_save_and_sandbox_signals(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    card = CodeBlockCard("x = 1 + 1\nprint(x)", language="python")
    copied: list[str] = []
    saved: list[tuple[str, str]] = []
    sandboxed: list[tuple[str, str]] = []

    card.copy_requested.connect(copied.append)
    card.save_requested.connect(lambda lang, code: saved.append((lang, code)))
    card.run_in_sandbox_requested.connect(lambda lang, code: sandboxed.append((lang, code)))

    card.copy_button.click()
    card.save_button.click()
    card.run_button.click()

    assert copied == ["x = 1 + 1\nprint(x)"]
    assert saved == [("python", "x = 1 + 1\nprint(x)")]
    assert sandboxed == [("python", "x = 1 + 1\nprint(x)")]

    dest = tmp_path / "snippet.py"
    card.save_to_path(dest)
    assert dest.read_text(encoding="utf-8") == "x = 1 + 1\nprint(x)"


def test_thinking_and_tool_cards_toggle_and_update(qt_app: QApplication) -> None:
    thinking = ThinkingTraceCard("Step 1 -> Step 2")
    assert thinking.is_expanded() is False
    thinking.toggle_expanded()
    assert thinking.is_expanded() is True

    tool_card = ToolExecutionCard(
        "BrowserResearchTool",
        inputs={"query": "PySide6"},
        status="PENDING",
        permission_tier="[Ask First]",
    )
    assert tool_card.is_expanded() is False
    assert tool_card.status == "PENDING"

    tool_card.update_state(status="SUCCESS", output={"hits": 3}, latency_ms=128.4)
    tool_card.toggle_expanded()
    assert tool_card.is_expanded() is True
    assert tool_card.status == "SUCCESS"


def test_rich_transcript_view_streams_and_preserves_plain_text(qt_app: QApplication) -> None:
    view = RichTranscriptView()
    view.append_entry("You", "Show me Python")
    view.begin_stream("AURA")
    view.append_stream_delta("<think>Drafting</think>\n```python\nprint(1)\n```")
    view.finish_stream()
    view.add_tool_card("RunTestsAndLintTool", status="SUCCESS", latency_ms=55.0)

    assert len(view.message_bubbles) == 2
    assert len(view.message_bubbles[1].thinking_cards) == 1
    assert len(view.message_bubbles[1].code_cards) == 1
    assert len(view.tool_cards) == 1
    assert "You:\nShow me Python" in view.plain_text()
    assert "print(1)" in view.plain_text()


def test_chat_workspace_renders_rich_cards_and_saves_code(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    from aura.ui.widgets.chat_workspace import ChatWorkspace

    workspace = ChatWorkspace()
    workspace.append_message("You", "Write a helper")
    workspace.begin_assistant_stream("AURA")
    workspace.append_stream_delta(
        "<think>Plan</think>\n```python\ndef add(a, b):\n    return a + b\n```"
    )
    workspace.finish_assistant_stream()
    workspace.add_tool_card(
        "RunTestsAndLintTool",
        inputs={"target": "tests/unit"},
        output="6 passed",
        latency_ms=42.0,
        status="SUCCESS",
        permission_tier="[Direct]",
    )

    assert len(workspace.rich_transcript.message_bubbles) == 2
    assert len(workspace.rich_transcript.message_bubbles[1].thinking_cards) == 1
    assert len(workspace.rich_transcript.message_bubbles[1].code_cards) == 1
    assert len(workspace.rich_transcript.tool_cards) == 1
    assert "def add(a, b):" in workspace.transcript_plain_text()

    saved_path = workspace.save_code_snippet("python", "print('ok')", tmp_path / "ok.py")
    assert saved_path is not None
    assert saved_path.read_text(encoding="utf-8") == "print('ok')"
