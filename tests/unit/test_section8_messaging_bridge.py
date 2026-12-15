"""Unit tests for Section 8 Telegram, WhatsApp, and Discord messaging bridge."""

from __future__ import annotations

import pytest

from aura.integrations.messaging_bridge import (
    IncomingBotMessage,
    MessagingPlatform,
    RemoteMessagingBridge,
)


@pytest.mark.asyncio
async def test_remote_messaging_bridge_auth_and_dispatch() -> None:
    bridge = RemoteMessagingBridge(
        command_handler=lambda m: f"Ran [{m.platform.value}] {m.text.upper()}"
    )
    bridge.allow_sender(MessagingPlatform.TELEGRAM, "tg-aman")
    bridge.allow_sender(MessagingPlatform.WHATSAPP, "+91-9999900000")
    bridge.allow_sender(MessagingPlatform.DISCORD, "disc-101")

    denied = await bridge.handle_message(
        IncomingBotMessage(MessagingPlatform.TELEGRAM, "unknown-user", "/status")
    )
    assert denied.authorized is False
    assert denied.response_text == "Unauthorized sender."

    for plat, sender in (
        (MessagingPlatform.TELEGRAM, "tg-aman"),
        (MessagingPlatform.WHATSAPP, "+91-9999900000"),
        (MessagingPlatform.DISCORD, "disc-101"),
    ):
        res = await bridge.handle_message(IncomingBotMessage(plat, sender, "ping"))
        assert res.authorized is True
        assert "PING" in res.response_text
