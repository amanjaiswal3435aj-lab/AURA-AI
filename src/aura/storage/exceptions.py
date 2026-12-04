"""Storage and database exception hierarchy for AURA AI."""

from aura.core.exceptions import AuraError


class StorageError(AuraError):
    """Base exception for local storage and persistence failures."""


class DatabaseConfigurationError(StorageError):
    """Raised when database configuration is invalid."""


class DatabaseStateError(StorageError):
    """Raised when a database operation is invalid for the manager lifecycle."""


class MigrationError(StorageError):
    """Raised when applying database schema migrations fails."""
