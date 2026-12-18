"""Unit tests for Milestone 4 Chat/Voice action auto-routing."""

from __future__ import annotations

from aura.core.config import Settings
from aura.ui.main_window import should_route_to_agent


def test_should_route_action_commands_from_chat() -> None:
    assert should_route_to_agent("open Chrome and go to github.com", mode="chat") is True
    assert should_route_to_agent("Please click the play button", mode="chat") is True
    assert should_route_to_agent("switch to VS Code", mode="chat") is True
    assert (
        should_route_to_agent("search for lofi beats and open the first video", mode="chat")
        is True
    )


def test_should_keep_conversational_questions_in_chat() -> None:
    assert should_route_to_agent("What is an AVL tree rotation?", mode="chat") is False
    assert should_route_to_agent("Explain Lagrange method for PDEs", mode="chat") is False
    assert should_route_to_agent("How do I tune Ollama num_ctx?", mode="chat") is False


def test_should_respect_explicit_agent_mode_and_auto_route_toggle() -> None:
    assert should_route_to_agent("What is an AVL tree rotation?", mode="agent") is True
    assert (
        should_route_to_agent("open Chrome", mode="chat", auto_route=False) is False
    )
    assert should_route_to_agent("", mode="chat", auto_route=True) is False


def test_settings_exposes_ui_auto_route_actions_default_true() -> None:
    assert Settings(_env_file=None).ui_auto_route_actions is True
    assert Settings(_env_file=None, ui_auto_route_actions=False).ui_auto_route_actions is False
