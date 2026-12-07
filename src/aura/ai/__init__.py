"""Provider-independent AI contracts, management, and resilience policies for AURA AI."""

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationParameters,
    GenerationRequest,
    GenerationResponse,
    Message,
    MessageRole,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    TokenUsage,
)
from aura.ai.exceptions import (
    AIProviderError,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedProviderCapabilityError,
)
from aura.ai.manager import (
    AIProviderManager,
    ModelDiscoveryReport,
    ProviderDiscoveryFailure,
)
from aura.ai.provider import AIProvider
from aura.ai.resilience import (
    TRANSIENT_PROVIDER_ERRORS,
    FallbackPolicy,
    FallbackTarget,
    RetryPolicy,
    is_transient_provider_error,
)

__all__ = [
    "AIProvider",
    "AIProviderError",
    "AIProviderManager",
    "FallbackPolicy",
    "FallbackTarget",
    "GenerationParameters",
    "GenerationRequest",
    "GenerationResponse",
    "Message",
    "MessageRole",
    "ModelDiscoveryReport",
    "ModelMetadata",
    "ModelNotFoundError",
    "ProviderAuthenticationError",
    "ProviderCapabilities",
    "ProviderConfigurationError",
    "ProviderDiscoveryFailure",
    "ProviderRateLimitError",
    "ProviderResponseError",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "RetryPolicy",
    "StreamingChunk",
    "StructuredGenerationRequest",
    "StructuredGenerationResponse",
    "TRANSIENT_PROVIDER_ERRORS",
    "TokenUsage",
    "UnsupportedProviderCapabilityError",
    "is_transient_provider_error",
]
