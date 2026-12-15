"""Unit tests for Section 8 HybridModelRouter and McpClientRegistry / McpLocalServer."""

from __future__ import annotations

import pytest

from aura.integrations.mcp_bridge import McpBridgeError, McpClientRegistry, McpLocalServer
from aura.routing.hybrid_router import HybridModelRouter, RouteTarget


def test_hybrid_router_privacy_offline_and_cloud_escalation() -> None:
    router = HybridModelRouter(local_model="qwen2.5-coder:7b", cloud_model="gpt-4o")

    simple = router.decide("hi", is_online=True)
    assert simple.target == RouteTarget.LOCAL_OLLAMA
    assert simple.escalated is False

    private = router.decide("Store my bank password and private key securely", is_online=True)
    assert private.target == RouteTarget.LOCAL_OLLAMA
    assert private.reason == "privacy_sensitive_prompt"

    offline = router.decide("Architect a distributed multi-file system", is_online=False)
    assert offline.target == RouteTarget.LOCAL_OLLAMA
    assert offline.reason == "offline_or_cloud_disabled"

    complex_online = router.decide(
        "Architect and refactor a multi-file algorithm with formal proof",
        is_online=True,
    )
    assert complex_online.target == RouteTarget.CLOUD
    assert complex_online.escalated is True


@pytest.mark.asyncio
async def test_mcp_server_and_client_registry_approval_flow() -> None:
    server = McpLocalServer("github-mcp")
    server.register_tool(
        "search_issues",
        "Search repository issues",
        lambda args: {"query": args.get("q", ""), "count": 2},
        requires_approval=False,
    )
    server.register_tool(
        "close_issue",
        "Close an issue",
        lambda args: {"closed": args.get("issue_number")},
        requires_approval=True,
    )

    registry = McpClientRegistry()
    registry.attach_server(server)
    assert registry.server_names() == ["github-mcp"]
    assert len(registry.discover_tools()) == 2

    read_res = await registry.invoke("github-mcp", "search_issues", {"q": "bug"})
    assert read_res["count"] == 2

    with pytest.raises(McpBridgeError, match="requires explicit approval"):
        await registry.invoke("github-mcp", "close_issue", {"issue_number": 42}, approved=False)

    write_res = await registry.invoke(
        "github-mcp", "close_issue", {"issue_number": 42}, approved=True
    )
    assert write_res["closed"] == 42
