# AURA AI

**Autonomous Utility and Reasoning Assistant** -- a local-first, permission-controlled personal AI desktop assistant for Windows 11.

## Current Status

**Phases 1--15: COMPLETE & STABILIZED (2026-12-11).**
23 lifecycle-managed services | 72 registered typed tools | 7 reversible Alembic SQLite migrations (`0001`--`0007`, head: `0007_external_integrations`).

| Phase | Scope | Status |
| :---: | :--- | :--- |
| Phase 1 | Project Foundation, Settings, Logging, Bootstrap & CI | Complete |
| Phase 2 | Application Core (Lifecycle, Registry, EventBus, State, Sessions, Tasks) | Complete |
| Phase 3 | AI Provider Engine (Ollama local-only, HTTPS OpenAI-compatible, Discovery, Deadlines) | Complete |
| Phase 4 | Conversation Engine (SQLite + Alembic, Context Budgets, Summarization, Search) | Complete |
| Phase 5 | Agent Architecture & Tool Calling (Planner, PolicyEngine, Approval Binding, Audit) | Complete |
| Phase 6 | PySide6 Desktop Interface (Chat/Agent Toggle, Streaming, Dashboards, Tray) | Complete |
| Phase 7 | Windows 11 Automation (Reparse-Safe Paths, Process/Win32 Safety, DIB Screenshots) | Complete |
| Phase 8 | Browser & Internet Automation (Playwright, HTTPS/SSRF Allowlist, Untrusted Fencing) | Complete |
| Phase 9 | Personal Knowledge Management (SQLite + FTS5 `0003`, Hybrid Retrieval, Citations) | Complete |
| Phase 10 | Controlled Long-Term Memory (SQLite `0004`, Review/Edit/Export Controls) | Complete |
| Phase 11 | Voice Assistant (Push-to-Talk Default, Optional Local Faster-Whisper STT & TTS) | Complete |
| Phase 12 | Autonomous Agentic Workflows (DAG Planner, Checkpoints/Resume `0005`, UI) | Complete |
| Phase 13 | External Integrations (Win32 DPAPI Vault, Official HTTPS Allowlists, SQLite `0007`) | Complete |
| Phase 14 | Multimodal Intelligence (Local-First Vision, Approval-Gated Screenshots, PDF Vision) | Complete |
| Phase 15 | Proactive Personal Assistant (Timezone/DST Scheduler `0006`, Rules, Notifications) | Complete |

## Setup & Verification (PowerShell)

    $PYTHON = "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"
    uv sync --python $PYTHON
    uv run aura
    uv run aura-gui
    .\scripts\verify.ps1

## Documentation

- `docs/architecture.md`, `docs/development-roadmap.md`, `docs/application-lifecycle.md`
- `docs/agent-and-tools.md`, `docs/windows-automation.md`, `docs/desktop-interface.md`
- `docs/browser-automation.md`, `docs/knowledge-management.md`, `docs/proactive-assistant.md`
- `docs/integrations_permission_model.md`, `docs/multimodal_privacy_and_routing.md`
- `docs/STABILIZATION_FINDINGS.md`, `docs/STABILIZATION_TEST_MATRIX.md`, `docs/STABILIZATION_ACCEPTANCE_REPORT.md`
