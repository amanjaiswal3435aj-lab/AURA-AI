"""Unit tests for Section 8 MainWindow and IntegrationsView signal and transport wiring."""

from __future__ import annotations

import json
import sys
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtWidgets import QApplication

from aura.integrations.calendar_email import ImapSmtpConfig, ImapSmtpMailClient
from aura.integrations.mcp_bridge import McpClientRegistry, McpLocalServer, McpStdioClient
from aura.integrations.messaging_bridge import (
    IncomingBotMessage,
    MessagingPlatform,
    RemoteMessagingBridge,
    TelegramBotTransport,
)
from aura.integrations.notes_sync import NotesKnowledgeSyncConnector
from aura.routing.hybrid_router import HybridModelRouter, RouteTarget
from aura.ui.main_window import MainWindow


class _DummyBridge:
    def __init__(self) -> None:
        self.application = SimpleNamespace(settings=SimpleNamespace())

    def submit(self, fn, on_done=None, on_error=None):  # noqa: ANN001, ANN201
        return SimpleNamespace(cancel=lambda: None, done=lambda: True)


_ECHO_STDIO_MCP = """
import json
import sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05"}
    elif method == "tools/list":
        res = {"tools": [{"name": "stdio_ping", "description": "Ping"}]}
    else:
        res = {"ok": True}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": res}) + "\\n")
    sys.stdout.flush()
"""


@pytest.mark.asyncio
async def test_mainwindow_section8_router_mcp_and_messaging() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    router = HybridModelRouter(local_model="qwen2.5-coder:7b", cloud_model="gpt-4o")
    mcp = McpClientRegistry()
    srv = McpLocalServer("notes-mcp")
    srv.register_tool("search_notes", "Search notes", lambda args: args)
    mcp.attach_server(srv)

    msg_bridge = RemoteMessagingBridge(command_handler=lambda m: f"OK:{m.text}")
    msg_bridge.allow_sender(MessagingPlatform.TELEGRAM, "aman-tg")

    win = MainWindow(_DummyBridge())  # type: ignore[arg-type]
    try:
        win.attach_section8_ecosystem(
            router=router,
            mcp_registry=mcp,
            messaging_bridge=msg_bridge,
        )
        assert "qwen2.5-coder:7b" in win.integrations_view.router_status_text()
        assert "notes-mcp" in win.integrations_view.mcp_status_text()
        assert "telegram=1" in win.integrations_view.bridge_status_text()

        complex_prompt = "Architect a distributed multi-file system"
        decision = win.route_model_prompt(complex_prompt, is_online=True)
        assert decision.target == RouteTarget.CLOUD

        win.integrations_view._cloud_toggle.setChecked(False)
        assert router.cloud_enabled is False
        assert "cloud=disabled" in win.integrations_view.router_status_text()
        local_decision = win.route_model_prompt(complex_prompt, is_online=True)
        assert local_decision.target == RouteTarget.LOCAL_OLLAMA

        win.integrations_view._cloud_toggle.setChecked(True)
        assert router.cloud_enabled is True
        assert "cloud=enabled" in win.integrations_view.router_status_text()

        tools = win.discover_mcp_tools()
        assert [t.name for t in tools] == ["search_notes"]

        bot_res = await win.handle_remote_bot_message_async(
            IncomingBotMessage(MessagingPlatform.TELEGRAM, "aman-tg", "status")
        )
        assert bot_res is not None
        assert bot_res.authorized is True
        assert bot_res.response_text == "OK:status"

        win.integrations_view._platform_combo.setCurrentText(MessagingPlatform.DISCORD.value)
        win.integrations_view._sender_input.setText("disc-aman")
        win.integrations_view._allow_sender_btn.click()

        assert msg_bridge.is_authorized(MessagingPlatform.DISCORD, "disc-aman") is True
        assert "discord=1" in win.integrations_view.bridge_status_text()

        discord_res = await win.handle_remote_bot_message_async(
            IncomingBotMessage(MessagingPlatform.DISCORD, "disc-aman", "ping")
        )
        assert discord_res is not None
        assert discord_res.authorized is True
        assert discord_res.response_text == "OK:ping"
    finally:
        win.close()


@pytest.mark.asyncio
async def test_mainwindow_section8_vault_mail_telegram_and_stdio_cleanup(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    vault_dir = tmp_path / "vault"
    notes_conn = NotesKnowledgeSyncConnector()
    notes_conn.push_note("sprint", "Sprint Plan", "- [ ] Finish Section 8\n")

    script_path = tmp_path / "echo_mcp.py"
    script_path.write_text(_ECHO_STDIO_MCP.strip() + "\n", encoding="utf-8")
    stdio_client = McpStdioClient("stdio-echo", [sys.executable, "-u", str(script_path)])
    await stdio_client.refresh_tools()
    mcp = McpClientRegistry()
    mcp.attach_server(stdio_client)

    raw_mail = EmailMessage()
    raw_mail["From"] = "lead@example.com"
    raw_mail["Subject"] = "URGENT: Review release"
    raw_mail.set_content("Action needed today.")
    fake_imap = MagicMock()
    fake_imap.search.return_value = ("OK", [b"7"])
    fake_imap.fetch.return_value = ("OK", [(b"7 (RFC822)", raw_mail.as_bytes())])
    mail_client = ImapSmtpMailClient(
        ImapSmtpConfig("imap.example.com", "smtp.example.com", "aman@example.com", "pw")
    )

    class _TgHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/getUpdates") and body.get("offset") is None:
                payload = {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "from": {"id": 77},
                                "chat": {"id": 77},
                                "text": "hello",
                            },
                        }
                    ],
                }
            else:
                payload = {"ok": True, "result": []}
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    tg_server = ThreadingHTTPServer(("127.0.0.1", 0), _TgHandler)
    tg_thread = threading.Thread(target=tg_server.serve_forever, daemon=True)
    tg_thread.start()

    bridge = RemoteMessagingBridge(command_handler=lambda m: f"ECHO:{m.text}")
    bridge.allow_sender(MessagingPlatform.TELEGRAM, "77")
    tg_transport = TelegramBotTransport(
        "tok",
        api_base=f"http://127.0.0.1:{tg_server.server_address[1]}",
    )

    win = MainWindow(_DummyBridge())  # type: ignore[arg-type]
    try:
        win.attach_section8_ecosystem(
            mcp_registry=mcp,
            messaging_bridge=bridge,
            notes_connector=notes_conn,
            mail_client=mail_client,
            telegram_transport=tg_transport,
        )
        assert "stdio_ping" in win.integrations_view.mcp_status_text()

        synced = win.sync_notes_vault(vault_dir)
        assert [n.slug for n in synced] == ["sprint"]
        assert (vault_dir / "sprint.md").is_file()

        with patch("imaplib.IMAP4_SSL", return_value=fake_imap):
            triaged = await win.fetch_and_triage_unread_mail_async(limit=5)
        assert len(triaged["urgent"]) == 1

        polled = await win.poll_telegram_updates_async()
        assert len(polled) == 1
        assert polled[0].response_text == "ECHO:hello"
    finally:
        await win.close_section8_transports_async()
        win.close()
        tg_server.shutdown()
        tg_server.server_close()
