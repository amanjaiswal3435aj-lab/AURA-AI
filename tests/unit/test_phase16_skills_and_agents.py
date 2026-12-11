"""Unit tests for Phase 16 modular skills and bounded specialized agents."""

from __future__ import annotations

from typing import Any

import pytest

from aura.skills import (
    BoundedSubAgentRunner,
    SkillDisabledError,
    SkillFailurePolicy,
    SkillMetadata,
    SkillOperationSpec,
    SkillPermissionDeniedError,
    SkillRegistry,
    SpecializedAgentSpec,
)
from aura.tools.contracts import ToolRiskLevel


class _SampleSkill:
    def __init__(self) -> None:
        self._meta = SkillMetadata(
            skill_id="programming_helper",
            name="Programming Helper",
            description="Inspect and modify code safely within granted scope.",
            domain="programming",
            required_permissions=(ToolRiskLevel.READ_ONLY, ToolRiskLevel.LOCAL_WRITE),
            tool_names=("search_files", "read_text_file"),
            operations=(
                SkillOperationSpec(
                    name="inspect_repo",
                    description="Read repository metadata.",
                    required_risk_level=ToolRiskLevel.READ_ONLY,
                ),
                SkillOperationSpec(
                    name="apply_patch",
                    description="Write an approved code change.",
                    required_risk_level=ToolRiskLevel.LOCAL_WRITE,
                    side_effects=True,
                ),
            ),
            failure_policy=SkillFailurePolicy(retryable=False, fallback_mode="report_error"),
        )

    @property
    def metadata(self) -> SkillMetadata:
        return self._meta

    async def execute_operation(
        self,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return {"ok": True, "op": operation, "echo": payload}


@pytest.mark.asyncio
async def test_skill_enable_disable_and_permission_enforcement() -> None:
    registry = SkillRegistry()
    skill = _SampleSkill()
    registry.register(skill, granted_permissions=[ToolRiskLevel.READ_ONLY])

    res = await registry.invoke("programming_helper", "inspect_repo", {"path": "src"})
    assert res["ok"] is True

    with pytest.raises(SkillPermissionDeniedError):
        await registry.invoke("programming_helper", "apply_patch", {"file": "a.py"})

    registry.set_permissions(
        "programming_helper",
        [ToolRiskLevel.READ_ONLY, ToolRiskLevel.LOCAL_WRITE],
    )
    patched = await registry.invoke("programming_helper", "apply_patch", {"file": "a.py"})
    assert patched["op"] == "apply_patch"

    registry.set_enabled("programming_helper", False)
    assert "programming_helper" not in {m.skill_id for m in registry.list_skills(enabled_only=True)}
    with pytest.raises(SkillDisabledError):
        await registry.invoke("programming_helper", "inspect_repo", {})


@pytest.mark.asyncio
async def test_bounded_subagent_cannot_escalate_privileges() -> None:
    registry = SkillRegistry()
    registry.register(
        _SampleSkill(),
        granted_permissions=[ToolRiskLevel.READ_ONLY, ToolRiskLevel.LOCAL_WRITE],
    )
    runner = BoundedSubAgentRunner(registry)
    runner.register_agent(
        SpecializedAgentSpec(
            agent_id="research_agent",
            domain="research",
            allowed_skills=("programming_helper",),
            max_risk_level=ToolRiskLevel.READ_ONLY,
            allow_privilege_escalation=True,
        )
    )

    assert runner.get_agent("research_agent").allow_privilege_escalation is False
    ok = await runner.run_step("research_agent", "programming_helper", "inspect_repo", {})
    assert ok["ok"] is True

    with pytest.raises(SkillPermissionDeniedError):
        await runner.run_step("research_agent", "programming_helper", "apply_patch", {})
