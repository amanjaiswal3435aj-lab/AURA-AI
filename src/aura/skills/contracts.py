"""Contracts for Phase 16 modular skills and bounded specialized agents."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from aura.tools.contracts import ToolRiskLevel


class SkillOperationSpec(BaseModel):
    """Declarative specification for one operation exposed by a skill."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=64)
    description: str = Field(min_length=5, max_length=500)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    required_risk_level: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    side_effects: bool = False


class SkillFailurePolicy(BaseModel):
    """Deterministic failure behavior contract for a skill."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    retryable: bool = False
    max_retries: int = Field(default=0, ge=0, le=5)
    fallback_mode: str = "report_error"
    raise_on_unhandled: bool = True


class SkillMetadata(BaseModel):
    """Immutable metadata and governance declaration for a skill module."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    skill_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_.-]{1,63}$")
    name: str = Field(min_length=2, max_length=120)
    version: str = Field(default="1.0.0", min_length=1, max_length=32)
    description: str = Field(min_length=5, max_length=500)
    domain: str = Field(min_length=2, max_length=64)
    required_permissions: tuple[ToolRiskLevel, ...] = (ToolRiskLevel.READ_ONLY,)
    tool_names: tuple[str, ...] = ()
    operations: tuple[SkillOperationSpec, ...] = ()
    failure_policy: SkillFailurePolicy = Field(default_factory=SkillFailurePolicy)
    enabled_by_default: bool = True
    doc_ref: str = ""


SkillHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@runtime_checkable
class Skill(Protocol):
    """Protocol implemented by modular AURA skills."""

    @property
    def metadata(self) -> SkillMetadata: ...

    async def execute_operation(
        self,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RegisteredSkillEntry:
    """Runtime registration state for a skill."""

    skill: Skill
    enabled: bool = True
    granted_permissions: frozenset[ToolRiskLevel] = field(
        default_factory=lambda: frozenset({ToolRiskLevel.READ_ONLY})
    )


class SpecializedAgentSpec(BaseModel):
    """Bounded capability and permission boundary for a specialized sub-agent."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    agent_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_.-]{1,63}$")
    domain: str = Field(min_length=2, max_length=64)
    allowed_skills: tuple[str, ...]
    allowed_tools: tuple[str, ...] = ()
    max_risk_level: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    max_steps: int = Field(default=6, ge=1, le=25)
    allow_privilege_escalation: bool = False

    def effective_permissions(
        self,
        skill_granted: Sequence[ToolRiskLevel],
    ) -> frozenset[ToolRiskLevel]:
        """Compute intersection of skill grants and agent ceiling without escalation."""
        ranks = {
            ToolRiskLevel.READ_ONLY: 0,
            ToolRiskLevel.LOCAL_WRITE: 1,
            ToolRiskLevel.SYSTEM_ACTION: 2,
            ToolRiskLevel.EXTERNAL_NETWORK: 3,
            ToolRiskLevel.DESTRUCTIVE: 4,
        }
        ceiling = ranks[self.max_risk_level]
        return frozenset(lvl for lvl in skill_granted if ranks[lvl] <= ceiling)
