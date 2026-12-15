"""Unit tests for Section 8 IMAP/SMTP mail client and Telegram Bot HTTP transport."""

from __future__ import annotations

import json
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from aura.integrations.calendar_email import (
    ImapSmtpConfig,
    ImapSmtpMailClient,
    ProductivityMailCalendarBridge,
)
from aura.integrations.messaging_bridge import (
    MessagingPlatform,
    RemoteMessagingBridge,
    TelegramBotTransport,
)


@pytest.mark.asyncio
async def test_imap_smtp_mail_client_fetch_triage_and_approval_gate() -> None:
    sample = EmailMessage()
    sample["From"] = "advisor@example.com"
    sample["Subject"] = "URGENT: Demo deadline today"
    sample.set_content("Please share the latest status.")
    raw_rfc822 = sample.as_bytes()

    fake_imap = MagicMock()
    fake_imap.search.return_value = ("OK", [b"42"])
    fake_imap.fetch.return_value = ("OK", [(b"42 (RFC822)", raw_rfc822)])

    fake_smtp = MagicMock()
    fake_smtp_cm = MagicMock()
    fake_smtp_cm.__enter__.return_value = fake_smtp
    fake_smtp_cm.__exit__.return_value = False

    cfg = ImapSmtpConfig(
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
        username="aman@example.com",
        password="secret",
    )
    client = ImapSmtpMailClient(cfg)

    with (
        patch("imaplib.IMAP4_SSL", return_value=fake_imap),
        patch("smtplib.SMTP_SSL", return_value=fake_smtp_cm),
    ):
        fetched = await client.fetch_unread_messages(limit=5)
        assert len(fetched) == 1
        assert fetched[0].message_id == "42"
        assert "URGENT" in fetched[0].subject

        bridge = ProductivityMailCalendarBridge()
        triaged = bridge.triage_inbox(fetched)
        assert len(triaged["urgent"]) == 1

        draft = bridge.draft_reply(fetched[0])
        with pytest.raises(PermissionError, match="requires explicit approval"):
            await client.send_reply(
                to_addr="advisor@example.com",
                subject="Re: URGENT",
                body=draft,
                approved=False,
            )

        await client.send_reply(
            to_addr="advisor@example.com",
            subject="Re: URGENT",
            body=draft,
            approved=True,
        )
        fake_smtp.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_telegram_bot_transport_poll_and_reply_loopback() -> None:
    sent_replies: list[dict[str, object]] = []
    seen_offsets: list[object] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/getUpdates"):
                seen_offsets.append(body.get("offset"))
                updates = (
                    [
                        {
                            "update_id": 100,
                            "message": {
                                "from": {"id": 555},
                                "chat": {"id": 555},
                                "text": "/status",
                            },
                        },
                        {
                            "update_id": 101,
                            "message": {
                                "from": {"id": 999},
                                "chat": {"id": 999},
                                "text": "/drop",
                            },
                        },
                    ]
                    if body.get("offset") is None
                    else []
                )
                resp = {"ok": True, "result": updates}
            elif self.path.endswith("/sendMessage"):
                sent_replies.append(body)
                resp = {"ok": True, "result": {"message_id": 1}}
            else:
                resp = {"ok": False}
            encoded = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        bridge = RemoteMessagingBridge(command_handler=lambda m: f"AURA:{m.text}")
        bridge.allow_sender(MessagingPlatform.TELEGRAM, "555")

        transport = TelegramBotTransport("test-token", api_base=base_url, timeout_seconds=5.0)
        first = await transport.poll_once(bridge)
        assert len(first) == 2
        assert first[0].authorized is True
        assert first[0].response_text == "AURA:/status"
        assert first[1].authorized is False
        assert sent_replies == [{"chat_id": "555", "text": "AURA:/status"}]

        second = await transport.poll_once(bridge)
        assert second == []
        assert seen_offsets == [None, 102]
    finally:
        server.shutdown()
        server.server_close()
