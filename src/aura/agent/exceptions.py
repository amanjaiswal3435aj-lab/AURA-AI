"""Agent orchestration, policy, approval, and execution-limit exceptions."""

from aura.core.exceptions import AuraError


class AgentError(AuraError):
    """Base exception for agent planning, policy, and controlled execution."""


class AgentConfigurationError(AgentError):
    """Raised when agent or policy configuration is invalid."""


class PolicyDeniedError(AgentError):
    """Raised when deterministic policy denies a tool invocation."""


class ApprovalRequiredError(AgentError):
    """Raised when a tool requires explicit user approval before running."""


class ApprovalDeniedError(AgentError):
    """Raised when an approval request is rejected by the user or handler."""


class ExecutionLimitExceededError(AgentError):
    """Raised when a task exceeds configured step, call, or time limits."""


class PlanningError(AgentError):
    """Raised when task interpretation or plan generation fails validation."""
