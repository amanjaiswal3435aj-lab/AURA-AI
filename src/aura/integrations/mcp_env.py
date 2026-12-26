"""Vault-backed environment injection for authorized stdio MCP servers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from aura.security.external_intake import AuthorizedExternalRegistry, ExternalIntakeError


class SecretVaultProtocol(Protocol):
    """Minimal read interface satisfied by LocalEncryptedTokenVault."""

    def get_secret(self, key: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class McpCredentialSpec:
    """Mapping from a vault key to a child-process environment variable."""

    env_var: str
    vault_key: str
    required: bool = True


SERVER_CREDENTIAL_SPECS: dict[str, tuple[McpCredentialSpec, ...]] = {
    "github_mcp": (
        McpCredentialSpec(
            env_var="GITHUB_PERSONAL_ACCESS_TOKEN",
            vault_key="mcp/github_mcp/pat",
            required=True,
        ),
    ),
    "context7_mcp": (
        McpCredentialSpec(
            env_var="CONTEXT7_API_KEY",
            vault_key="mcp/context7_mcp/api_key",
            required=False,
        ),
    ),
}

# Inherit only safe baseline OS variables on Windows/POSIX; never forward host secrets blindly.
_SAFE_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SystemRoot",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "LANG",
    "LC_ALL",
)


def _read_vault_secret(vault: SecretVaultProtocol, vault_key: str) -> str | None:
    """Support get_secret() or get_token() / retrieve() depending on vault build."""
    for method_name in ("get_secret", "get_token", "get"):
        fn = getattr(vault, method_name, None)
        if callable(fn):
            value = fn(vault_key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def build_mcp_stdio_env(
    server_name: str,
    *,
    vault: SecretVaultProtocol,
    registry: AuthorizedExternalRegistry | None = None,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated env dict with DPAPI-vaulted credentials for an MCP server."""
    if registry is not None and not registry.is_authorized(server_name):
        raise ExternalIntakeError(
            f"Refusing credential injection: MCP server '{server_name}' is not authorized."
        )

    source = base_env if base_env is not None else os.environ
    env: dict[str, str] = {
        key: source[key]
        for key in _SAFE_BASE_ENV_KEYS
        if key in source and source[key]
    }
    # Enforce no-telemetry defaults for child MCP processes.
    env["DO_NOT_TRACK"] = "1"
    env["NO_TELEMETRY"] = "1"

    for spec in SERVER_CREDENTIAL_SPECS.get(server_name, ()):
        secret = _read_vault_secret(vault, spec.vault_key)
        if not secret:
            if spec.required:
                raise ExternalIntakeError(
                    f"Missing required vault secret '{spec.vault_key}' for '{server_name}'."
                )
            continue
        env[spec.env_var] = secret

    if extra_env:
        disallowed = {spec.env_var for specs in SERVER_CREDENTIAL_SPECS.values() for spec in specs}
        for k, v in extra_env.items():
            if k not in disallowed:
                env[k] = v

    return env
