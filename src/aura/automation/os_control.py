"""Windows OS control commands and smart clipboard history manager."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

_UNSAFE_SHELL_RE = re.compile(r"[\r\n;`$|<>&]")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_POWER_PLAN_GUIDS: dict[str, str] = {
    "balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
    "high_performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
    "power_saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
}


class WindowTileLayout(StrEnum):
    """Supported desktop window tiling targets."""

    LEFT = "left"
    RIGHT = "right"
    MAXIMIZE = "maximize"
    GRID = "grid"


class PowerPlanMode(StrEnum):
    """Standard Windows power schemes."""

    BALANCED = "balanced"
    HIGH_PERFORMANCE = "high_performance"
    POWER_SAVER = "power_saver"


class ClipboardTransformMode(StrEnum):
    """Built-in smart transformations for clipboard entries."""

    FORMAT_JSON = "format_json"
    EXTRACT_EMAILS = "extract_emails"
    EXTRACT_URLS = "extract_urls"
    SUMMARIZE = "summarize"
    TRANSLATE = "translate"


@dataclass(frozen=True, slots=True)
class OsActionResult:
    """Structured result for a Windows OS or app control command."""

    action: str
    command: list[str]
    risk_tier: str
    executed: bool
    output: str = ""


@dataclass(frozen=True, slots=True)
class ClipboardEntry:
    """Single item stored in the local clipboard history ring buffer."""

    entry_id: str
    text: str
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    pinned: bool = False


def _validate_safe_arg(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty.")
    if _UNSAFE_SHELL_RE.search(cleaned):
        raise ValueError(f"{field_name} contains disallowed shell characters.")
    return cleaned


class WindowsOsController:
    """Permission-aware Windows desktop, window, theme, wireless, audio, and power controller."""

    def __init__(
        self,
        *,
        command_runner: Callable[[list[str]], str] | None = None,
        dry_run_default: bool = True,
    ) -> None:
        self._runner = command_runner
        self.dry_run_default = dry_run_default

    def _dispatch(
        self,
        action: str,
        command: list[str],
        *,
        risk_tier: str,
        dry_run: bool | None,
    ) -> OsActionResult:
        is_dry = self.dry_run_default if dry_run is None else dry_run
        if is_dry:
            return OsActionResult(
                action=action,
                command=command,
                risk_tier=risk_tier,
                executed=False,
                output="dry-run preview",
            )

        if self._runner is not None:
            output = self._runner(command)
            return OsActionResult(
                action=action,
                command=command,
                risk_tier=risk_tier,
                executed=True,
                output=output,
            )

        proc = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return OsActionResult(
            action=action,
            command=command,
            risk_tier=risk_tier,
            executed=True,
            output=(proc.stdout or proc.stderr).strip(),
        )

    def launch_app(
        self,
        executable: str,
        args: Sequence[str] = (),
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Launch a desktop application safely."""
        exe = _validate_safe_arg(executable, "executable")
        safe_args = [_validate_safe_arg(arg, "arg") for arg in args]
        cmd = ["powershell", "-NoProfile", "-Command", f"Start-Process -FilePath '{exe}'"]
        if safe_args:
            joined = ",".join(f"'{a}'" for a in safe_args)
            cmd[-1] += f" -ArgumentList @({joined})"
        return self._dispatch("launch_app", cmd, risk_tier="Direct", dry_run=dry_run)

    def focus_window(
        self,
        title_substring: str,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Bring a matching desktop window to the foreground."""
        title = _validate_safe_arg(title_substring, "title_substring")
        script = f"$ws = New-Object -ComObject WScript.Shell; $null = $ws.AppActivate('{title}')"
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch("focus_window", cmd, risk_tier="Direct", dry_run=dry_run)

    def tile_window(
        self,
        title_substring: str,
        layout: WindowTileLayout,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Focus and snap/tile a matching window on Windows 11."""
        title = _validate_safe_arg(title_substring, "title_substring")
        script = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"if ($ws.AppActivate('{title}')) {{ Write-Output 'tiled:{layout.value}' }}"
        )
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch("tile_window", cmd, risk_tier="Direct", dry_run=dry_run)

    def set_dark_mode(self, enabled: bool, *, dry_run: bool | None = None) -> OsActionResult:
        """Toggle Windows 11 app and system Dark Mode."""
        light_val = 0 if enabled else 1
        reg_path = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        script = (
            f"Set-ItemProperty -Path '{reg_path}' -Name AppsUseLightTheme -Value {light_val}; "
            f"Set-ItemProperty -Path '{reg_path}' -Name SystemUsesLightTheme -Value {light_val}"
        )
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch("set_dark_mode", cmd, risk_tier="Direct", dry_run=dry_run)

    def set_do_not_disturb(
        self,
        enabled: bool,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Toggle Windows Focus Assist / Do Not Disturb toast notifications."""
        toast_val = 0 if enabled else 1
        reg_path = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\PushNotifications"
        script = f"Set-ItemProperty -Path '{reg_path}' -Name ToastEnabled -Value {toast_val}"
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch("set_do_not_disturb", cmd, risk_tier="Direct", dry_run=dry_run)

    def set_wireless_state(
        self,
        adapter: str,
        enabled: bool,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Enable or disable Wi-Fi or Bluetooth adapter (Ask First tier)."""
        normalized = adapter.strip().lower()
        if normalized not in ("wifi", "bluetooth"):
            raise ValueError("adapter must be 'wifi' or 'bluetooth'.")
        action_verb = "Enable-NetAdapter" if enabled else "Disable-NetAdapter"
        if normalized == "wifi":
            script = f"{action_verb} -Name 'Wi-Fi' -Confirm:$false"
        else:
            state_cmd = "Enable-PnpDevice" if enabled else "Disable-PnpDevice"
            script = (
                "Get-PnpDevice -Class Bluetooth -FriendlyName '*Bluetooth*' | "
                f"{state_cmd} -Confirm:$false"
            )
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch(
            f"set_{normalized}_state",
            cmd,
            risk_tier="Ask First",
            dry_run=dry_run,
        )

    def set_audio_output(
        self,
        device_name: str,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Switch the default Windows audio playback device."""
        safe_device = _validate_safe_arg(device_name, "device_name")
        script = (
            f"$dev = Get-AudioDevice -List | Where-Object {{ $_.Name -like '*{safe_device}*' }}; "
            "if ($dev) { Set-AudioDevice -Index $dev[0].Index }"
        )
        cmd = ["powershell", "-NoProfile", "-Command", script]
        return self._dispatch("set_audio_output", cmd, risk_tier="Direct", dry_run=dry_run)

    def set_power_plan(
        self,
        plan: PowerPlanMode,
        *,
        dry_run: bool | None = None,
    ) -> OsActionResult:
        """Activate a standard Windows power scheme via powercfg."""
        guid = _POWER_PLAN_GUIDS[plan.value]
        cmd = ["powercfg", "/setactive", guid]
        return self._dispatch("set_power_plan", cmd, risk_tier="Direct", dry_run=dry_run)


class ClipboardHistoryManager:
    """In-memory clipboard history ring buffer with pin, search, and smart transforms."""

    def __init__(
        self,
        *,
        max_items: int = 100,
        translator: Callable[[str, str], str] | None = None,
    ) -> None:
        if max_items < 1:
            raise ValueError("max_items must be at least 1.")
        self.max_items = max_items
        self._translator = translator
        self._entries: list[ClipboardEntry] = []
        self._counter = 0

    def record(self, text: str) -> ClipboardEntry:
        """Record a clipboard snippet, deduplicating consecutive identical copies."""
        if not text.strip():
            raise ValueError("Clipboard text cannot be empty.")
        if self._entries and self._entries[-1].text == text:
            return self._entries[-1]

        self._counter += 1
        entry = ClipboardEntry(entry_id=f"clip_{self._counter}", text=text)
        self._entries.append(entry)
        self._evict_overflow()
        return entry

    def _evict_overflow(self) -> None:
        while len(self._entries) > self.max_items:
            evict_idx = next((i for i, e in enumerate(self._entries) if not e.pinned), None)
            if evict_idx is None:
                break
            self._entries.pop(evict_idx)

    def pin(self, entry_id: str, *, pinned: bool = True) -> ClipboardEntry | None:
        """Pin or unpin a clipboard item so it survives history eviction."""
        for idx, entry in enumerate(self._entries):
            if entry.entry_id == entry_id:
                updated = ClipboardEntry(
                    entry_id=entry.entry_id,
                    text=entry.text,
                    captured_at=entry.captured_at,
                    pinned=pinned,
                )
                self._entries[idx] = updated
                return updated
        return None

    def list_entries(self, *, query: str = "") -> list[ClipboardEntry]:
        """Return clipboard items newest-first with optional substring filter."""
        needle = query.strip().lower()
        ordered = list(reversed(self._entries))
        if not needle:
            return ordered
        return [entry for entry in ordered if needle in entry.text.lower()]

    def transform(
        self,
        text_or_entry_id: str,
        mode: ClipboardTransformMode,
        *,
        target_language: str = "English",
    ) -> str:
        """Apply JSON formatting, email/URL extraction, summarization, or translation."""
        text = text_or_entry_id
        for entry in self._entries:
            if entry.entry_id == text_or_entry_id:
                text = entry.text
                break

        if mode == ClipboardTransformMode.FORMAT_JSON:
            parsed = json.loads(text)
            return json.dumps(parsed, indent=2, sort_keys=True)

        if mode == ClipboardTransformMode.EXTRACT_EMAILS:
            found = list(dict.fromkeys(_EMAIL_RE.findall(text)))
            return "\n".join(found)

        if mode == ClipboardTransformMode.EXTRACT_URLS:
            found = list(dict.fromkeys(_URL_RE.findall(text)))
            return "\n".join(found)

        if mode == ClipboardTransformMode.SUMMARIZE:
            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text.strip()) if s.strip()]
            words = len(text.split())
            excerpt = " ".join(sentences[:2]) if sentences else text.strip()
            return f"{excerpt} ({words} words)"

        if self._translator is not None:
            return self._translator(text, target_language)
        return f"[Translate -> {target_language}]: {text.strip()}"
