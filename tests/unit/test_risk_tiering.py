"""Unit tests for Slice 2.3: Human-in-the-Loop Risk Tiering (Tiers 0-2)."""

from __future__ import annotations

from aura.agents.dag_planner import SubAgentRole
from aura.agents.risk_tiering import (
    ActionRiskRequest,
    ApprovalOutcome,
    DiffPreview,
    RiskApprovalGate,
    RiskTier,
)


def test_tier0_read_only_auto_approves() -> None:
    gate = RiskApprovalGate()
    req = ActionRiskRequest(
        action_id="a1",
        action_type="read_file",
        target="src/aura/agents/dag_planner.py",
        role=SubAgentRole.RESEARCH,
    )
    decision = gate.evaluate(req)
    assert decision.tier == RiskTier.TIER_0_READ_ONLY
    assert decision.approved is True
    assert decision.outcome == ApprovalOutcome.AUTO_APPROVED
    assert len(gate.audit_log) == 1


def test_tier1_reversible_write_notifies_and_batch_approves() -> None:
    notifications: list[str] = []
    gate = RiskApprovalGate(
        notify_tier1=lambda req, _dec: notifications.append(req.action_id),
    )

    r1 = ActionRiskRequest(
        action_id="n1",
        action_type="create_note",
        target="notes/sprint.md",
        role=SubAgentRole.FILE_OPS,
    )
    r2 = ActionRiskRequest(
        action_id="d1",
        action_type="draft_email",
        target="team@example.com",
        role=SubAgentRole.COMMUNICATIONS,
    )

    dec1 = gate.evaluate(r1)
    gate.evaluate(r2)
    assert dec1.tier == RiskTier.TIER_1_REVERSIBLE_WRITE
    assert dec1.approved is False
    assert dec1.outcome == ApprovalOutcome.DEFERRED_TIER1
    assert len(gate.pending_tier1) == 2
    assert notifications == ["n1", "d1"]

    batch_decisions = gate.approve_tier1_batch()
    assert len(batch_decisions) == 2
    assert all(d.approved and d.outcome == ApprovalOutcome.BATCH_APPROVED for d in batch_decisions)
    assert gate.pending_tier1 == []


def test_tier2_high_impact_diff_preview_and_confirmation() -> None:
    seen_previews: list[DiffPreview] = []

    def _confirm(req: ActionRiskRequest, preview: DiffPreview) -> bool:
        seen_previews.append(preview)
        return req.action_type == "run_shell_command"

    gate = RiskApprovalGate(confirm_tier2=_confirm)

    shell_req = ActionRiskRequest(
        action_id="s1",
        action_type="run_shell_command",
        target="D:/AURA AI",
        role=SubAgentRole.CODING,
        payload={"command": "ruff check src tests"},
    )
    shell_dec = gate.evaluate(shell_req)
    assert shell_dec.tier == RiskTier.TIER_2_HIGH_IMPACT
    assert shell_dec.approved is True
    assert shell_dec.outcome == ApprovalOutcome.APPROVED
    assert len(seen_previews) == 1
    assert "ruff check src tests" in seen_previews[0].format_text()

    delete_req = ActionRiskRequest(
        action_id="del1",
        action_type="delete_file",
        target="src/old_module.py",
        role=SubAgentRole.FILE_OPS,
        before_text="def old():\n    return 1\n",
        after_text="",
    )
    del_dec = gate.evaluate(delete_req)
    assert del_dec.tier == RiskTier.TIER_2_HIGH_IMPACT
    assert del_dec.approved is False
    assert del_dec.outcome == ApprovalOutcome.DENIED
    assert del_dec.preview is not None
    assert "--- a/src/old_module.py" in del_dec.preview.unified_diff
