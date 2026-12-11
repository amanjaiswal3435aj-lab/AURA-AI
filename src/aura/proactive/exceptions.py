"""Exception hierarchy for Phase 15 proactive assistant services."""

from aura.core.exceptions import AuraError


class ProactiveError(AuraError):
    """Base exception for proactive scheduling, rules, and notifications."""


class ProactiveValidationError(ProactiveError):
    """Raised when a schedule, task, rule, or notification payload is invalid."""


class ProactiveNotFoundError(ProactiveError):
    """Raised when a scheduled task, run, rule, or notification does not exist."""


class ProactiveScheduleError(ProactiveError):
    """Raised when timezone resolution or recurrence computation fails."""


class ProactivePermissionError(ProactiveError):
    """Raised when a proactive task violates user configuration or permission rules."""


class ProactiveStateError(ProactiveError):
    """Raised when an operation is invalid for the current scheduler or task state."""
