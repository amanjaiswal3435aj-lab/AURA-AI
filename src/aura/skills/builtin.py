"""Built-in modular skill descriptors mapped onto AURA's existing tool domains."""

from __future__ import annotations

from typing import Any

from aura.skills.contracts import (
    SkillFailurePolicy,
    SkillMetadata,
    SkillOperationSpec,
)
from aura.skills.registry import SkillRegistry
from aura.tools.contracts import ToolRiskLevel
from aura.tools.registry import ToolRegistry


class _DomainToolSkill:
    """Declarative skill bound to existing registered tools and operations."""

    def __init__(self, metadata: SkillMetadata) -> None:
        self._metadata = metadata

    @property
    def metadata(self) -> SkillMetadata:
        return self._metadata

    async def execute_operation(
        self,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        op_names = {op.name for op in self._metadata.operations}
        if operation not in op_names:
            raise ValueError(
                f"Unsupported operation '{operation}' for skill '{self._metadata.skill_id}'."
            )
        return {
            "skill_id": self._metadata.skill_id,
            "domain": self._metadata.domain,
            "operation": operation,
            "tool_names": list(self._metadata.tool_names),
            "payload": dict(payload),
        }


def build_builtin_skills() -> tuple[_DomainToolSkill, ...]:
    """Construct built-in skill definitions across AURA's existing capability domains."""
    default_policy = SkillFailurePolicy(retryable=False, fallback_mode="report_error")
    return (
        _DomainToolSkill(
            SkillMetadata(
                skill_id="files_and_code",
                name="Files and Code Management",
                description="Search, read, and organize files within approved workspace roots.",
                domain="files",
                required_permissions=(ToolRiskLevel.READ_ONLY, ToolRiskLevel.LOCAL_WRITE),
                tool_names=(
                    "search_files",
                    "read_text_file",
                    "preview_organize_folder",
                    "apply_organize_folder",
                ),
                operations=(
                    SkillOperationSpec(
                        name="search_and_read",
                        description="Search approved directories and read text files.",
                        required_risk_level=ToolRiskLevel.READ_ONLY,
                    ),
                    SkillOperationSpec(
                        name="organize_files",
                        description="Preview or organize files inside approved directories.",
                        required_risk_level=ToolRiskLevel.LOCAL_WRITE,
                        side_effects=True,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="windows_desktop",
                name="Windows Desktop Operations",
                description="Manage supported Windows applications, windows, and UI actions.",
                domain="windows",
                required_permissions=(ToolRiskLevel.READ_ONLY, ToolRiskLevel.SYSTEM_ACTION),
                tool_names=("activate_window",),
                operations=(
                    SkillOperationSpec(
                        name="manage_window",
                        description="Inspect or activate allowed application windows.",
                        required_risk_level=ToolRiskLevel.SYSTEM_ACTION,
                        side_effects=True,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="browser_research",
                name="Browser Navigation and Research",
                description="Navigate and extract text from pages in an isolated browser context.",
                domain="browser",
                required_permissions=(ToolRiskLevel.EXTERNAL_NETWORK,),
                tool_names=(
                    "browser_close_tab",
                    "browser_download_file",
                    "browser_extract_text",
                    "browser_fill_form",
                ),
                operations=(
                    SkillOperationSpec(
                        name="extract_and_research",
                        description="Extract text or interact with web pages under policy.",
                        required_risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                        side_effects=True,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="knowledge_retrieval",
                name="Personal Knowledge Retrieval",
                description="Query indexed personal documents with source citations.",
                domain="knowledge",
                required_permissions=(ToolRiskLevel.READ_ONLY,),
                tool_names=(),
                operations=(
                    SkillOperationSpec(
                        name="query_knowledge",
                        description="Search and retrieve grounded knowledge chunks.",
                        required_risk_level=ToolRiskLevel.READ_ONLY,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="productivity_proactive",
                name="Productivity and Proactive Scheduling",
                description="Manage reminders, schedules, rules, and notifications.",
                domain="productivity",
                required_permissions=(ToolRiskLevel.READ_ONLY, ToolRiskLevel.LOCAL_WRITE),
                tool_names=(),
                operations=(
                    SkillOperationSpec(
                        name="inspect_schedule",
                        description="Inspect scheduled tasks and notifications.",
                        required_risk_level=ToolRiskLevel.READ_ONLY,
                    ),
                    SkillOperationSpec(
                        name="configure_schedule",
                        description="Create or update user-configured schedules and rules.",
                        required_risk_level=ToolRiskLevel.LOCAL_WRITE,
                        side_effects=True,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="external_integrations",
                name="External Service Integrations",
                description="Interact with authorized third-party connectors and workflows.",
                domain="integrations",
                required_permissions=(ToolRiskLevel.EXTERNAL_NETWORK,),
                tool_names=(),
                operations=(
                    SkillOperationSpec(
                        name="run_integration_action",
                        description="Execute authorized external connector operations.",
                        required_risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                        side_effects=True,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
        _DomainToolSkill(
            SkillMetadata(
                skill_id="system_monitoring",
                name="System Telemetry and Monitoring",
                description="Read local CPU, memory, disk, and process telemetry.",
                domain="system",
                required_permissions=(ToolRiskLevel.READ_ONLY,),
                tool_names=(),
                operations=(
                    SkillOperationSpec(
                        name="read_telemetry",
                        description="Inspect read-only local system metrics.",
                        required_risk_level=ToolRiskLevel.READ_ONLY,
                    ),
                ),
                failure_policy=default_policy,
                doc_ref="docs/development-roadmap.md#phase-16",
            )
        ),
    )


def register_builtin_skills(
    skill_registry: SkillRegistry,
    tool_registry: ToolRegistry | None = None,
) -> tuple[SkillMetadata, ...]:
    """Register all built-in skills into SkillRegistry without mutating ToolRegistry."""
    _ = tool_registry
    registered: list[SkillMetadata] = []
    for skill in build_builtin_skills():
        registered.append(skill_registry.register(skill))
    return tuple(registered)
