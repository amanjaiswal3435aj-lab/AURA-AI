# Phase 5 — Agent Architecture & Tool Calling

## Purpose

The `aura.tools` and `aura.agent` packages turn AURA from a conversational
assistant into a controlled action-taking system where every tool invocation is
schema-validated, policy-checked, bounded, and audited in local SQLite.

## Tool registry & strict schemas (`aura.tools`)

- `ToolMetadata` defines stable lowercase tool names, category, `ToolRiskLevel`,
  `side_effects`, `idempotent`, `retryable`, `timeout_seconds`, and
  `max_output_chars`.
- `ToolRegistry` enforces `extra="forbid"` (`StrictToolModel`) on every tool's
  `input_model` at registration time so models cannot smuggle undeclared
  arguments.
- Built-in read-only filesystem tools (`SearchFilesTool` as `search_files` and
  `ReadTextFileTool` as `read_text_file`) enforce approved-directory confinement,
  block parent-directory traversal (`..`) and symlink escapes, reject binary
  files, and bound read sizes.

## Deterministic policy, approvals & audit trail (`aura.agent`)

- `PolicyEngine` runs deterministically outside any AI model:
  - Explicit deny list and optional allowlist take precedence.
  - `DESTRUCTIVE` tools are denied by default.
  - `FILESYSTEM` tools are default-denied unless `approved_directories` are
    configured and all path arguments resolve inside those roots.
  - Only `READ_ONLY` tools with `side_effects=False` auto-approve by default;
    writes and system actions return `REQUIRE_APPROVAL`.
- `DenyAllApprovalHandler` is the safe default whenever no interactive approval
  UI/handler is connected.
- `AuditRepository` writes every allowed, denied, approval-blocked, invalid, or
  failed invocation to SQLite (`audit_records`, Alembic revision
  `0002_audit_records`), recursively redacting sensitive keys (`api_key`,
  `token`, `password`, `secret`, `authorization`, `credential`).

## Controlled execution, planning & reporting

- `ToolExecutor` performs lookup -> pre-validation policy check -> strict input
  validation -> post-validation policy check -> approval gate -> timeout &
  idempotent-only bounded retries -> strict output validation & size bounding ->
  guaranteed audit persistence.
- `TaskInterpreter` + `PlanningEngine` decompose user goals into validated
  `ExecutionPlan` graphs (deterministic by default, with optional structured LLM
  planning that rejects hallucinated tools).
- `AgentEngine` (`LifecycleComponent`, `agent_engine`) tracks live task progress
  snapshots, enforces `ExecutionLimits`, cites verified source paths, and
  reports denials or gaps honestly without claiming failed actions succeeded.

## Application lifecycle ordering

`event_bus -> state_manager -> session_manager -> database_manager -> ai_provider_manager -> conversation_engine -> agent_engine -> task_manager`

## Mandatory Approval Binding, Two-Stage Audit & Worker Reconciliation

Every approved `ApprovalDecision` must carry matching `request_id`, `invocation_id`, and SHA-256 `arguments_digest` within expiration bounds. Protected/side-effectful tools require a durable `AuditRepository` by default (`require_audit_for_protected=True`), persist a pre-action `INTENT` row, verify `update_outcome()` affected rows, and validate detached worker outputs before recording `SUCCEEDED`.
