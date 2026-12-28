# Changelog

All notable project changes are documented here.

## [1.3.0] - 2026-12-29

### Hardened & Fixed
- **ReAct Agent & Tool Selection (`src/aura/agent/engine.py`, `src/aura/agent/planner.py`):** Added compound-intent fast-path guarding (`_has_compound_intent_clause`), negation and quoted-literal stripping in `_select_react_tools`, system/memory query synonym hints, Pydantic v2 `anyOf`/`enum` catalog schema unwrapping, structured tool-payload error detection in the ReAct loop, and apostrophe/negation-safe `TaskGoal.search_query` extraction.
- **Memory Tool Contracts (`src/aura/memory/tools.py`):** Listed valid `MemoryCategory` values on invalid-category errors and exposed enum literals in tool schemas.
- **Windows Packaging (`packaging/aura_ai.spec`, `scripts/build_windows.ps1`):** Added `.md` to `ASSET_SUFFIXES` so `master_v1.0.0.md` is bundled in PyInstaller builds, and added a post-build guard verifying required prompt and UI PNG assets.
- **Dependencies & CI (`pyproject.toml`, `uv.lock`, `.github/workflows/`):** Removed duplicate `pyttsx3==2.99` from optional `voice` extras and updated `actions/checkout` (`v7.0.1`) and `astral-sh/setup-uv` (`v10.4.2`).

## [0.2.0-stabilized] - 2026-12-11

### Added & Stabilized (Phases 9B--15, Milestones S0--S4 & Phase 1 Pass 2)
- Added Phase 9B Knowledge UI, Phase 10 Memory (`0004`), Phase 11 Voice, Phase 12 Workflows (`0005`), Phase 13 Integrations (`0007` + DPAPI vault + pooled `httpx`), Phase 14 Multimodal, and Phase 15 Proactive Assistant (`0006`).
- Closed `SEC-001`, `SEC-002`, `SEC-003`, `SEC-005`, `BUG-001`, `BUG-002`, `BUG-004`, `REL-001`, `TEST-001`, `PERF-001`, `DEP-001`, `DOC-001`, `CI-001`, `DEP-002`, and `DOC-002`.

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

## [0.2.0-phase9a] - 2026-12-08

### Added (Phase 9A -- Personal Knowledge Management)
- Added `aura.knowledge` package (`contracts`, `untrusted`, `discovery`, `extractors`, `chunker`, `embeddings`, `store`, `retrieval`, `rag`, `service`) and Alembic migration `0003_knowledge_index` (SQLite WAL + FTS5 BM25 + chunk vector storage).
- Implemented page/sheet/section/symbol/line-aware extraction for PDF (`pypdf`), DOCX (`python-docx`), XLSX (`openpyxl`), CSV, JSON, Markdown, TXT, Python/source code, and images (metadata + optional local Ollama vision adapter), plus secret-file blocking.
- Registered 9 controlled `ToolCategory.KNOWLEDGE` tools (`knowledge_status`, `knowledge_list_documents`, `knowledge_search`, `knowledge_ask`, `knowledge_summarize_document`, `knowledge_compare_documents`, `knowledge_index_directory`, `knowledge_refresh_index`, `knowledge_delete_document`), expanding AURA to 51 tools across 17 wired application services.
- Added Phase 9A unit, security, RAG, and integration test suites and `docs/knowledge-management.md`.
