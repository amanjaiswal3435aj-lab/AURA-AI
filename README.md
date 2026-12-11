# AURA AI

**Autonomous Utility and Reasoning Assistant** -- a local-first, permission-controlled personal AI desktop assistant for Windows 11.

## Current Status

**Phases 1--15: COMPLETE & STABILIZED (2026-12-11).** Phase 15 Proactive Assistant | 23 services | 72 tools | Alembic `0001`--`0007` (`0007_external_integrations`).

## Security & Architecture

- Deterministic policy authority with no LLM self-approval (`approved`/`authorized` removed from tool schemas).
- Typed 64-bit Win32 DPAPI token vault (`LocalEncryptedTokenVault`) with corrupt-vault quarantine and SQLite persistence (`0007_external_integrations`).
- Local-first Ollama and strict `AURA_AGENT_*` boundaries.
