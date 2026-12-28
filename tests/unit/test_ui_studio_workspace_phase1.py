"""Unit tests for Upgraded Studio Workspace theme tokens, chrome, and inspector."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from PySide6.QtWidgets import QApplication

from aura.ui.theme import ThemeManager, ThemeMode, build_stylesheet
from aura.ui.theme_palette import DARK_PALETTE, LIGHT_PALETTE, build_unified_qss
from aura.ui.widgets.studio_chrome import (
    StudioBrandHeader,
    StudioPrimaryNav,
    StudioSidebarFooter,
    StudioTitleBar,
    StudioTopBar,
)
from aura.ui.widgets.studio_inspector import StudioInspectorPane


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def test_studio_theme_tokens_and_qss() -> None:
    assert DARK_PALETTE.window_bg == "#0B1014"
    assert DARK_PALETTE.accent == "#10B981"
    assert LIGHT_PALETTE.accent == "#059669"

    dark_qss = build_unified_qss(True)
    light_qss = build_unified_qss(False)
    assert "#studioTopBar" in dark_qss
    assert "#studioApprovalCard" in dark_qss
    assert "#studioPttButton" in dark_qss
    assert dark_qss != light_qss

    mgr = ThemeManager(ThemeMode.DARK)
    assert "#10B981" in build_stylesheet(ThemeMode.DARK)
    assert mgr.mode is ThemeMode.DARK


def test_studio_chrome_widgets() -> None:
    _ensure_qapp()
    title_bar = StudioTitleBar()
    title_bar.apply_theme(True)

    header = StudioBrandHeader()
    clicked: list[bool] = []
    header.new_chat_requested.connect(lambda: clicked.append(True))
    header.new_chat_button.click()
    assert clicked == [True]

    nav = StudioPrimaryNav()
    nav.set_badge_counts(chats=12, knowledge_docs=24, memories=142, workflows=5, integrations=3)
    nav.set_active_page("knowledge")

    top_bar = StudioTopBar()
    top_bar.set_context_usage(1400, 4096)
    top_bar.apply_theme(True)

    footer = StudioSidebarFooter(user_name="Aman Jaiswal")
    footer.set_system_telemetry(14.0, 4.1)
    footer.set_ollama_status("Ollama Connected", connected=True)
    toggled: list[bool] = []
    footer.theme_toggle_requested.connect(lambda: toggled.append(True))
    footer.theme_button.click()
    assert toggled == [True]


def test_studio_inspector_inline_approval_flow() -> None:
    _ensure_qapp()
    inspector = StudioInspectorPane()
    decisions: list[tuple[object, bool, str]] = []
    inspector.approval_decided.connect(lambda rid, ok, note: decisions.append((rid, ok, note)))

    req = SimpleNamespace(
        request_id=uuid4(),
        invocation_id=uuid4(),
        tool_name="db_query_schema",
        risk_level=SimpleNamespace(value="low"),
        reason="Query table schema",
        arguments_preview={"database": "aura.db"},
        arguments_digest="8c3e7f1234567890abcd3a12",
    )
    inspector.show_approval_request(req)
    assert inspector.pending_approval_request is req
    assert inspector.step_count == 1

    assert inspector.approve_pending() is True
    assert inspector.pending_approval_request is None
    assert len(decisions) == 1
    assert decisions[0][0] == req.request_id
    assert decisions[0][1] is True


def test_studio_live_latency_and_version_bump() -> None:
    _ensure_qapp()
    import tomllib
    from pathlib import Path

    import aura
    from aura.ui.widgets.chat_workspace import ChatWorkspace

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert aura.__version__ == pyproject["project"]["version"]
    ws = ChatWorkspace()
    try:
        ws.set_last_latency(0.84)
        assert "0.8s" in ws._session_status_label.text()
    finally:
        ws.deleteLater()
