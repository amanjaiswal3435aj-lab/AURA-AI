"""Unit tests for Section 8 controls and status display in IntegrationsView."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

from aura.integrations.mcp_bridge import McpClientRegistry, McpLocalServer
from aura.integrations.messaging_bridge import MessagingPlatform, RemoteMessagingBridge
from aura.routing.hybrid_router import HybridModelRouter
from aura.ui.widgets.integrations_view import IntegrationsView


def test_integrations_view_section8_controls_and_status() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    router = HybridModelRouter(
        local_model="qwen2.5-coder:7b",
        cloud_model="gpt-4o",
        cloud_enabled=True,
    )
    mcp = McpClientRegistry()
    srv = McpLocalServer("github-mcp")
    srv.register_tool("search_issues", "Search issues", lambda args: args)
    mcp.attach_server(srv)

    bridge = RemoteMessagingBridge()
    bridge.allow_sender(MessagingPlatform.TELEGRAM, "aman-tg")

    view = IntegrationsView()
    try:
        toggled_values: list[bool] = []
        allowed_pairs: list[tuple[str, str]] = []
        view.router_cloud_toggled.connect(toggled_values.append)
        view.allow_sender_requested.connect(lambda p, s: allowed_pairs.append((p, s)))

        view.set_section8_state(
            router=router,
            mcp_registry=mcp,
            messaging_bridge=bridge,
        )
        assert "qwen2.5-coder:7b" in view.router_status_text()
        assert "github-mcp" in view.mcp_status_text()
        assert "search_issues" in view.mcp_status_text()
        assert "telegram=1" in view.bridge_status_text()

        view._cloud_toggle.setChecked(False)
        assert toggled_values == [False]

        view._platform_combo.setCurrentText(MessagingPlatform.DISCORD.value)
        view._sender_input.setText("disc-999")
        view._allow_sender_btn.click()
        assert allowed_pairs == [("discord", "disc-999")]
    finally:
        view.close()
