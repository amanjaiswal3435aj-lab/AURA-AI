"""Unit tests for Section 8 Markdown vault sync and JSON-RPC stdio MCP client."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from aura.integrations.mcp_bridge import (
    McpBridgeError,
    McpClientRegistry,
    McpStdioClient,
)
from aura.integrations.notes_sync import NotesKnowledgeSyncConnector

_MOCK_STDIO_SERVER = """
import json
import sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "serverInfo": {"name": "mock-stdio"}}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": "read_status",
                    "description": "Read system status",
                    "inputSchema": {"type": "object"},
                },
                {
                    "name": "delete_item",
                    "description": "Delete an item",
                    "requiresApproval": True,
                    "inputSchema": {"type": "object"},
                },
            ]
        }
    elif method == "tools/call":
        result = {"tool": params.get("name"), "args": params.get("arguments", {})}
    else:
        sys.stdout.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"message": "unknown"}}) + "\\n"
        )
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_notes_connector_sync_vault_directory_bidirectional(tmp_path: Path) -> None:
    vault = tmp_path / "obsidian_vault"
    vault.mkdir()
    (vault / "project-plan.md").write_text(
        "# Project Plan\n\n- [ ] Review PR\nInitial architecture notes.\n",
        encoding="utf-8",
    )

    connector = NotesKnowledgeSyncConnector()
    connector.push_note(
        "daily-note",
        "Daily Note",
        "- [ ] Run pytest\nSession summary.",
        target="obsidian",
    )

    synced = connector.sync_vault_directory(vault)
    assert [r.slug for r in synced] == ["daily-note", "project-plan"]
    assert (vault / "daily-note.md").is_file()

    daily_disk = (vault / "daily-note.md").read_text(encoding="utf-8")
    assert "# Daily Note" in daily_disk
    assert "- [ ] Run pytest" in daily_disk

    # Simulate an external edit on disk adding a new checkbox item
    (vault / "daily-note.md").write_text(
        daily_disk + "- [ ] Update docs\n",
        encoding="utf-8",
    )
    connector.sync_vault_directory(vault)
    pulled = connector.pull_note("daily-note")
    assert pulled is not None
    assert pulled.tasks == ["- [ ] Run pytest", "- [ ] Update docs"]


@pytest.mark.asyncio
async def test_mcp_stdio_client_with_registry_and_approval(tmp_path: Path) -> None:
    server_script = tmp_path / "mock_mcp_server.py"
    server_script.write_text(_MOCK_STDIO_SERVER.strip() + "\n", encoding="utf-8")

    stdio_client = McpStdioClient(
        "local-stdio-mcp",
        [sys.executable, "-u", str(server_script)],
        timeout_seconds=5.0,
    )
    registry = McpClientRegistry()
    registry.attach_server(stdio_client)

    try:
        init_res = await stdio_client.initialize()
        assert init_res["serverInfo"]["name"] == "mock-stdio"

        tools = await stdio_client.refresh_tools()
        assert [t.name for t in tools] == ["read_status", "delete_item"]
        assert len(registry.discover_tools("local-stdio-mcp")) == 2

        read_out = await registry.invoke("local-stdio-mcp", "read_status", {"scope": "health"})
        assert read_out == {"tool": "read_status", "args": {"scope": "health"}}

        with pytest.raises(McpBridgeError, match="requires explicit approval"):
            await registry.invoke(
                "local-stdio-mcp",
                "delete_item",
                {"id": 7},
                approved=False,
            )

        del_out = await registry.invoke(
            "local-stdio-mcp",
            "delete_item",
            {"id": 7},
            approved=True,
        )
        assert del_out == {"tool": "delete_item", "args": {"id": 7}}
    finally:
        await registry.close_all()
