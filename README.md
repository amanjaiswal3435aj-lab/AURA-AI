# AURA AI

**Autonomous Utility and Reasoning Assistant** -- a local-first, permission-controlled personal AI desktop assistant for Windows 11.

## Current Status

**Phases 1--7: COMPLETE & STABILIZED (2026-12-07).**

| Phase | Scope | Status |
|---|---|---|
| Phase 1 | Project Foundation, Settings, Logging, Bootstrap | Complete & Stabilized |
| Phase 2 | Application Core (Lifecycle, Registry, EventBus, State, Sessions, Tasks) | Complete & Stabilized |
| Phase 3 | AI Provider Engine (Ollama local-only, optional HTTPS OpenAI-compatible, Discovery, Deadlines) | Complete & Stabilized |
| Phase 4 | Conversation Engine (SQLite + Alembic, Context Budgets, Summarization, Search) | Complete & Stabilized |
| Phase 5 | Agent Architecture & Tool Calling (Planner, PolicyEngine, Mandatory Approval Binding, Two-Stage Audit) | Complete & Stabilized |
| Phase 6 | PySide6 Desktop Interface (Chat, Streaming, Dashboards, Approval Dialog, Tray, Persistent Preferences) | Complete & Stabilized |
| Phase 7 | Windows 11 Automation (30 Registered Typed Tools, Reparse-Safe Paths, Process/Win32 Safety) | Complete & Stabilized |
| Phase 8+ | Advanced Capabilities & Voice Engine (Phase 11) | Not Started (Gated on Stabilization Acceptance) |

## Non-Negotiable Architecture

- **Deterministic Policy Authority:** The LLM never approves its own tool calls, modifies policy, or runs arbitrary shell/PowerShell commands.
- **Deny-by-Default Boundaries:** Filesystem access requires `AURA_AGENT_APPROVED_DIRECTORIES`; app control requires `AURA_AGENT_ALLOWED_APPLICATIONS`; desktop input requires `AURA_AGENT_ALLOW_DESKTOP_INPUT=true`; clipboard reading requires `AURA_AGENT_ALLOW_CLIPBOARD_READ=true` plus per-operation approval; cloud sharing of local telemetry/clipboard/screenshots is blocked unless `AURA_AGENT_ALLOW_CLOUD_SENSITIVE_DATA=true`.
- **Local-First & Resource-Aware:** Ollama stays loopback-only and lazy; AURA never auto-starts Ollama, auto-pulls models, or implicitly falls back to cloud providers.
- **Voice UI:** Phase 11 voice engine is out of scope; microphone and TTS controls remain explicitly disabled until a real `VoiceBackend` is attached.

## Development Environment

- Windows 11, 64-bit
- Official signed Python Software Foundation CPython 3.14.10 (`%LOCALAPPDATA%\Programs\Python\Python314\python.exe`)
- `uv` 0.13.8+, Git, PowerShell, VS Code

Do not use MSYS2 Python or unsigned interpreters blocked by Windows Application Control.

## Setup & Verification (PowerShell)

```powershell
$PYTHON = "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"
uv sync --python $PYTHON

# Headless bootstrap check (resolves 15 services, clean RUNNING -> STOPPED lifecycle)
uv run aura

# Launch desktop GUI
uv run aura-gui

# Full verification suite (lockfile, bootstrap, pytest, ruff lint/format, pip check)
.\scripts\verify.ps1
```

## Documentation

- `docs/architecture.md` -- Implemented Phases 1--7 architecture and trust boundaries
- `docs/development-roadmap.md` -- Phase milestones and stabilization gate
- `docs/application-lifecycle.md` -- Service startup, coordinated shutdown, and worker draining
- `docs/ai-provider-contracts.md` & `docs/ai-provider-management.md` -- Provider abstraction, discovery, and monotonic deadlines
- `docs/conversation-engine.md` -- SQLite persistence, context budgets, and summarization
- `docs/agent-and-tools.md` -- Tool contracts, mandatory approval binding, worker reconciliation, and two-stage audit
- `docs/windows-automation.md` -- All 30 built-in tools and Win32/filesystem safety boundaries
- `docs/desktop-interface.md` -- PySide6 GUI, AsyncBackendBridge, persistent preferences, and tray behavior
- `docs/STABILIZATION_FINDINGS.md`, `docs/STABILIZATION_TEST_MATRIX.md`, `docs/STABILIZATION_ACCEPTANCE_REPORT.md`

### Phase 8 -- Browser and Internet Automation

Phase 8 adds isolated Playwright browser lifecycle management (`BrowserSessionManager`), strict HTTPS/domain-allowlist/SSRF validation (`url_security.py`), untrusted webpage data fencing (`untrusted.py`), grounded extractive summarization with verifiable citations and result verification (`research.py`), and 12 controlled `ToolCategory.WEB` tools (bringing total built-in tools to 42 across 16 wired services). See `docs/browser-automation.md` for configuration (`AURA_BROWSER_*`) and optional Playwright Chromium installation.

### Phase 9A -- Personal Knowledge Management

Phase 9A adds local-first Personal Knowledge Management (`aura.knowledge`) backed by SQLite WAL + FTS5 (`0003_knowledge_index`), format-aware extraction (`.pdf`, `.docx`, `.xlsx`, `.csv`, `.json`, `.md`, `.txt`, `.py`/source code, and images), hybrid BM25 + semantic RRF retrieval, `<UNTRUSTED_DOCUMENT_DATA>` fencing, cloud privacy protection, and 9 controlled `ToolCategory.KNOWLEDGE` tools (bringing total built-in tools to 51 across 17 wired services). See `docs/knowledge-management.md` for configuration.
