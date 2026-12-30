"""Canonical secret-redaction helpers shared across audit, AI providers, and security gates."""

from __future__ import annotations

import re

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
        r"\1 [REDACTED]",
    ),
    (
        re.compile(
            r"\b(?:sk-|gsk_|hf_|AIza|gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|xox[baprs]-)"
            r"[A-Za-z0-9_\-]{10,}"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(bot)?\d{6,12}:[A-Za-z0-9_\-]{20,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^/\s:@]+:)(?!\[REDACTED\]@)([^/\s@]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)(['\"]?(?:api[_-]?key|apikey|password|passwd|secret|token|authorization|"
            r"access[_-]?token|refresh[_-]?token|client[_-]?secret|bot[_-]?token)['\"]?"
            r"\s*[:=]\s*)(['\"]?)(?!Bearer\b|Basic\b|\[REDACTED\])"
            r"([^\s'\",;}\]&]{4,})\2"
        ),
        r"\1\2[REDACTED]\2",
    ),
)


def redact_secret_text(text: str, *, max_len: int | None = None) -> str:
    """Scrub credentials, tokens, URL passwords, and PEM keys from arbitrary text."""
    sanitized = text
    for pattern, replacement in _SECRET_TEXT_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    if max_len is not None and len(sanitized) > max_len:
        suffix = "...[truncated]"
        if max_len <= len(suffix):
            return sanitized[:max_len]
        return sanitized[: max_len - len(suffix)] + suffix
    return sanitized
