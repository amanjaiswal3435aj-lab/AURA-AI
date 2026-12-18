"""Unit tests for Section 9 Settings-driven ecosystem bootstrap and MainWindow wiring."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.bootstrap import bootstrap_mainwindow_section8, build_section8_ecosystem
from aura.core.config import Settings
from aura.integrations.messaging_bridge import MessagingPlatform
from aura.ui.main_window import MainWindow


class _DummyBridge:
    def __init__(self, settings: Settings) -> None:
        self.application = SimpleNamespace(settings=settings)
        self.is_running = False

    def submit(self, fn, on_done=None, on_error=None):  # noqa: ANN001, ANN201
        return SimpleNamespace(cancel=lambda: None, is_done=True)


def test_bootstrap_default_settings_attaches_core_services_without_polling(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)  # type: ignore[call-arg]
    win = MainWindow(_DummyBridge(settings))  # type: ignore[arg-type]
    try:
        bundle = bootstrap_mainwindow_section8(win, settings)
        assert bundle.router.local_model == "qwen3-vl:8b-instruct"
        assert bundle.mail_client is None
        assert bundle.telegram_transport is None
        assert bundle.notes_vault_dir == tmp_path.resolve() / "vault"
        assert win.is_telegram_polling_active is False
        assert win.is_vault_sync_polling_active is False
        assert "qwen3-vl:8b-instruct" in win.integrations_view.router_status_text()
    finally:
        win.close()


def test_bootstrap_full_settings_configures_transports_stdio_mcp_and_timers(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    vault_dir = tmp_path / "custom_vault"
    mcp_spec = json.dumps(
        [
            {
                "name": "repo-mcp",
                "command": [sys.executable, "-c", "pass"],
                "approval_required_tools": ["write_file"],
            }
        ]
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="development",
        data_dir=tmp_path,
        ai_default_model="qwen2.5-coder:14b",
        router_cloud_model="gpt-4.1",
        router_cloud_enabled=False,
        notes_vault_dir=vault_dir,
        notes_vault_poll_interval_seconds=15.0,
        mcp_stdio_servers_json=mcp_spec,
        mail_imap_host="imap.example.com",
        mail_smtp_host="smtp.example.com",
        mail_username="aman@example.com",
        mail_password="app-password",
        telegram_bot_token="12345:ABC",
        telegram_allowed_senders="101;202",
        discord_allowed_senders="disc-1",
        whatsapp_allowed_senders="wa-1",
        telegram_poll_interval_seconds=10.0,
    )
    win = MainWindow(_DummyBridge(settings))  # type: ignore[arg-type]
    try:
        bundle = bootstrap_mainwindow_section8(
            win,
            settings,
            command_handler=lambda m: f"BOT:{m.text}",
        )
        assert bundle.router.local_model == "qwen2.5-coder:14b"
        assert bundle.router.cloud_enabled is False
        assert bundle.mcp_registry.server_names() == ["repo-mcp"]
        assert bundle.mail_client is not None
        assert bundle.telegram_transport is not None
        assert bundle.messaging_bridge.is_authorized(MessagingPlatform.TELEGRAM, "101") is True
        assert bundle.messaging_bridge.is_authorized(MessagingPlatform.TELEGRAM, "202") is True
        assert bundle.messaging_bridge.is_authorized(MessagingPlatform.DISCORD, "disc-1") is True
        assert bundle.messaging_bridge.is_authorized(MessagingPlatform.WHATSAPP, "wa-1") is True

        assert win.is_telegram_polling_active is True
        assert win.telegram_poll_timer.interval() == 10_000
        assert win.is_vault_sync_polling_active is True
        assert win.vault_sync_timer.interval() == 15_000
        assert "telegram=2" in win.integrations_view.bridge_status_text()
        assert "discord=1" in win.integrations_view.bridge_status_text()
        assert "whatsapp=1" in win.integrations_view.bridge_status_text()
    finally:
        win.close()
        assert win.is_telegram_polling_active is False
        assert win.is_vault_sync_polling_active is False


def test_build_section8_ecosystem_rejects_invalid_mcp_json(tmp_path: Path) -> None:
    bad_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="testing",
        data_dir=tmp_path,
        mcp_stdio_servers_json='{"not": "a list"}',
    )
    with pytest.raises(ValueError, match="JSON array"):
        build_section8_ecosystem(bad_settings)
