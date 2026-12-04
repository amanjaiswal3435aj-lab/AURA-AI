"""Stable AI-provider exception hierarchy."""

from aura.core.exceptions import AuraError


class AIProviderError(AuraError):
    """Base class for predictable AI provider failures."""


class ProviderConfigurationError(AIProviderError):
    """Provider configuration is missing or invalid."""


class ProviderUnavailableError(AIProviderError):
    """The selected provider cannot currently be reached or used."""


class ProviderAuthenticationError(AIProviderError):
    """The provider rejected authentication."""


class ModelNotFoundError(AIProviderError):
    """The requested model is not available from the selected provider."""


class UnsupportedProviderCapabilityError(AIProviderError):
    """The provider does not implement a requested capability."""


class ProviderRateLimitError(AIProviderError):
    """The provider rejected a request because of rate or quota limits."""


class ProviderTimeoutError(AIProviderError):
    """The provider did not complete an operation before its deadline."""


class ProviderResponseError(AIProviderError):
    """The provider returned a malformed or unusable response."""
