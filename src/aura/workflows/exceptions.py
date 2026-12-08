"""Typed exceptions for Phase 12 workflow validation, approvals, and checkpoints."""


class WorkflowError(Exception):
    """Base exception for workflow definition, execution, and persistence errors."""


class WorkflowGraphError(WorkflowError):
    """Raised when a workflow dependency graph contains cycles or missing references."""


class WorkflowApprovalRequiredError(WorkflowError):
    """Raised when a mutating or large workflow is executed without plan approval."""


class WorkflowNotFoundError(WorkflowError):
    """Raised when a requested workflow run or template does not exist."""


class WorkflowCheckpointError(WorkflowError):
    """Raised when a checkpoint is missing, corrupted, or unsafe to resume."""


class WorkflowStateError(WorkflowError):
    """Raised when WorkflowEngine is used before lifecycle startup or after shutdown."""
