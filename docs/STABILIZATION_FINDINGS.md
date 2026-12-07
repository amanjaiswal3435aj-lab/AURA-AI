# AURA AI - Phases 1-7 Stabilization Findings Register

**Baseline Verified:**
- Branch: `main` (remediated from `934181b` -> `af4407c` -> unified Phase 1--7 stabilization)
- Environment: Official signed CPython 3.14.10 (64-bit Windows 11), `uv 0.13.8`, `pytest 9.2.0`, `ruff 0.17.5`
- Application scope: 84 Python app modules, 53 test modules, 15 wired application services, 30 registered built-in tools

## Findings Register (Initial S0--S7 + Deep Remediation Defects D1--D16)

| ID | Phase | Severity | File & Symbol | Root Cause | Status |
|---|---|---|---|---|---|
| F-01 | P1/P7 | Low | `.gitattributes`, `.gitignore`, `pyproject.toml`, `tests/unit/test_ai_phase3_integration.py` | Missing `.gitattributes`; `backups/` unignored; mixed `>=`/`==` pins; 0-byte untracked test file. | Fixed |
| F-02 / D-01 | P5/P7 | High | `src/aura/tools/path_security.py` (`inspect_reparse_point`, `is_reparse_point_or_symlink`) | Duplicated path logic; `Path.is_symlink()` missed junctions; inspection errors failed open instead of distinguishing `NOT_FOUND` from `INSPECTION_FAILED`. | Fixed |
| F-03 / D-03 | P7 | High | `src/aura/tools/file_management.py` (`CopyPathTool`, `RenamePathTool`, `MovePathTool`, `ApplyOrganizeFolderTool`) | Derived destinations lacked reparse revalidation; directory copy into existing destination could leave partial trees without staged commit/rollback. | Fixed |
| F-04 / D-02 | P7 | High | `src/aura/tools/file_management.py` (`ExtractArchiveTool._commit_into_existing_root`) | ZIP extraction lacked transactional staging; rollback suppressed `OSError` and deleted the rollback backup directory even when restoration failed. | Fixed |
| D-04 | P7 | High | `src/aura/tools/file_management.py` (`MovePathTool._run_sync`) | Broad `except OSError` triggered copy/delete fallback on permission/sharing errors rather than `EXDEV` cross-device errors only. | Fixed |
| F-05 / D-11 | P7 | High | `src/aura/tools/windows_apps.py` (`Win32ApplicationBackend.close_application`), `src/aura/agent/policy.py` | `force=False` called `proc.terminate()`; `force=True` needed mandatory `pid` + `create_time` + canonical executable binding against PID reuse. | Fixed |
| F-06 / D-12 | P7 | High | `src/aura/tools/desktop_ops.py`, `src/aura/tools/windows_apps.py` (`interact_ui_control`) | Missing `ctypes` signatures; DIB/DPI screenshot defects; synchronous `SendMessageW` could block indefinitely on hung windows (replaced with bounded `SendMessageTimeoutW`). | Fixed |
| F-07 / D-13 | P5/P7 | High | `src/aura/tools/desktop_ops.py`, `src/aura/agent/policy.py` (`SENSITIVE_LOCAL_DATA_TOOLS`) | Clipboard read auto-approved; incomplete classification of all 9 local telemetry/desktop tools for cloud-disclosure blocking. | Fixed |
| F-08 / D-05 / D-06 / D-07 / D-10 | P5 | High | `src/aura/agent/executor.py`, `src/aura/agent/engine.py`, `src/aura/ui/approval_bridge.py` | Detached worker reconciliation skipped output validation; shutdown did not drain reconciliations before DB close; cancellation race could misreport completed work; approval binding (`invocation_id`, `arguments_digest`) was optional. | Fixed |
| F-09 / D-08 / D-09 | P5 | High | `src/aura/agent/executor.py`, `src/aura/agent/audit.py` | Missing two-stage `INTENT -> OUTCOME` audit; `update_outcome()` return value ignored; missing audit repository reported `audit_persisted=True` and allowed protected calls. | Fixed |
| F-10 / D-14 | P3/P6 | High | `src/aura/ai/manager.py`, `src/aura/ui/widgets/model_selector.py` | Missing `discover_models()`; timeouts reset per retry/fallback; stale removed models remained selectable after live discovery. | Fixed |
| F-11 / D-15 | P6 | High | `src/aura/ui/bridge.py`, `src/aura/ui/runner.py` | `stop()` cleared thread ownership on timeout; `run_desktop_app()` ignored unsuccessful `bridge.stop()` return value. | Fixed |
| F-12 / D-16 | P6/P7 | Medium | `src/aura/tools/desktop_ops.py` (`write_clipboard`, `send_notification`), `settings_page.py`, `voice_controls.py` | `write_clipboard` emptied clipboard before `GlobalAlloc`; `MessageBeep` reported `delivered=True`; preferences unpersisted; voice UI appeared active without backend. | Fixed |
| F-13 | P2/P4 | Verified | `src/aura/storage/database.py`, `src/aura/core/*`, `src/aura/conversation/*` | SQLite WAL, foreign keys, atomic rollback, Alembic `0001`/`0002` upgrade/downgrade cycle, and core lifecycle verified. | Verified |

## Residual Risk & Scope Notes
- **Filesystem TOCTOU micro-window (Low/Accepted):** Handle-backed Windows identity checks (`CreateFileW` + `GetFileInformationByHandle`) and pre-commit revalidation narrow race windows substantially; path-based stdlib operations retain a tiny inherent OS micro-window between check and syscall.
- **Unresponsive synchronous Win32 worker threads (Low/Accepted):** Python cannot safely force-kill an OS thread blocked in a third-party syscall; `ToolExecutor` reports `OUTCOME_UNKNOWN`/`CANCEL_REQUESTED`, tracks detached workers, validates results on completion, and drains within a bounded grace period during shutdown.
- **Phase 11 Voice Engine (Out of Scope):** Intentionally unimplemented; `VoiceControlsWidget` is disabled cleanly with an explicit tooltip until a real `VoiceBackend` is connected.
