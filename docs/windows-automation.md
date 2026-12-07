# Phase 7 — Windows Operating System Automation

## Purpose

Phase 7 adds narrow, strictly typed, policy-governed Windows automation tools
across four domains—System Information, File Management, Application Management,
and Desktop Operations—registered in `Application` (`30` total built-in tools)
and audited in SQLite via `AuditRepository`.

## Configured Boundaries

All boundaries are configured in `Settings` (via `.env` or environment variables)
and enforced deterministically by `PolicyEngine` plus defense-in-depth tool guards:

- **`AURA_AGENT_APPROVED_DIRECTORIES`**: Semicolon-separated list or JSON array
  of approved filesystem roots. Empty by default (default-deny for all file
  tools and screenshot outputs).
- **`AURA_AGENT_ALLOWED_APPLICATIONS`**: Semicolon- or comma-separated list of
  applications permitted for launch, window management, UI control, and close
  operations. Empty by default (default-deny).
- **`AURA_AGENT_PROTECTED_PROCESSES`**: Additional process names to protect.
  Always unioned with built-in critical Windows OS processes (`csrss.exe`,
  `lsass.exe`, `winlogon.exe`, `services.exe`, `svchost.exe`, `dwm.exe`,
  `explorer.exe`, etc.).
- **`AURA_AGENT_ALLOW_DESKTOP_INPUT`**: Default `false`. Must be set to `true`
  before `send_keyboard_shortcut`, `perform_mouse_action`, or
  `interact_ui_control` can even request approval.

## Tool Catalog

### 1. System Information (`aura.tools.system_info` — `READ_ONLY`)
- `get_system_info` — OS, CPU cores, RAM total, hostname, boot time, uptime.
- `get_resource_usage` — Live CPU, per-core CPU, RAM, and swap utilization.
- `get_disk_usage` — Mounted drive capacity and free storage.
- `get_battery_status` — Battery percentage, AC power state, remaining time.
- `get_network_status` — Adapter up/down states, IPs, and traffic counters.
- `list_running_processes` — Bounded process list (omits command lines/env vars).

### 2. File Management (`aura.tools.filesystem`, `aura.tools.file_management`)
- Read-only: `search_files`, `read_text_file`, `preview_organize_folder`.
- Approval-gated (`LOCAL_WRITE`): `create_directory`, `write_text_file`,
  `rename_path`, `copy_path`, `move_path`, `apply_organize_folder`,
  `create_project_structure`, `extract_archive` (Zip Slip, symlink, and
  streamed uncompressed size-cap protections).

### 3. Application Management (`aura.tools.windows_apps`)
- Read-only: `discover_installed_apps`, `list_windows`.
- Approval-gated (`SYSTEM_ACTION`, allowlisted non-protected apps only):
  `launch_application` (`shell=False`), `activate_window`, `manage_window`,
  `close_application`, `interact_ui_control` (anti-spoofing owning-process
  verification on every `hwnd`).

### 4. Desktop Operations (`aura.tools.desktop_ops`)
- Read-only: `read_clipboard`.
- Approval-gated: `write_clipboard`, `send_keyboard_shortcut` (safe allowlist,
  OS-critical chords blocked), `perform_mouse_action` (screen-bounds validated),
  `capture_screenshot` (`.png` confined to approved directories),
  `send_desktop_notification`.

## Hardened Windows 11 Safety Boundaries

All 30 built-in tools enforce fail-closed reparse/junction inspection, non-destructive ZIP rollback backup preservation, staged directory copies, `EXDEV`-only cross-volume moves, `pid` + `create_time` + canonical executable force-close binding, bounded `SendMessageTimeoutW` UI messages, allocation-before-empty clipboard writes, DIB-section virtual-screen screenshots, and cloud-disclosure blocking across all 9 `SENSITIVE_LOCAL_DATA_TOOLS`.
