# Phase 4 — Conversation Engine & Local Persistence

## Purpose

The `aura.storage` and `aura.conversation` packages give AURA persistent,
context-aware multi-turn conversations across application restarts without ever
sending unbounded message history to local or cloud AI models.

## Local persistence (`aura.storage`)

- `DatabaseManager` implements `LifecycleComponent` (`database_manager`),
  creating the SQLite database under `Settings.data_dir / Settings.database_filename`
  with `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, and programmatic
  Alembic migrations (`0001_initial_conversations`).
- `Settings.database_filename` rejects directory separators and traversal tokens
  so the database remains confined inside the user's data directory.
- `ConversationRepository` wraps atomic SQLAlchemy transactions via
  `asyncio.to_thread(...)`, returning immutable Pydantic contracts
  (`ConversationRecord`, `ConversationMessage`, `ConversationSearchHit`) without
  leaking ORM objects.
- `search_messages()` escapes SQL `LIKE` wildcards (`\`, `%`, `_`) so user
  queries are matched literally and case-insensitively.
- `delete_conversation()` cascade-deletes all child messages cleanly.

## Context window & rolling summarization (`aura.conversation`)

- `ContextWindowBuilder` enforces `available_input_tokens = max_context_tokens -
  reserve_output_tokens`, reserves room for the system prompt and current user
  turn first, deduplicates messages already folded into `summary_through_sequence`,
  and packs a contiguous recent tail within the remaining budget.
- `ConversationSummarizer` summarizes older turns beyond `keep_recent_messages`
  in bounded chunks and advances `summary_through_sequence` atomically. Failed
  summarizations never corrupt or advance checkpoints.
- Rolling summaries are explicitly fenced as untrusted reference context and
  cannot grant permissions or override system rules.

## Preferences, analysis & streaming (`ConversationEngine`)

- `ResponsePreferences` compiles verbosity, tone, format, language, code-example,
  and clarification settings into deterministic system instructions.
- `TurnAnalyzer` classifies advisory intent, grounds contextual follow-ups, and
  flags ungrounded ambiguous prompts without adding an extra LLM call.
- `ConversationEngine` serializes turns per conversation via per-ID locks,
  supports both `send_message()` and `stream_message()`, short-circuits
  ambiguous prompts when enabled, and never persists truncated assistant output
  if a stream is cancelled or fails mid-response.

## Application lifecycle ordering

`Application` registers core components in this startup order:

`event_bus -> state_manager -> session_manager -> database_manager -> ai_provider_manager -> conversation_engine -> task_manager`

Shutdown runs in reverse order so `TaskManager` drains in-flight tasks before
`ConversationEngine`, `AIProviderManager`, and `DatabaseManager` release their
resources.

## Untrusted Attachments & Storage Integrity

File attachments are validated as bounded UTF-8 text and wrapped in untrusted data fences. SQLite runs in WAL mode with `PRAGMA foreign_keys=ON`, atomic `session_scope()` rollbacks, and reversible Alembic migrations (`0001`, `0002`).
