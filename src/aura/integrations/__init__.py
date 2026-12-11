"""Phase 13 external application integrations package."""

from aura.integrations.adapters import (
    OfficialApiHttpClient,
    ProviderAdapterRegistry,
    validate_official_endpoint,
)
from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationAuditEntry,
    IntegrationConnectionRecord,
    IntegrationConnectionStatus,
    IntegrationExecutionResult,
    IntegrationProviderId,
    IntegrationScopePolicy,
)
from aura.integrations.service import (
    DEFAULT_POLICIES,
    ExternalIntegrationManager,
    IntegrationConfig,
)
from aura.integrations.vault import (
    InMemoryTokenVault,
    LocalEncryptedTokenVault,
    TokenVaultError,
    TokenVaultProtocol,
)

__all__ = [
    "DEFAULT_POLICIES",
    "ExternalIntegrationManager",
    "InMemoryTokenVault",
    "IntegrationActionKind",
    "IntegrationActionRequest",
    "IntegrationAuditEntry",
    "IntegrationConfig",
    "IntegrationConnectionRecord",
    "IntegrationConnectionStatus",
    "IntegrationExecutionResult",
    "IntegrationProviderId",
    "IntegrationScopePolicy",
    "LocalEncryptedTokenVault",
    "OfficialApiHttpClient",
    "ProviderAdapterRegistry",
    "TokenVaultError",
    "TokenVaultProtocol",
    "validate_official_endpoint",
]
