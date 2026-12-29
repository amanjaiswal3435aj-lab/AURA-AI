"""Startup bootstrap helpers wiring Section 8 and Section 9 services from Settings."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aura.core.config import Settings, get_settings
from aura.integrations.calendar_email import ImapSmtpConfig, ImapSmtpMailClient
from aura.integrations.mcp_bridge import McpClientRegistry, McpStdioClient
from aura.integrations.messaging_bridge import (
    IncomingBotMessage,
    MessagingPlatform,
    RemoteMessagingBridge,
    TelegramBotTransport,
)
from aura.integrations.notes_sync import NotesKnowledgeSyncConnector
from aura.routing.hybrid_router import HybridModelRouter


@dataclass(slots=True)
class Section8EcosystemBundle:
    """Container holding initialized Section 8/9 router, bridges, and transports."""

    router: HybridModelRouter
    mcp_registry: McpClientRegistry
    notes_connector: NotesKnowledgeSyncConnector
    notes_vault_dir: Path
    notes_vault_target: str
    messaging_bridge: RemoteMessagingBridge
    mail_client: ImapSmtpMailClient | None = None
    telegram_transport: TelegramBotTransport | None = None
    stdio_clients: tuple[McpStdioClient, ...] = ()


def _reveal_secret(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "get_secret_value"):
        return str(value.get_secret_value())
    return str(value)


def _parse_stdio_mcp_servers(raw_json: str) -> tuple[McpStdioClient, ...]:
    cleaned = raw_json.strip()
    if not cleaned:
        return ()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"mcp_stdio_servers_json is not valid JSON: {exc}") from exc

    if not isinstance(parsed, list):
        raise ValueError("mcp_stdio_servers_json must decode to a JSON array of server specs.")

    clients: list[McpStdioClient] = []
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise ValueError(f"MCP server entry at index {idx} must be a JSON object.")
        name = str(item.get("name", "")).strip()
        raw_cmd = item.get("command")
        if not name:
            raise ValueError(f"MCP server entry at index {idx} requires a non-empty 'name'.")
        if not isinstance(raw_cmd, list) or not raw_cmd:
            raise ValueError(f"MCP server '{name}' requires a non-empty 'command' list.")
        command = [str(part) for part in raw_cmd if str(part)]
        if not command:
            raise ValueError(f"MCP server '{name}' command list must contain non-empty arguments.")

        raw_approval = item.get("approval_required_tools")
        approval_tools: set[str] | None = None
        if isinstance(raw_approval, list):
            approval_tools = {str(t).strip() for t in raw_approval if str(t).strip()}

        raw_cwd = item.get("cwd")
        cwd_path = Path(str(raw_cwd)).expanduser().resolve() if raw_cwd else None
        clients.append(
            McpStdioClient(
                name,
                command,
                cwd=cwd_path,
                approval_required_tools=approval_tools,
            )
        )
    return tuple(clients)


def build_section8_ecosystem(
    settings: Settings,
    *,
    command_handler: Callable[[IncomingBotMessage], Awaitable[str] | str] | None = None,
) -> Section8EcosystemBundle:
    """Instantiate Section 8/9 router, MCP registry, connectors, and bridges from Settings."""
    local_model = settings.effective_local_model
    router = HybridModelRouter(
        local_model=local_model,
        cloud_model=settings.router_cloud_model,
        cloud_enabled=settings.router_cloud_enabled,
        complexity_char_threshold=settings.router_complexity_char_threshold,
    )

    mcp_registry = McpClientRegistry()
    stdio_clients = _parse_stdio_mcp_servers(settings.mcp_stdio_servers_json)
    for client in stdio_clients:
        mcp_registry.attach_server(client)

    notes_connector = NotesKnowledgeSyncConnector()
    vault_dir = (
        settings.notes_vault_dir.expanduser().resolve()
        if settings.notes_vault_dir is not None
        else (settings.data_dir / "vault")
    )

    mail_client: ImapSmtpMailClient | None = None
    mail_password = _reveal_secret(settings.mail_password)
    if (
        settings.mail_imap_host
        and settings.mail_smtp_host
        and settings.mail_username
        and mail_password
    ):
        mail_client = ImapSmtpMailClient(
            ImapSmtpConfig(
                imap_host=settings.mail_imap_host.strip(),
                smtp_host=settings.mail_smtp_host.strip(),
                username=settings.mail_username.strip(),
                password=mail_password,
                imap_port=settings.mail_imap_port,
                smtp_port=settings.mail_smtp_port,
                use_ssl=settings.mail_use_ssl,
            )
        )

    allowed_senders: dict[MessagingPlatform, set[str]] = {
        MessagingPlatform.TELEGRAM: set(settings.telegram_allowed_senders),
        MessagingPlatform.DISCORD: set(settings.discord_allowed_senders),
        MessagingPlatform.WHATSAPP: set(settings.whatsapp_allowed_senders),
    }
    messaging_bridge = RemoteMessagingBridge(
        allowed_senders=allowed_senders,
        command_handler=command_handler,
    )

    telegram_transport: TelegramBotTransport | None = None
    telegram_token = _reveal_secret(settings.telegram_bot_token)
    if telegram_token and telegram_token.strip():
        telegram_transport = TelegramBotTransport(
            telegram_token.strip(),
            api_base=settings.telegram_api_base,
        )

    return Section8EcosystemBundle(
        router=router,
        mcp_registry=mcp_registry,
        notes_connector=notes_connector,
        notes_vault_dir=vault_dir,
        notes_vault_target=settings.notes_vault_target,
        messaging_bridge=messaging_bridge,
        mail_client=mail_client,
        telegram_transport=telegram_transport,
        stdio_clients=stdio_clients,
    )


def bootstrap_mainwindow_section8(
    window: Any,
    settings: Settings | None = None,
    *,
    command_handler: Callable[[IncomingBotMessage], Awaitable[str] | str] | None = None,
    start_timers: bool = True,
) -> Section8EcosystemBundle:
    """Build Section 8/9 services from Settings, attach to MainWindow, and start timers."""
    resolved = settings if settings is not None else get_settings()
    bundle = build_section8_ecosystem(resolved, command_handler=command_handler)
    window.attach_section8_ecosystem(
        router=bundle.router,
        mcp_registry=bundle.mcp_registry,
        messaging_bridge=bundle.messaging_bridge,
        notes_connector=bundle.notes_connector,
        notes_vault_dir=bundle.notes_vault_dir,
        notes_vault_target=bundle.notes_vault_target,
        mail_client=bundle.mail_client,
        telegram_transport=bundle.telegram_transport,
    )

    if start_timers and resolved.environment != "testing":
        if bundle.telegram_transport is not None and resolved.telegram_poll_interval_seconds > 0.0:
            window.start_telegram_polling(
                max(1, int(resolved.telegram_poll_interval_seconds * 1000))
            )
        if resolved.notes_vault_poll_interval_seconds > 0.0:
            window.start_vault_sync_polling(
                max(1, int(resolved.notes_vault_poll_interval_seconds * 1000))
            )
        if bundle.mail_client is not None and resolved.mail_poll_interval_seconds > 0.0:
            window.start_mail_triage_polling(
                max(1, int(resolved.mail_poll_interval_seconds * 1000)),
                limit=resolved.mail_triage_fetch_limit,
            )

    return bundle
