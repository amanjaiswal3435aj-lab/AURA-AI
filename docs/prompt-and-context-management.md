# AURA AI — Prompt Engineering & Context Management Subsystem

## 1. Overview
The `src/aura/prompting/` package provides application-level prompt engineering, persistent
personalization, isolated project context, memory retrieval, token-budget optimization, and
repeatable multi-model evaluation for AURA AI's local-first Ollama runtime.

It is designed for Windows 11 local hardware (e.g., 16 GB RAM with CPU / integrated graphics)
and integrates directly with `ConversationEngine`, `Application`, `MemoryService`, `ToolRegistry`,
and `PolicyEngine` without introducing parallel storage engines or bypassing deterministic
security controls.

## 2. Architecture & Component Responsibilities

| Module | Primary Class(es) | Responsibility |
|---|---|---|
| `src/aura/prompting/templates/master_v1.0.0.md` | Versioned template | Model-independent behavioral instructions (10 validated sections). |
| `src/aura/prompting/manager.py` | `SystemPromptManager`, `PromptVersionManager`, `ModelPromptAdapter` | Loads/validates templates, computes SHA-256 hashes, supports version diffing/rollback, and manages opt-in model-family adapters. |
| `src/aura/prompting/profiles.py` | `UserProfileManager`, `UserProfileStore`, `UserProfileEntry`, `ProjectProfile` | SQLite-backed structured user profile & isolated project metadata with `user_confirmed` precedence and credential blocking. |
| `src/aura/prompting/retriever.py` | `MemoryRetriever` | Wraps AURA's `MemoryService` and `PersonalMemoryStore` with category/project filtering, relevance/recency/confidence ranking, deduplication, secret filtering, conflict notices, and degraded-mode fallback. |
| `src/aura/prompting/context_builder.py` | `ContextBuilder`, `classify_request`, `sanitize_untrusted_text` | Deterministically classifies request domain/mode, selects minimal profile/project slices, fetches relevant tool specs and `PolicyEngine` posture, and fences all untrusted data blocks in XML tags. |
| `src/aura/prompting/optimizer.py` | `PromptOptimizer`, `ModelContextBudget`, `ContextDiagnostics` | Deduplicates sections, enforces model/configured context budgets, preserves critical system rules and current user request, trims lower-priority blocks first, and emits privacy-safe diagnostics. |
| `src/aura/prompting/behavior_eval.py` | `ModelBehaviorEvaluator`, `default_behavior_eval_dataset` | 8-category (A–H) evaluation dataset, deterministic assertions, rubric criteria, and Markdown reports compatible with `aura.evaluation.evaluator`. |

## 3. Master System Prompt (`v1.0.0`)
The default template (`src/aura/prompting/templates/master_v1.0.0.md`) is strictly project-agnostic
and requires all 10 behavioral sections (`IDENTITY`, `INSTRUCTION PRIORITY & TRUST BOUNDARIES`,
`COMMUNICATION STYLE`, `TRUTHFULNESS & OFFLINE HONESTY`, `EDUCATIONAL & PROGRAMMING BEHAVIOR`,
`PROJECT & CONTEXT DISCIPLINE`, `TOOL USAGE & SECURITY`, `PRIVACY & MEMORY`, `ADAPTIVE RESPONSE
MODES`, and `RUNTIME CONTEXT FORMAT`). If a template file is missing or corrupted,
`SystemPromptManager` automatically activates a validated fallback prompt and logs a warning.

## 4. User Profile & Project Isolation
- **Persistence:** Stored in `<data_dir>/user_profiles.db` via `UserProfileStore` (preserving
  Alembic head `0007_external_integrations`).
- **Historical Provenance:** Initial Aman profile records are seeded with
  `source=seed_historical`, `user_confirmed=False`, and `last_verified_at="2026-12 (previously
  recorded baseline)"`.
- **Confirmation Precedence:** Once a user confirms or updates a field (`user_confirmed=True`),
  later `inferred` updates are rejected with a conflict result instead of silently overwriting.
- **Privacy Guardrails:** Keys matching credential/secret patterns (`api_key`, `password`,
  `access_token`, etc.), values matching token regexes (`sk-`, `gsk_`, `AIza`, `AKIA`, PEM keys),
  and `ProfileSensitivity.RESTRICTED` entries are rejected with `ProfileValidationError`.
  records. `ContextBuilder` injects at most one matching project block per request and excludes
  unrelated project memories.

## 5. Trust Boundaries & Prompt Injection Protection
Trusted system instructions (`MessageRole.SYSTEM` #1) are kept separate from untrusted runtime
data blocks (`MessageRole.SYSTEM` #2) fenced with `<user_profile>`, `<project_context>`,
`<retrieved_memories>`, `<session_summary>`, `<external_content>`, and `<tool_results>`.
`sanitize_untrusted_text()` neutralizes embedded closing/opening fence tags before serialization.
`PolicyEngine` and `ToolExecutor` remain the sole deterministic authorization authorities.

## 6. Context Budgeting & Multi-Model Support
Default resource-aware budgets (`DEFAULT_FAMILY_BUDGETS`):
- `gemma3`: `4096` max context / `512` output reserve / `10` history turns
- `qwen2.5-coder`: `6144` max context / `768` output reserve / `14` history turns
- `qwen3-vl`: `6144` max context / `768` output reserve / `12` history turns

Runtime `ollama_num_ctx` / `ContextWindowConfig.max_context_tokens` overrides the cap when
configured. Model-specific formatting adapters (`ModelPromptAdapter`) default to **disabled** so
all Ollama models share a common behavioral baseline unless evaluation proves a concrete gain.

## 7. Integration & UI
- `Application` constructs and registers `SystemPromptManager`, `UserProfileManager`,
  `ContextBuilder`, and `PromptOptimizer`, then calls `ConversationEngine.configure_prompting()`.
- Both `ConversationEngine.send_message()` and `ConversationEngine.stream_message()` run through
  `_build_context_async()`, falling back cleanly to `ContextWindowBuilder` on unexpected errors.
- `SettingsPage` exposes an optional **Prompting & Personalization** panel (active prompt version,
  adapter status, preferred name & academic stage updates, isolated projects list, and latest
  `ContextDiagnostics`).

## 8. Testing & Live Model Evaluation
Run deterministic unit and integration suites (no live Ollama server required):
