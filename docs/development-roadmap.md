# AURA AI — Development Roadmap

## Phase 0 — Requirement engineering and architecture

Status: Complete.

- [x] Project requirements established.
- [x] Initial system architecture documented.
- [x] Technology stack selected.
- [x] Hardware and local AI constraints documented.
- [x] Security boundaries established.
- [x] Development methodology established.

## Phase 1 — Project foundation

Status: Complete — 2026-11-19.

- [x] Official signed CPython 3.14.10 selected.
- [x] uv dependency management configured.
- [x] Permanent project structure created.
- [x] Git repository initialized.
- [x] pyproject.toml configured.
- [x] Reproducible uv.lock generated.
- [x] src-layout package established.
- [x] Pydantic Settings configuration implemented.
- [x] Environment variable configuration implemented.
- [x] Structured console logging implemented.
- [x] Rotating file logging implemented.
- [x] Logging reconfiguration failure protection implemented.
- [x] Application bootstrap implemented.
- [x] Startup exception handling implemented.
- [x] pytest infrastructure configured.
- [x] Ruff linting and formatting configured.
- [x] Nine automated tests passed.
- [x] Application bootstrap verified.
- [x] Dependency consistency verified.
- [x] Documentation established.

## Phase 2 — Application Core

Status: Complete — 2026-12-03.

### Completed Milestones

- [x] M2.1 — Application lifecycle management.
- [x] Lifecycle component contracts.
- [x] Startup, shutdown, rollback, and cleanup handling.
- [x] Cancellation handling for lifecycle operations.
- [x] M2.2 — Configuration and Service Registry.
- [x] Dependency injection and dependency graph validation.
- [x] Singleton service resolution.
- [x] M2.3 — Event Bus and internal messaging.
- [x] Typed event contracts and subscriptions.
- [x] Event handler failure aggregation.
- [x] Graceful Event Bus shutdown.
- [x] Centralized application exception hierarchy.
- [x] M2.4 — Application State Management.
- [x] Atomic state updates and versioning.
- [x] Optimistic concurrency control.
- [x] Detached state snapshots.
- [x] State-change event publication.
- [x] State Manager lifecycle integration.
- [x] State Manager shutdown and notification safety.
- [x] M2.5 — Session Management.
- [x] Session contracts and lifecycle states.
- [x] UUID-based session identification.
- [x] Session creation, lookup, tracking, and closure.
- [x] Session metadata isolation and defensive copying.
- [x] Session metadata versioning and optimistic concurrency.
- [x] Typed session lifecycle events.
- [x] Session shutdown and cancellation handling.
- [x] SessionManager application integration.
- [x] Session lifecycle and integration tests.
- [x] Automated tests and engineering verification for M2.1–M2.5.

### Remaining Work

- [x] M2.6 — Task Manager.
- [x] M2.6.1 — Task contracts and lifecycle events.
- [x] M2.6.2 — Task registration and tracking.
- [x] M2.6.3 — Background execution and bounded concurrency.
- [x] M2.6.4 — Individual task cancellation and lifecycle coordination.
- [x] M2.6.5 — Graceful shutdown policies and task coordination.
- [x] M2.6.6 — Session ownership and Application lifecycle integration.
- [x] Session closure cancels tasks owned by that session.
- [x] TaskManager application service registration and lifecycle ordering.
- [x] M2.6.7 — Final Task Manager testing, documentation and engineering review.
- [x] Complete Phase 2 integration testing.
- [x] Final Phase 2 documentation and engineering review.

## Phase 3 — AI Provider Engine

Status: Complete — 2026-12-04.

- [x] M3.1 — Provider-independent contracts, capabilities, exceptions, and `AIProvider` protocol.
- [x] M3.2 — `AIProviderManager` registration, model selection, and coalesced lazy initialization.
- [x] M3.3 — Local-only `OllamaProviderConfig` and read-only runtime/model discovery (`GET /api/version`, `GET /api/tags`).
- [x] M3.4 — Local Ollama text generation, NDJSON streaming with cancellation, Pydantic structured output, and model unloading (`keep_alive=0`).
- [x] M3.5 — Bounded `RetryPolicy`, per-call deadlines, opt-in safe `FallbackPolicy`, pre-first-chunk stream safety, and provider cleanup.
- [x] M3.6 — HTTPS-only OpenAI-compatible cloud provider adapter (`SecretStr`, SSE streaming, structured JSON schema) and `LifecycleComponent` hooks.
- [x] M3.7 — `Settings` AI configuration and lazy `Application` lifecycle integration.

## Phase 4 — Conversation Engine

Status: Complete — 2026-12-04.

- [x] M4.1 — SQLite + SQLAlchemy `DatabaseManager` (WAL, FK cascades), Alembic baseline migration `0001_initial_conversations`, immutable contracts, and async `ConversationRepository` (CRUD, search, deletion).
- [x] M4.2 — Token-budgeted `ContextWindowBuilder` and checkpointed rolling `ConversationSummarizer`.
- [x] M4.3 — Configurable `ResponsePreferences` and deterministic `TurnAnalyzer` (follow-up grounding, advisory intent classification, ambiguity & clarification detection).
- [x] M4.4 — `ConversationEngine` (`LifecycleComponent`) with non-streamed & streamed turns, per-conversation locking, cancellation safety, and automatic summarization.
- [x] M4.5 — `Settings` storage/conversation configuration, `Application` lifecycle integration, restart-persistence tests, and documentation.

## Phase 5 — Agent Architecture and Tool Calling

Status: Complete — 2026-12-04.

- [x] M5.1 — `ToolRegistry`, `ToolMetadata`, `ToolRiskLevel`, `StrictToolModel` (`extra="forbid"`), and input/output schema validation (`src/aura/tools/`).
- [x] M5.2 — Deterministic `PolicyEngine`, `ApprovalRequest`/`ApprovalHandler`, `ExecutionLimits`, Alembic migration `0002_audit_records`, and redacted SQLite `AuditRepository`.
- [x] M5.3 — `ToolExecutor` enforcing dual-pass policy checks, approval gates, timeouts, idempotent-only retries, output size bounding, and guaranteed audit persistence.
- [x] M5.4 — `TaskInterpreter`, `PlanningEngine` (deterministic + validated structured LLM mode), and `AgentEngine` (`LifecycleComponent`) with progress tracking and grounded reporting.
- [x] M5.5 — Approved-directory read-only tools (`search_files`, `read_text_file`), `Settings` & `Application` wiring, end-to-end roadmap verification, and documentation.

## Phase 6 — Desktop Application Interface

Status: Complete — 2026-12-05.

- [x] M6.1 — PySide6 integration, non-blocking `AsyncBackendBridge`, thread-safe `DesktopApprovalBridge`, and Dark/Light `ThemeManager`.
- [x] M6.2 — `MainWindow` shell, `ConversationSidebar`, streaming `ChatWorkspace` with UTF-8 attachments, `ModelSelectorBar`, and `VoiceControlsWidget`.
- [x] M6.3 — `TaskProgressView`, filterable `ToolHistoryView`, `MemoryDashboardView`, and `AutomationDashboardView`.
- [x] M6.4 — Fail-closed `ApprovalDialog`, `SettingsPage`, `NotificationManager`, and `SystemTrayController`.
- [x] M6.5 — Desktop launcher (`python -m aura --gui` / `aura-gui`), headless Qt end-to-end tests, and `docs/desktop-interface.md`.

## Phase 7 — Windows Operating System Automation

Status: Complete — 2026-12-05.

- [x] M7.1 — `PolicyEngine` process/application/desktop-input boundaries and 6 read-only `psutil` System Information tools.
- [x] M7.2 — 9 approved-directory File Management tools (create, write, rename, copy, move, preview/apply organize folder, project structure scaffolding, safe `.zip` extraction).
- [x] M7.3 — 7 Windows Application Management tools (discover installed apps, `shell=False` launch, list/activate/manage windows, policy-controlled close, UI control interaction) with anti-spoofing owning-process checks.
- [x] M7.4 — 6 Desktop Operations tools (clipboard read/write, allowlisted keyboard shortcuts, bounded mouse actions, approved-directory PNG screenshot capture, desktop notifications).
- [x] M7.5 — `Settings` & `Application` wiring (30 built-in tools), `.env.example`, `SettingsPage` boundary display, integration tests, and `docs/windows-automation.md`.

## Phase 8 — Browser Automation

Status: Pending.

## Phase 9 — Knowledge and Document Engine

Status: Pending.

## Phase 10 — Persistent Memory Engine

Status: Pending.

## Phase 11 — Voice Engine

Status: Pending.

## Phase 12 — Workflow Orchestration

Status: Pending.

## Phase 13 — External Integrations

Status: Pending.

## Phase 14 — Multimodal Engine

Status: Pending.

## Phase 15 — Proactive Automation

Status: Pending.

## Phase 16 — Skills and Specialized Agents

Status: Pending.

## Phase 17 — Security and Privacy Hardening

Status: Pending.

## Phase 18 — Testing, Evaluation and Optimization

Status: Pending.

## Phase 19 — Windows Packaging and Deployment

Status: Pending.

---

Every phase requires implementation, automated tests,
documentation and an engineering review.

No commit, push, deployment, cloud mutation or destructive
cleanup is performed without explicit authorization.

## Stabilization Gate Status (2026-12-07)

Phases 1--7 remediation and hardening are complete and tracked in `docs/STABILIZATION_FINDINGS.md`, `docs/STABILIZATION_TEST_MATRIX.md`, and `docs/STABILIZATION_ACCEPTANCE_REPORT.md`. Phase 8 remains gated until final verification acceptance passes.

## Phase 8 Status (2026-12-07)

Phase 8 (Browser and Internet Automation) is implemented and verified with 12 controlled Playwright-backed web tools, isolated ephemeral browser contexts, default-deny domain and SSRF boundaries, untrusted-input fencing, citation collection, and deterministic result verification. See `docs/browser-automation.md`.

## Phase 9A Status (2026-12-08)

Phase 9A (Personal Knowledge Management backend, Alembic SQLite+FTS5 storage, hybrid BM25+semantic search, grounded RAG Q&A/summarization/comparison with verified file and location citations, and 9 policy-governed knowledge tools) is implemented and verified. See `docs/knowledge-management.md`. Phase 9B will add the dedicated Desktop GUI Knowledge view.
