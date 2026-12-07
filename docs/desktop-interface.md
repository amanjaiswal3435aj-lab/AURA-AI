# Phase 6 — Desktop Application Interface

## Purpose

The `aura.ui` package delivers AURA's Windows desktop application using PySide6,
connecting every Phase 1-5 core service to a responsive GUI without blocking the
Qt main thread during SQLite queries, model streaming, or multi-step agent runs.

## Launching the desktop interface

- Desktop GUI (via module): `uv run python -m aura --gui`
- Desktop GUI (via script): `uv run aura-gui`
- Headless lifecycle smoke check: `uv run python -m aura`

## Architecture

- **`AsyncBackendBridge` (`aura.ui.bridge`):** Owns a dedicated background
  `asyncio` thread (`aura-asyncio-loop`) running `Application`. Widgets submit
  coroutines with race-free Qt signal callbacks (`on_progress`, `on_succeeded`,
  `on_failed`, `on_cancelled`, `on_finished`) and cancel long-running tasks
  safely via `AsyncTaskHandle.cancel()`.
- **`DesktopApprovalBridge` (`aura.ui.approval_bridge`):** Implements
  `ApprovalHandler` across the `asyncio` / Qt thread boundary, failing closed on
  timeout or window shutdown.
- **`ThemeManager` (`aura.ui.theme`):** Compiles Dark and Light QSS stylesheets
  with live toggling from the header bar, system tray, or Settings page.

## Desktop workspace & views (`aura.ui.widgets`)

- **Chat Workspace & Sidebar:** Persisted conversation list, message search,
  create/delete controls, live token streaming with immediate **Stop**
  cancellation, UTF-8 text file attachments (rejecting binary/oversized files),
  Chat vs. Agent mode selector, `ModelSelectorBar`, and `VoiceControlsWidget`.
- **Task Progress View:** Live `AgentProgressEvent` progress bar, step-by-step
  execution table, verified source citations, and explicit gap/warning list.
- **Tool History View:** Filterable SQLite `AuditRepository` log showing tool
  name, risk tier, policy decision, approval status, duration, and redacted
  arguments.
- **Memory Dashboard:** Conversation counts, rolling summary checkpoints, and
  persisted message search.
- **Automation Dashboard:** Registered tool metadata, policy previews, approved
  read-only directories, execution limits, and quick agent task launcher.
- **Approval Dialog, Settings, Notifications & System Tray:** Modeless
  fail-closed `ApprovalDialog`, live `SettingsPage`, dismissible
  `NotificationBanner` + `NotificationManager`, and `SystemTrayController` with
  minimize-to-tray and clean full exit.

## Bridge Synchronization, Persistent Preferences & Disabled Voice UI

`AsyncBackendBridge.stop()` preserves thread ownership and returns `False` if join times out. `DesktopPreferences` persist atomically in `<data_dir>/desktop_preferences.json`. `ModelSelectorBar` surfaces provider discovery errors visibly. `VoiceControlsWidget` remains disabled (`Voice disabled (Phase 11)`) until a real `VoiceBackend` is attached.
