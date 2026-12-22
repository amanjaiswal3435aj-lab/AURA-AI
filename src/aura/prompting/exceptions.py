"""Exceptions for AURA AI's prompt engineering and context management subsystem."""

from __future__ import annotations

from aura.core.exceptions import AuraError


class PromptingError(AuraError):
    """Base exception for prompt and context management failures."""


class PromptTemplateError(PromptingError):
    """Raised when a prompt template cannot be loaded or parsed."""


class PromptValidationError(PromptingError):
    """Raised when a prompt template or adapter violates required constraints."""


class PromptVersionError(PromptingError):
    """Raised when prompt version lookup, activation, or rollback fails."""


class ProfileValidationError(PromptingError):
    """Raised when user or project profile data fails validation or privacy rules."""


class ContextBudgetError(PromptingError):
    """Raised when critical prompt sections cannot fit inside the model context budget."""
