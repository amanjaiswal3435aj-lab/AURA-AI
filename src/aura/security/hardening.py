"""Phase 17 cross-cutting security & privacy helpers: revocation, redaction, and integrity."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any

from aura.agent.audit import redact_sensitive_values


@dataclass(frozen=True, slots=True)
class RevocationRegistry:
    """Deterministic revocation store for skills, sub-agents, and OAuth/session grants."""

    revoked_skills: frozenset[str] = frozenset()
    revoked_agents: frozenset[str] = frozenset()
    revoked_tokens: frozenset[str] = frozenset()

    def revoke_skill(self, skill_id: str) -> RevocationRegistry:
        return RevocationRegistry(
            revoked_skills=self.revoked_skills | {skill_id},
            revoked_agents=self.revoked_agents,
            revoked_tokens=self.revoked_tokens,
        )

    def revoke_agent(self, agent_id: str) -> RevocationRegistry:
        return RevocationRegistry(
            revoked_skills=self.revoked_skills,
            revoked_agents=self.revoked_agents | {agent_id},
            revoked_tokens=self.revoked_tokens,
        )

    def revoke_token(self, token_id: str) -> RevocationRegistry:
        return RevocationRegistry(
            revoked_skills=self.revoked_skills,
            revoked_agents=self.revoked_agents,
            revoked_tokens=self.revoked_tokens | {token_id},
        )

    def is_skill_revoked(self, skill_id: str) -> bool:
        return skill_id in self.revoked_skills

    def is_agent_revoked(self, agent_id: str) -> bool:
        return agent_id in self.revoked_agents

    def is_token_revoked(self, token_id: str) -> bool:
        return token_id in self.revoked_tokens


def compute_memory_integrity_digest(
    *,
    content: str,
    category: str,
    provenance: str,
    secret_key: bytes,
) -> str:
    """Compute a keyed HMAC-SHA256 integrity tag over memory fields to detect tampering."""
    payload = json.dumps(
        {
            "content": content,
            "category": category,
            "provenance": provenance,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret_key, payload, hashlib.sha256).hexdigest()


def verify_memory_integrity_digest(
    *,
    content: str,
    category: str,
    provenance: str,
    expected_digest: str,
    secret_key: bytes,
) -> bool:
    """Constant-time verification of a memory record's keyed integrity tag."""
    computed = compute_memory_integrity_digest(
        content=content,
        category=category,
        provenance=provenance,
        secret_key=secret_key,
    )
    return hmac.compare_digest(computed, expected_digest)


def minimize_and_redact_payload(
    payload: dict[str, Any],
    *,
    allowed_keys: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Apply data minimization (optional key allowlist) followed by recursive secret redaction."""
    if allowed_keys is not None:
        projected = {k: v for k, v in payload.items() if k in allowed_keys}
    else:
        projected = dict(payload)
    redacted = redact_sensitive_values(projected)
    return redacted if isinstance(redacted, dict) else {}
