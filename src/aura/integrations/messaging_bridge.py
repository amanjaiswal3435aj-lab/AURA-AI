"""Authenticated messaging bridge for Telegram, WhatsApp, and Discord bot commands."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class MessagingPlatform(StrEnum):
    """Supported remote messaging platforms."""

    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"
    DISCORD = "discord"


@dataclass(frozen=True, slots=True)
class IncomingBotMessage:
    """Inbound message from a chat platform."""

    platform: MessagingPlatform
    sender_id: str
    text: str


@dataclass(frozen=True, slots=True)
class BotDispatchResult:
    """Result of handling an inbound chat message."""

    authorized: bool
    platform: MessagingPlatform
    sender_id: str
    response_text: str


class RemoteMessagingBridge:
    """Gate inbound Telegram/WhatsApp/Discord messages by sender allowlist."""

    def __init__(
        self,
        *,
        allowed_senders: dict[MessagingPlatform, set[str]] | None = None,
        command_handler: Callable[[IncomingBotMessage], Awaitable[str] | str] | None = None,
    ) -> None:
        self._allowed: dict[MessagingPlatform, set[str]] = {
            p: set((allowed_senders or {}).get(p, set())) for p in MessagingPlatform
        }
        self._command_handler = command_handler

    def allow_sender(self, platform: MessagingPlatform, sender_id: str) -> None:
        """Add an authorized sender identifier for a platform."""
        self._allowed[platform].add(sender_id)

    def is_authorized(self, platform: MessagingPlatform, sender_id: str) -> bool:
        """Return True if sender_id is allowlisted for the given platform."""
        return sender_id in self._allowed[platform]

    async def handle_message(self, msg: IncomingBotMessage) -> BotDispatchResult:
        """Reject unauthorized senders or dispatch authorized commands to handler."""
        if not self.is_authorized(msg.platform, msg.sender_id):
            return BotDispatchResult(
                authorized=False,
                platform=msg.platform,
                sender_id=msg.sender_id,
                response_text="Unauthorized sender.",
            )
        if self._command_handler is None:
            reply = f"Received ({msg.platform.value}): {msg.text}"
        else:
            out = self._command_handler(msg)
            reply = await out if hasattr(out, "__await__") else str(out)
        return BotDispatchResult(
            authorized=True,
            platform=msg.platform,
            sender_id=msg.sender_id,
            response_text=reply,
        )


class TelegramBotTransport:
    """HTTP Bot API adapter polling getUpdates and posting authorized replies."""

    def __init__(
        self,
        bot_token: str,
        *,
        api_base: str = "https://api.telegram.org",
        timeout_seconds: float = 10.0,
    ) -> None:
        self.bot_token = bot_token
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = max(1.0, timeout_seconds)
        self._offset: int | None = None

    def _post_json_sync(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.api_base}/bot{self.bot_token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else {"result": parsed}

    async def send_message(self, chat_id: str, text: str) -> dict[str, Any]:
        """Send a text message to a Telegram chat_id."""
        return await asyncio.to_thread(
            self._post_json_sync,
            "sendMessage",
            {"chat_id": chat_id, "text": text},
        )

    async def poll_once(self, bridge: RemoteMessagingBridge) -> list[BotDispatchResult]:
        """Fetch pending updates, dispatch through bridge, and reply to authorized senders."""
        params: dict[str, Any] = {"timeout": 0}
        if self._offset is not None:
            params["offset"] = self._offset

        data = await asyncio.to_thread(self._post_json_sync, "getUpdates", params)
        updates = data.get("result", [])
        if not isinstance(updates, list):
            return []

        results: list[BotDispatchResult] = []
        for item in updates:
            if not isinstance(item, dict):
                continue
            update_id = item.get("update_id")
            if isinstance(update_id, int):
                self._offset = max(self._offset or 0, update_id + 1)

            message = item.get("message")
            if not isinstance(message, dict):
                continue
            text = str(message.get("text", "")).strip()
            if not text:
                continue

            sender_obj = message.get("from") or message.get("chat") or {}
            chat_obj = message.get("chat") or sender_obj
            sender_id = str(sender_obj.get("id", "")) if isinstance(sender_obj, dict) else ""
            chat_id = (
                str(chat_obj.get("id", sender_id)) if isinstance(chat_obj, dict) else sender_id
            )
            if not sender_id:
                continue

            res = await bridge.handle_message(
                IncomingBotMessage(
                    platform=MessagingPlatform.TELEGRAM,
                    sender_id=sender_id,
                    text=text,
                )
            )
            results.append(res)
            if res.authorized and chat_id:
                await self.send_message(chat_id, res.response_text)

        return results
