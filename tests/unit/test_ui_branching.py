"""Unit tests for Slice 5: Conversation Branching and Inline Message Editing."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.conversation_branches import (
    ConversationBranchStore,
    ConversationBranchTree,
)


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_branch_tree_edit_switch_and_persistence(tmp_path: Path) -> None:
    tree = ConversationBranchTree()
    u1 = tree.append_entry("You", "Explain binary search")
    tree.append_entry("AURA", "Binary search halves the sorted array each step.")
    assert tree.has_branches() is False
    assert tree.branch_info_for(u1.node_id).total == 1

    u1_v2 = tree.edit_and_branch(u1.node_id, "Explain AVL rotations")
    tree.append_entry("AURA", "AVL trees rebalance with LL, RR, LR, and RL rotations.")
    assert tree.has_branches() is True

    info_v2 = tree.branch_info_for(u1_v2.node_id)
    assert (info_v2.index, info_v2.total) == (2, 2)
    assert tree.active_entries()[0] == ("You", "Explain AVL rotations")
    assert "AVL trees" in tree.active_entries()[1][1]

    # Switch back to branch 1 / 2 and verify original subtree returns intact
    assert tree.switch_branch(u1_v2.node_id, -1) is True
    assert tree.active_entries()[0] == ("You", "Explain binary search")
    assert "Binary search" in tree.active_entries()[1][1]
    assert tree.switch_branch(u1.node_id, -1) is False

    # Switch forward to branch 2 / 2 again
    assert tree.switch_branch(u1.node_id, 1) is True
    assert tree.active_entries()[0] == ("You", "Explain AVL rotations")

    # Persist and reload via ConversationBranchStore
    store = ConversationBranchStore(tmp_path / "conversation_branches.json")
    store.save_tree("conv-42", tree)

    reloaded_store = ConversationBranchStore(tmp_path / "conversation_branches.json")
    loaded = reloaded_store.load_tree("conv-42")
    assert loaded is not None
    assert loaded.has_branches() is True
    assert loaded.active_entries()[0] == ("You", "Explain AVL rotations")


def test_chat_workspace_inline_edit_and_branch_switcher_ui(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    workspace = ChatWorkspace()
    workspace.set_branch_store(ConversationBranchStore(tmp_path / "branches.json"))
    workspace.set_active_conversation_id("conv-1")

    reruns: list[tuple[str, str]] = []
    workspace.branch_rerun_requested.connect(
        lambda prompt, mode, _paths: reruns.append((prompt, mode))
    )

    workspace.append_message("You", "Draft a Python script")
    workspace.append_message("AURA", "Original Python answer")

    first_bubble = workspace.rich_transcript.message_bubbles[0]
    assert first_bubble.edit_button.isHidden() is False
    assert first_bubble.branch_label.isHidden() is True

    # Open inline edit, change text, and Save & Branch
    first_bubble.edit_button.click()
    assert first_bubble.is_editing() is True
    first_bubble.edit_input.setPlainText("Draft a FastAPI router")
    first_bubble.save_edit_button.click()

    assert reruns == [("Draft a FastAPI router", "chat")]

    # Deduplication prevents MainWindow's send handler from doubling the user bubble
    workspace.append_message("You", "Draft a FastAPI router")
    assert len(workspace.rich_transcript.message_bubbles) == 1

    branched_bubble = workspace.rich_transcript.message_bubbles[0]
    assert branched_bubble.branch_label.isHidden() is False
    assert branched_bubble.branch_label.text() == "2 / 2"
    assert branched_bubble.prev_branch_button.isEnabled() is True
    assert branched_bubble.next_branch_button.isEnabled() is False

    # Stream AURA's reply on branch 2
    workspace.begin_assistant_stream("AURA")
    workspace.append_stream_delta("FastAPI router answer")
    workspace.finish_assistant_stream()
    assert "FastAPI router answer" in workspace.transcript_plain_text()

    # Click '<' to return to branch 1 / 2 and verify original answer is restored
    branched_bubble.prev_branch_button.click()
    b1 = workspace.rich_transcript.message_bubbles[0]
    assert b1.branch_label.text() == "1 / 2"
    assert b1.prev_branch_button.isEnabled() is False
    assert b1.next_branch_button.isEnabled() is True
    assert "Original Python answer" in workspace.transcript_plain_text()

    # Click '>' to jump back to branch 2 / 2
    b1.next_branch_button.click()
    assert "FastAPI router answer" in workspace.transcript_plain_text()

    # Theme sync works with visible switcher and edit controls
    workspace.apply_theme(True)
    workspace.apply_theme(False)


def test_main_window_wires_branch_store_and_command_palette(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.branching"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        assert window.chat_workspace.branch_store.storage_path == (
            tmp_path / "conversation_branches.json"
        )
        palette = window.build_command_palette()
        ids = {entry.entry_id for entry in palette.visible_entries()}
        assert "action:edit_last_message" in ids
        assert "action:cycle_branch" in ids

        window.chat_workspace.append_message("You", "First prompt")
        assert window.edit_last_user_message() is True
        assert window.chat_workspace.rich_transcript.message_bubbles[0].is_editing() is True
    finally:
        window.close()
        bridge.stop()
