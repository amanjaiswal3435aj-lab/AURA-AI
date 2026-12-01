# AURA AI

**Autonomous Utility and Reasoning Assistant** — a local-first, permission-controlled personal AI desktop assistant for Windows 11.

## Current status

Phase 1 — Project foundation: COMPLETE (2026-11-19). The Python package, validated configuration, rotating logging, startup failure handling, automated tests, linting, formatting, and dependency management have been implemented and verified.

## Development environment

- Windows 11, 64-bit
- Official Python Software Foundation CPython 3.14.10
- uv 0.13.8 or compatible
- Git
- Visual Studio Code

Use the official signed Python installation at:

```text
%LOCALAPPDATA%\Programs\Python\Python314\python.exe
```

Do not use the MSYS2 Python executable or the unsigned uv-managed interpreter on this machine; Windows Application Control blocked those executables during environment inspection.

## Setup (PowerShell)

Run these commands from the repository root:

```powershell
$PYTHON = "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"
uv sync --python $PYTHON
```

Run the application foundation check:

```powershell
uv run python -m aura
```

Run tests and lint checks:

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

To format files intentionally:

```powershell
uv run ruff format .
```

## Configuration

Copy `.env.example` to `.env` when local configuration is needed. Environment variables use the `AURA_` prefix. Never store credentials, API keys, or personal secrets in `.env`, source control, logs, or conversation memory. A future secrets component will use Windows Credential Manager through a dedicated interface.

The default application data directory is `%LOCALAPPDATA%\AURA AI`. Logs are written under its `logs` subdirectory, outside the source repository.

## Current architectural boundaries

- Model output is untrusted input; it cannot grant itself permissions.
- Computer actions will be exposed only through registered, schema-validated tools.
- Policy checks and human approvals remain outside the LLM.
- No unrestricted shell execution or arbitrary generated-code execution is part of the foundation.
- Local AI is optional; the application architecture will remain provider-independent.
- User data, local databases, logs, model files, and secrets stay outside the Git repository.

## Project roadmap

See `docs/development-roadmap.md` and `docs/architecture.md`.
