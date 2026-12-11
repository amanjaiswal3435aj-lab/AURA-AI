"""Registry and bounded delegation runner for Phase 16 skills and sub-agents."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from aura.skills.contracts import (
    RegisteredSkillEntry,
    Skill,
    SkillMetadata,
    SpecializedAgentSpec,
)
from aura.tools.contracts import ToolRiskLevel, risk_level_rank
from aura.tools.registry import ToolRegistry


class SkillPermissionDeniedError(PermissionError):
    """Raised when a skill or specialized agent operation exceeds granted permissions."""


class SkillDisabledError(RuntimeError):
    """Raised when an operation is invoked on a disabled skill."""


class SkillNotFoundError(LookupError):
    """Raised when a skill is not registered."""


class SkillRegistry:
    """Manage modular skills independently from core application and tool registries."""

    def __init__(self, tool_registry: ToolRegistry | None = None) -> None:
        self._tool_registry = tool_registry
        self._entries: dict[str, RegisteredSkillEntry] = {}

    def register(
        self,
        skill: Skill,
        *,
        enabled: bool | None = None,
        granted_permissions: Iterable[ToolRiskLevel] | None = None,
    ) -> SkillMetadata:
        meta = skill.metadata
        is_enabled = meta.enabled_by_default if enabled is None else enabled
        grants = (
            frozenset(granted_permissions)
            if granted_permissions is not None
            else frozenset(meta.required_permissions)
        )
        self._entries[meta.skill_id] = RegisteredSkillEntry(
            skill=skill,
            enabled=is_enabled,
            granted_permissions=grants,
        )
        return meta

    def set_enabled(self, skill_id: str, enabled: bool) -> RegisteredSkillEntry:
        entry = self._get_entry(skill_id)
        updated = RegisteredSkillEntry(
            skill=entry.skill,
            enabled=enabled,
            granted_permissions=entry.granted_permissions,
        )
        self._entries[skill_id] = updated
        return updated

    def set_permissions(
        self,
        skill_id: str,
        permissions: Iterable[ToolRiskLevel],
    ) -> RegisteredSkillEntry:
        entry = self._get_entry(skill_id)
        updated = RegisteredSkillEntry(
            skill=entry.skill,
            enabled=entry.enabled,
            granted_permissions=frozenset(permissions),
        )
        self._entries[skill_id] = updated
        return updated

    def get_entry(self, skill_id: str) -> RegisteredSkillEntry:
        return self._get_entry(skill_id)

    def list_skills(self, *, enabled_only: bool = False) -> tuple[SkillMetadata, ...]:
        items: list[SkillMetadata] = []
        for entry in self._entries.values():
            if enabled_only and not entry.enabled:
                continue
            items.append(entry.skill.metadata)
        return tuple(items)

    def available_tools(self) -> tuple[str, ...]:
        """Return deduplicated tool names exposed by currently enabled skills."""
        seen: list[str] = []
        for entry in self._entries.values():
            if not entry.enabled:
                continue
            for tname in entry.skill.metadata.tool_names:
                if tname not in seen and (
                    self._tool_registry is None or self._tool_registry.has(tname)
                ):
                    seen.append(tname)
        return tuple(seen)

    async def invoke(
        self,
        skill_id: str,
        operation: str,
        payload: dict[str, Any] | None = None,
        *,
        max_risk_override: ToolRiskLevel | None = None,
    ) -> dict[str, Any]:
        entry = self._get_entry(skill_id)
        if not entry.enabled:
            raise SkillDisabledError(f"Skill '{skill_id}' is currently disabled.")

        meta = entry.skill.metadata
        op_spec = next((op for op in meta.operations if op.name == operation), None)
        required_risk = (
            op_spec.required_risk_level
            if op_spec is not None
            else (
                max(meta.required_permissions, key=risk_level_rank)
                if meta.required_permissions
                else ToolRiskLevel.READ_ONLY
            )
        )

        if max_risk_override is not None and risk_level_rank(required_risk) > risk_level_rank(
            max_risk_override
        ):
            raise SkillPermissionDeniedError(
                f"Operation '{operation}' on skill '{skill_id}' requires "
                f"{required_risk.value}, exceeding agent ceiling {max_risk_override.value}."
            )

        if required_risk not in entry.granted_permissions:
            raise SkillPermissionDeniedError(
                f"Skill '{skill_id}' lacks granted permission '{required_risk.value}' "
                f"for operation '{operation}'."
            )

        return await entry.skill.execute_operation(operation, dict(payload or {}))

    def _get_entry(self, skill_id: str) -> RegisteredSkillEntry:
        try:
            return self._entries[skill_id]
        except KeyError as exc:
            raise SkillNotFoundError(f"Unknown skill '{skill_id}'.") from exc


class BoundedSubAgentRunner:
    """Execute a specialized sub-agent inside an explicit skill/tool/risk sandbox."""

    def __init__(self, skill_registry: SkillRegistry) -> None:
        self._skill_registry = skill_registry
        self._agents: dict[str, SpecializedAgentSpec] = {}

    def register_agent(self, spec: SpecializedAgentSpec) -> None:
        # Never allow sub-agents to bypass their declared ceiling via privilege escalation.
        sanitized = spec.model_copy(update={"allow_privilege_escalation": False})
        self._agents[sanitized.agent_id] = sanitized

    def get_agent(self, agent_id: str) -> SpecializedAgentSpec:
        return self._agents[agent_id]

    async def run_step(
        self,
        agent_id: str,
        skill_id: str,
        operation: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = self._agents[agent_id]
        if skill_id not in spec.allowed_skills:
            raise SkillPermissionDeniedError(
                f"Agent '{agent_id}' is not permitted to use skill '{skill_id}'."
            )
        return await self._skill_registry.invoke(
            skill_id,
            operation,
            payload,
            max_risk_override=spec.max_risk_level,
        )
