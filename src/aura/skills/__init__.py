"""Phase 16 modular skills and bounded specialized agents package."""

from aura.skills.builtin import build_builtin_skills, register_builtin_skills
from aura.skills.contracts import (
    RegisteredSkillEntry,
    Skill,
    SkillFailurePolicy,
    SkillHandler,
    SkillMetadata,
    SkillOperationSpec,
    SpecializedAgentSpec,
)
from aura.skills.registry import (
    BoundedSubAgentRunner,
    SkillDisabledError,
    SkillNotFoundError,
    SkillPermissionDeniedError,
    SkillRegistry,
)

__all__ = [
    "BoundedSubAgentRunner",
    "RegisteredSkillEntry",
    "Skill",
    "SkillDisabledError",
    "SkillFailurePolicy",
    "SkillHandler",
    "SkillMetadata",
    "SkillNotFoundError",
    "SkillOperationSpec",
    "SkillPermissionDeniedError",
    "SkillRegistry",
    "SpecializedAgentSpec",
    "build_builtin_skills",
    "register_builtin_skills",
]
