"""Tool subsystem exception hierarchy for AURA AI."""

from aura.core.exceptions import AuraError


class ToolError(AuraError):
    """Base exception for tool registration, validation, and execution failures."""


class ToolRegistrationError(ToolError):
    """Raised when a tool violates registration or strict schema rules."""


class ToolNotFoundError(ToolError):
    """Raised when a requested tool is not registered."""

    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        super().__init__(f"Tool '{tool_name}' is not registered.")


class ToolValidationError(ToolError):
    """Raised when tool invocation arguments fail strict schema validation."""


class ToolResultValidationError(ToolError):
    """Raised when a tool's return value fails output schema or size validation."""


class ToolTimeoutError(ToolError):
    """Raised when a tool invocation exceeds its configured execution timeout."""


class ToolExecutionError(ToolError):
    """Raised when a tool encounters a runtime error during execution."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        self.retryable = retryable
        super().__init__(message)
