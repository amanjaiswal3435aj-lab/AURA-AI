"""Conversation domain exception hierarchy for AURA AI."""

from uuid import UUID

from aura.core.exceptions import AuraError


class ConversationError(AuraError):
    """Base exception for conversation engine and persistence failures."""


class ConversationNotFoundError(ConversationError):
    """Raised when a referenced conversation does not exist."""

    def __init__(self, conversation_id: UUID) -> None:
        self.conversation_id = conversation_id
        super().__init__(f"Conversation '{conversation_id}' was not found.")


class InvalidConversationDataError(ConversationError):
    """Raised when conversation input or state transition data is invalid."""
