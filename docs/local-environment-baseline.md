# Local Development Environment Baseline

Captured during initial setup on 2026-11-17. This file records the development machine, not a requirement for all AURA users.

- OS: Windows 11 Home Single Language, 64-bit, build 26300.
- Shell: PowerShell 7.6.10 was reported during initial inspection.
- CPU: Intel Core i5-13420H, 8 cores / 12 logical processors.
- RAM: 15.64 GB visible to Windows.
- GPU: Intel UHD Graphics; no dedicated NVIDIA GPU was identified.
- Python: official signed CPython 3.14.10 at `%LOCALAPPDATA%\Programs\Python\Python314\python.exe`.
- Dependency manager: uv 0.13.8.
- Git: 2.55.0.windows.3.
- IDE: Visual Studio Code 1.146.0.
- Ollama: installed but configured for manual use; local models are not loaded by AURA at startup.

A temporary compatibility environment verified imports and smoke tests for PySide6, SQLAlchemy, Alembic, Pydantic, Pydantic Settings, pytest, pytest-asyncio, HTTPX, PyInstaller, and Ruff. These packages are not all installed in the permanent project environment until the corresponding phase needs them.
