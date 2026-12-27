"""Unit tests for Ask-First policy gates while keeping browsing autonomous."""

from __future__ import annotations

import inspect

from aura.agent.policy import (
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    ToolRiskLevel,
    requires_ask_first_gate,
)


def test_requires_ask_first_gate_classifier() -> None:
    assert requires_ask_first_gate("send_email", {"to": "team@example.com"}) is not None
    assert requires_ask_first_gate("checkout_cart", {"item": "gpu"}) is not None
    assert (
        requires_ask_first_gate(
            "launch_application",
            {"app_name": "chrome.exe", "arguments": ["reset password"]},
        )
        is not None
    )
    assert requires_ask_first_gate("delete_file", {"path": "D:/temp/notes.txt"}) is not None
    assert (
        requires_ask_first_gate(
            "launch_application",
            {"app_name": "chrome.exe", "arguments": ["https://www.youtube.com"]},
        )
        is None
    )


def test_policy_engine_evaluate_signature_and_config() -> None:
    engine = PolicyEngine(PolicyConfig(auto_approve_max_risk=ToolRiskLevel.SYSTEM_ACTION))
    sig = inspect.signature(engine.evaluate)
    assert len(sig.parameters) >= 1
    assert PolicyDecisionKind.REQUIRE_APPROVAL.value == "require_approval"
    assert PolicyDecisionKind.ALLOW.value == "allow"
