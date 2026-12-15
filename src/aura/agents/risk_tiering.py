"""Human-in-the-Loop risk tiering (Tiers 0-2) with diff and action previews."""

from __future__ import annotations

import difflib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any

from aura.agents.dag_planner import DagTaskNode, SubAgentRole


class RiskTier(IntEnum):
    """Human-in-the-loop risk classification for agent actions."""

    TIER_0_READ_ONLY = 0
    TIER_1_REVERSIBLE_WRITE = 1
    TIER_2_HIGH_IMPACT = 2


class ApprovalOutcome(StrEnum):
    """Decision outcome produced by a RiskApprovalGate."""

    AUTO_APPROVED = "auto_approved"
    BATCH_APPROVED = "batch_approved"
    APPROVED = "approved"
    DEFERRED_TIER1 = "deferred_tier1"
    PENDING_CONFIRMATION = "pending_confirmation"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class DiffPreview:
    """Human-readable diff or structured action preview for Tier 2 confirmations."""

    target: str
    summary: str
    unified_diff: str = ""
    action_details: dict[str, Any] = field(default_factory=dict)

    def format_text(self) -> str:
        lines = [f"Target: {self.target}", f"Summary: {self.summary}"]
        if self.unified_diff:
            lines.append(self.unified_diff)
        elif self.action_details:
            lines.append(json.dumps(self.action_details, indent=2, default=str))
        return "\n".join(lines)


def build_diff_preview(
    target: str,
    *,
    before_text: str | None = None,
    after_text: str | None = None,
    action_details: Mapping[str, Any] | None = None,
    summary: str | None = None,
) -> DiffPreview:
    """Build a unified diff preview for text changes or a structured action preview."""
    details = dict(action_details) if action_details else {}
    diff_text = ""
    if before_text is not None and after_text is not None:
        diff_lines = list(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile=f"a/{target}",
                tofile=f"b/{target}",
            )
        )
        diff_text = "".join(diff_lines)
    elif before_text is not None and after_text is None:
        diff_lines = list(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                [],
                fromfile=f"a/{target}",
                tofile="/dev/null",
            )
        )
        diff_text = "".join(diff_lines)

    resolved_summary = summary or (
        f"Modify {target}" if before_text is not None else f"High-impact action on {target}"
    )
    return DiffPreview(
        target=target,
        summary=resolved_summary,
        unified_diff=diff_text,
        action_details=details,
    )


@dataclass(frozen=True, slots=True)
class ActionRiskRequest:
    """Candidate action evaluated by the human-in-the-loop risk gate."""

    action_id: str
    action_type: str
    target: str
    role: SubAgentRole = SubAgentRole.CODING
    tool_name: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    before_text: str | None = None
    after_text: str | None = None
    explicit_tier: RiskTier | None = None

    @classmethod
    def from_task_node(
        cls,
        node: DagTaskNode,
        *,
        action_type: str | None = None,
        target: str | None = None,
        tool_name: str | None = None,
    ) -> ActionRiskRequest:
        resolved_type = action_type or str(node.inputs.get("action_type") or "task_step")
        resolved_target = target or str(node.inputs.get("target") or node.title)
        before_raw = node.inputs.get("before_text")
        after_raw = node.inputs.get("after_text")
        return cls(
            action_id=node.task_id,
            action_type=resolved_type,
            target=resolved_target,
            role=node.role,
            tool_name=tool_name,
            payload=dict(node.inputs),
            before_text=str(before_raw) if before_raw is not None else None,
            after_text=str(after_raw) if after_raw is not None else None,
        )


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """Result of evaluating an ActionRiskRequest through RiskApprovalGate."""

    request_id: str
    tier: RiskTier
    outcome: ApprovalOutcome
    approved: bool
    reason: str
    preview: DiffPreview | None = None


Tier2Confirmer = Callable[[ActionRiskRequest, DiffPreview], bool]
Tier1Notifier = Callable[[ActionRiskRequest, ApprovalDecision], None]


_TIER2_TOKENS = (
    "delete",
    "remove",
    "unlink",
    "shell",
    "bash",
    "powershell",
    "exec",
    "run_command",
    "send_message",
    "send_email",
    "dispatch",
    "form_submit",
    "submit_form",
    "browser_submit",
    "drop_table",
)

_TIER1_TOKENS = (
    "create_note",
    "draft_email",
    "draft_message",
    "write_note",
    "edit_draft",
    "save_draft",
    "update_note",
    "create_file",
    "write_file",
)

_TIER0_TOKENS = (
    "read",
    "search",
    "list",
    "get_",
    "inspect",
    "metrics",
    "status",
    "view",
    "check_",
)


class RiskApprovalGate:
    """Enforces Tier 0 auto-approval, Tier 1 notify/batch-approve, and Tier 2 confirmation."""

    def __init__(
        self,
        *,
        confirm_tier2: Tier2Confirmer | None = None,
        notify_tier1: Tier1Notifier | None = None,
        auto_batch_tier1: bool = False,
    ) -> None:
        self._confirm_tier2 = confirm_tier2
        self._notify_tier1 = notify_tier1
        self._auto_batch_tier1 = auto_batch_tier1
        self._pending_tier1: list[ActionRiskRequest] = []
        self._audit_log: list[ApprovalDecision] = []

    @property
    def pending_tier1(self) -> list[ActionRiskRequest]:
        return list(self._pending_tier1)

    @property
    def audit_log(self) -> list[ApprovalDecision]:
        return list(self._audit_log)

    def classify_tier(self, request: ActionRiskRequest) -> RiskTier:
        """Classify an action into RiskTier 0, 1, or 2."""
        if request.explicit_tier is not None:
            return RiskTier(request.explicit_tier)

        combined = f"{request.action_type} {request.tool_name or ''}".lower()
        if any(tok in combined for tok in _TIER2_TOKENS):
            return RiskTier.TIER_2_HIGH_IMPACT
        if any(tok in combined for tok in _TIER1_TOKENS):
            return RiskTier.TIER_1_REVERSIBLE_WRITE
        if any(tok in combined for tok in _TIER0_TOKENS):
            return RiskTier.TIER_0_READ_ONLY

        if request.role in (SubAgentRole.WEB_AUTOMATION, SubAgentRole.COMMUNICATIONS):
            return RiskTier.TIER_2_HIGH_IMPACT
        if request.role in (SubAgentRole.CODING, SubAgentRole.FILE_OPS):
            return RiskTier.TIER_1_REVERSIBLE_WRITE
        return RiskTier.TIER_0_READ_ONLY

    def build_preview(self, request: ActionRiskRequest, tier: RiskTier) -> DiffPreview:
        """Create a DiffPreview / action summary for inspection and Tier 2 confirmation."""
        action_summary = {
            "action_type": request.action_type,
            "tool": request.tool_name or "(none)",
            "role": request.role.value,
            **{k: v for k, v in request.payload.items() if k != "verification"},
        }
        return build_diff_preview(
            request.target,
            before_text=request.before_text,
            after_text=request.after_text,
            action_details=action_summary,
            summary=f"Tier {tier.value} action '{request.action_type}' on '{request.target}'",
        )

    def evaluate(
        self,
        request: ActionRiskRequest,
        *,
        confirm_tier2: Tier2Confirmer | None = None,
    ) -> ApprovalDecision:
        """Evaluate a request according to its risk tier and record an audit decision."""
        tier = self.classify_tier(request)
        preview = self.build_preview(request, tier)

        if tier == RiskTier.TIER_0_READ_ONLY:
            decision = ApprovalDecision(
                request_id=request.action_id,
                tier=tier,
                outcome=ApprovalOutcome.AUTO_APPROVED,
                approved=True,
                reason="Tier 0 read-only action auto-approved.",
                preview=preview,
            )
            self._audit_log.append(decision)
            return decision

        if tier == RiskTier.TIER_1_REVERSIBLE_WRITE:
            if self._auto_batch_tier1:
                decision = ApprovalDecision(
                    request_id=request.action_id,
                    tier=tier,
                    outcome=ApprovalOutcome.BATCH_APPROVED,
                    approved=True,
                    reason="Tier 1 reversible write approved in batch mode.",
                    preview=preview,
                )
            else:
                self._pending_tier1.append(request)
                decision = ApprovalDecision(
                    request_id=request.action_id,
                    tier=tier,
                    outcome=ApprovalOutcome.DEFERRED_TIER1,
                    approved=False,
                    reason="Tier 1 reversible write queued for notification or batch approval.",
                    preview=preview,
                )
            self._audit_log.append(decision)
            if self._notify_tier1 is not None:
                self._notify_tier1(request, decision)
            return decision

        confirmer = confirm_tier2 or self._confirm_tier2
        if confirmer is None:
            decision = ApprovalDecision(
                request_id=request.action_id,
                tier=RiskTier.TIER_2_HIGH_IMPACT,
                outcome=ApprovalOutcome.PENDING_CONFIRMATION,
                approved=False,
                reason=(
                    "Tier 2 high-impact action requires explicit confirmation with diff preview."
                ),
                preview=preview,
            )
        elif confirmer(request, preview):
            decision = ApprovalDecision(
                request_id=request.action_id,
                tier=RiskTier.TIER_2_HIGH_IMPACT,
                outcome=ApprovalOutcome.APPROVED,
                approved=True,
                reason="Tier 2 high-impact action explicitly confirmed by user.",
                preview=preview,
            )
        else:
            decision = ApprovalDecision(
                request_id=request.action_id,
                tier=RiskTier.TIER_2_HIGH_IMPACT,
                outcome=ApprovalOutcome.DENIED,
                approved=False,
                reason="Tier 2 high-impact action declined by user.",
                preview=preview,
            )
        self._audit_log.append(decision)
        return decision

    def approve_tier1_batch(
        self,
        requests: Sequence[ActionRiskRequest] | None = None,
    ) -> list[ApprovalDecision]:
        """Batch-approve queued Tier 1 requests (or an explicit sequence) and log decisions."""
        items = list(requests) if requests is not None else list(self._pending_tier1)
        if requests is None:
            self._pending_tier1.clear()

        decisions: list[ApprovalDecision] = []
        for req in items:
            preview = self.build_preview(req, RiskTier.TIER_1_REVERSIBLE_WRITE)
            decision = ApprovalDecision(
                request_id=req.action_id,
                tier=RiskTier.TIER_1_REVERSIBLE_WRITE,
                outcome=ApprovalOutcome.BATCH_APPROVED,
                approved=True,
                reason="Tier 1 reversible write batch-approved.",
                preview=preview,
            )
            self._audit_log.append(decision)
            decisions.append(decision)
        return decisions
