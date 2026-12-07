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

## [0.2.0-phase8] - 2026-12-07

### Added (Phase 8 -- Browser and Internet Automation)
- Added `aura.browser` package (`contracts`, `url_security`, `untrusted`, `research`, `backend`, `session_manager`) implementing lazy isolated Playwright Chromium sessions.
- Enforced HTTPS-by-default, default-deny domain allowlist, SSRF protection, route-level redirect validation, sensitive credential/payment selector blocking, and `<UNTRUSTED_WEB_DATA>` fencing so webpage content can never modify AURA policies.
- Registered 12 controlled `ToolCategory.WEB` tools (`browser_list_tabs`, `browser_open_tab`, `browser_switch_tab`, `browser_close_tab`, `browser_navigate`, `browser_search`, `browser_extract_text`, `browser_summarize_page`, `browser_fill_form`, `browser_download_file`, `browser_upload_file`, `browser_research`), expanding the built-in tool suite to 42 tools across 16 application services.
- Added Phase 8 unit and integration test suites (`test_browser_security.py`, `test_browser_tools.py`, `test_browser_integration.py`) and `docs/browser-automation.md`.
