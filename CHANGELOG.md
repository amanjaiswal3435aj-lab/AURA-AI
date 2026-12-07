# Changelog

All notable project changes are documented here.

## [0.1.0-stabilized] - 2026-12-07

### Stabilized (Phases 1--7 Hardening)
- **Filesystem & Path Security:** Unified `path_security.py` with fail-closed reparse/junction/symlink inspection (`ReparseInspectionStatus`), handle-backed identity checks, staged directory copies with rollback, EXDEV-only cross-volume move fallback, and non-destructive ZIP rollback backup preservation.
- **Windows Automation Safety:** Enforced graceful-only `WM_CLOSE` when `force=False`; bound `force=True` termination to `pid` + `create_time` + canonical executable path; replaced blocking `SendMessageW` with bounded `SendMessageTimeoutW`; allocated clipboard memory before emptying the clipboard; switched screenshots to top-down DIB sections with virtual-screen/DPI bounds; removed dishonest `MessageBeep -> delivered=True` reporting.
- **Security & Privacy:** Added default-deny + per-operation approval for `read_clipboard`; expanded `SENSITIVE_LOCAL_DATA_TOOLS` to all 9 local telemetry/desktop tools with cloud-disclosure blocking; added regex secret redaction across audit arguments, errors, summaries, and provider errors.
- **Agent Reliability & Audit:** Added explicit `OperationLifecycleState` tracking, detached worker output validation and reconciliation, cancellation-race result preservation, fail-closed two-stage `INTENT -> OUTCOME` auditing with mandatory audit repository enforcement for protected calls, audit update verification, and mandatory `invocation_id` + SHA-256 `arguments_digest` approval binding.
- **AI Engine Reliability:** Added provider-neutral `AIProviderManager.discover_models()` with stale-model reconciliation and visible UI error reporting; enforced single overall monotonic deadlines across initialization, generation, streaming, backoff, and fallback.
- **Desktop UI & Lifecycle:** Synchronized `AsyncBackendBridge` start/stop state, coordinated `AgentEngine`/`ToolExecutor` worker draining before database shutdown, checked `bridge.stop()` in `run_desktop_app()`, persisted `DesktopPreferences` atomically in `data_dir`, and disabled Phase 11 voice controls when no backend is attached.
- **Repo Hygiene & Docs:** Added `.gitattributes`, ignored `backups/`, normalized exact `==` pins in `pyproject.toml` and `uv.lock`, removed 0-byte placeholder test, and updated all Phase 1--7 documentation and acceptance artifacts.

## [0.1.0] - 2026-11-17

### Added
- Initial Python `src`-layout package, Pydantic Settings, rotating logging, bootstrap, pytest, and Ruff configuration (Phases 1--7 subsequently built through `934181b`).
