"""Section 7 productivity, scheduling & workflow automation tools (Items 61-70)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import psutil
from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(password|passwd|secret|api[_-]?key|token|bearer)\s*[:=]\s*\S+"),
    re.compile(r"\b(?:sk|pk|ghp|gho|glpat|xoxb|xoxp)-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    re.compile(r"\b(?:\d[ -]*?){13,19}\b"),
)

_ALLOWED_ROUTINE_APPS = frozenset(
    {
        "code",
        "code.exe",
        "wt",
        "wt.exe",
        "pwsh",
        "pwsh.exe",
        "powershell",
        "powershell.exe",
        "cmd",
        "cmd.exe",
        "msedge",
        "msedge.exe",
        "chrome",
        "chrome.exe",
        "spotify",
        "spotify.exe",
        "notion",
        "notion.exe",
        "obsidian",
        "obsidian.exe",
        "explorer",
        "explorer.exe",
    }
)

_CALL_PROCESS_NAMES = frozenset(
    {
        "zoom.exe",
        "teams.exe",
        "ms-teams.exe",
        "webex.exe",
        "discord.exe",
        "obs64.exe",
        "obs32.exe",
        "vlc.exe",
        "mpv.exe",
    }
)

_QUIET_TITLE_KEYWORDS = (
    "zoom meeting",
    "microsoft teams",
    "google meet",
    "powerpoint slide show",
    "obs studio",
    "screen sharing",
)

_EXCLUDED_SCAN_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
)


def _redact_sensitive_text(text: str) -> tuple[str, bool]:
    redacted = text
    changed = False
    for pat in _SECRET_PATTERNS:
        new_text, count = pat.subn("[REDACTED_SECRET]", redacted)
        if count > 0:
            redacted = new_text
            changed = True
    return redacted, changed


def _classify_clip_kind(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(("http://", "https://")):
        return "url"
    if stripped.startswith(("uv ", "git ", "pytest ", "python ", "npm ", "Set-Location ")):
        return "command"
    if "\n" in stripped:
        return "multiline_snippet"
    return "text"


def _parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class CompileDailyBriefingInput(StrictToolModel):
    """Compile a concise morning briefing from cached feeds, deadlines & system stats (Item 61)."""

    max_deadlines: int = Field(default=5, ge=1, le=20)
    include_system_status: bool = True


class CompileDailyBriefingOutput(StrictToolModel):
    generated_at_utc: str
    cached_briefing_excerpt: str
    upcoming_deadlines: tuple[str, ...] = ()
    due_flashcards_count: int = Field(ge=0)
    focus_mode_active: bool
    system_summary: str
    markdown_briefing: str


class ManageFocusModeInput(StrictToolModel):
    """Start, check, tick, or stop a Pomodoro Focus Mode session (Item 62)."""

    action: Literal["start", "status", "tick", "stop"] = "status"
    session_label: str = Field(default="Deep Work", min_length=1, max_length=80)
    duration_minutes: int = Field(default=25, ge=1, le=180)
    break_minutes: int = Field(default=5, ge=1, le=60)
    launch_apps: tuple[str, ...] = ()


class ManageFocusModeOutput(StrictToolModel):
    action: str
    active: bool
    session_label: str
    duration_minutes: int = Field(ge=0)
    remaining_minutes: float = Field(ge=0.0)
    notifications_silenced: bool
    launched_apps: tuple[str, ...] = ()
    detail: str


class TrackScreenTimeWellnessInput(StrictToolModel):
    """Track uninterrupted screen time and emit eye-rest/stretch nudges (Item 64)."""

    action: Literal["heartbeat", "status", "acknowledge_break", "reset"] = "heartbeat"
    max_continuous_minutes: int = Field(default=50, ge=5, le=240)
    simulated_elapsed_minutes: float | None = Field(default=None, ge=0.0, le=1440.0)


class TrackScreenTimeWellnessOutput(StrictToolModel):
    action: str
    continuous_minutes: float = Field(ge=0.0)
    threshold_minutes: int = Field(ge=1)
    nudge_due: bool
    breaks_taken_today: int = Field(ge=0)
    recommendation: str


class ManageClipboardHistoryInput(StrictToolModel):
    """Save, search, list, or clear local searchable clipboard history (Item 65)."""

    action: Literal["record", "search", "list", "clear"] = "list"
    text: str | None = Field(default=None, min_length=1, max_length=8000)
    capture_current: bool = False
    query: str | None = Field(default=None, min_length=1, max_length=200)
    limit: int = Field(default=15, ge=1, le=100)


class ClipboardEntryRecord(StrictToolModel):
    entry_id: str
    kind: str
    preview: str
    redacted: bool
    captured_at_utc: str


class ManageClipboardHistoryOutput(StrictToolModel):
    action: str
    total_entries: int = Field(ge=0)
    entries: tuple[ClipboardEntryRecord, ...] = ()
    detail: str


class ManageAppRoutinesInput(StrictToolModel):
    """Save, list, run, or delete named multi-app workspace routines (Item 66)."""

    action: Literal["save_routine", "list_routines", "run_routine", "delete_routine"]
    routine_name: str | None = Field(default=None, min_length=1, max_length=60)
    apps: tuple[str, ...] = ()
    urls: tuple[str, ...] = ()
    enable_focus_mode: bool = False
    dry_run: bool = False


class AppRoutineSummary(StrictToolModel):
    routine_name: str
    apps: tuple[str, ...] = ()
    urls: tuple[str, ...] = ()
    enable_focus_mode: bool = False


class ManageAppRoutinesOutput(StrictToolModel):
    action: str
    routines: tuple[AppRoutineSummary, ...] = ()
    launched_items: tuple[str, ...] = ()
    detail: str


class CompileEndOfDayRecapInput(StrictToolModel):
    """Compile a local end-of-day recap of modified files and completed tasks (Item 67)."""

    hours_lookback: int = Field(default=16, ge=1, le=72)
    max_files: int = Field(default=25, ge=1, le=100)


class CompileEndOfDayRecapOutput(StrictToolModel):
    recap_markdown_path: str
    modified_files_count: int = Field(ge=0)
    modified_files: tuple[str, ...] = ()
    completed_deadlines_count: int = Field(ge=0)
    focus_sessions_completed: int = Field(ge=0)
    markdown_recap: str


class ManageContextRemindersInput(StrictToolModel):
    """Create, list, evaluate, or dismiss context-triggered reminders (Item 68)."""

    action: Literal["add", "list", "evaluate_context", "dismiss"]
    reminder_id: str | None = Field(default=None, min_length=1, max_length=64)
    message: str | None = Field(default=None, min_length=1, max_length=300)
    trigger_type: Literal[
        "process_running",
        "window_title_contains",
        "focus_mode_active",
    ] = "process_running"
    trigger_pattern: str = Field(default="", max_length=120)
    observed_processes: tuple[str, ...] | None = None
    observed_window_titles: tuple[str, ...] | None = None


class ContextReminderRecord(StrictToolModel):
    reminder_id: str
    message: str
    trigger_type: str
    trigger_pattern: str
    triggered_count: int = Field(ge=0)
    active: bool


class ManageContextRemindersOutput(StrictToolModel):
    action: str
    total_active: int = Field(ge=0)
    reminders: tuple[ContextReminderRecord, ...] = ()
    matched_reminders: tuple[ContextReminderRecord, ...] = ()
    detail: str


class EvaluateQuietModeStateInput(StrictToolModel):
    """Detect active calls, fullscreen presentations, or Focus Mode to silence alerts (Item 70)."""

    observed_processes: tuple[str, ...] | None = None
    observed_window_titles: tuple[str, ...] | None = None
    fullscreen_active: bool = False


class EvaluateQuietModeStateOutput(StrictToolModel):
    should_silence_non_urgent: bool
    focus_mode_active: bool
    detected_activities: tuple[str, ...] = ()
    reason: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class CompileDailyBriefingTool(BaseTool[CompileDailyBriefingInput, CompileDailyBriefingOutput]):
    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._metadata = ToolMetadata(
            name="compile_daily_briefing",
            description=(
                "Compile a concise daily briefing combining cached weather/news feeds, "
                "upcoming academic deadlines, due flashcards, Focus Mode status, and system health."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CompileDailyBriefingInput]:
        return CompileDailyBriefingInput

    @property
    def output_model(self) -> type[CompileDailyBriefingOutput]:
        return CompileDailyBriefingOutput

    def _run_sync(self, params: CompileDailyBriefingInput) -> CompileDailyBriefingOutput:
        now = datetime.now(UTC)
        now_iso = now.isoformat()

        briefing_json = self._data_dir / "briefings" / "latest_briefing.json"
        cached_excerpt = "No cached web briefing available yet."
        if briefing_json.exists():
            try:
                raw = json.loads(briefing_json.read_text(encoding="utf-8"))
                snippets = [
                    str(it.get("snippet", "")).strip()
                    for it in raw.get("items", [])
                    if it.get("ok") and it.get("snippet")
                ]
                if snippets:
                    cached_excerpt = " | ".join(snippets)[:500]
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        deadlines_file = self._data_dir / "study" / "deadlines.json"
        upcoming: list[str] = []
        if deadlines_file.exists():
            try:
                raw_dl = json.loads(deadlines_file.read_text(encoding="utf-8"))
                active_dl = [d for d in raw_dl.get("deadlines", []) if not d.get("completed")]
                active_dl.sort(key=lambda d: str(d.get("due_at_utc", "")))
                for d in active_dl[: params.max_deadlines]:
                    subj = d.get("subject", "General")
                    upcoming.append(f"[{subj}] {d.get('title')} (due {d.get('due_at_utc')})")
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        due_cards = 0
        decks_dir = self._data_dir / "study" / "flashcards"
        if decks_dir.is_dir():
            for deck_file in decks_dir.glob("*.json"):
                try:
                    raw_deck = json.loads(deck_file.read_text(encoding="utf-8"))
                    for c in raw_deck.get("cards", []):
                        due_str = c.get("due_at_utc")
                        if due_str and _parse_iso_utc(str(due_str)) <= now:
                            due_cards += 1
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Suppressed non-fatal exception", exc_info=True
                    )

        focus_file = self._data_dir / "productivity" / "focus_state.json"
        focus_active = False
        if focus_file.exists():
            try:
                focus_active = bool(
                    json.loads(focus_file.read_text(encoding="utf-8")).get("active")
                )
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        sys_summary = "System telemetry skipped."
        if params.include_system_status:
            try:
                vm = psutil.virtual_memory()
                cpu = psutil.cpu_percent(interval=0.05)
                batt = None
                if hasattr(psutil, "sensors_battery"):
                    try:
                        batt = psutil.sensors_battery()
                    except Exception:
                        batt = None
                batt_state = "charging" if (batt and batt.power_plugged) else "battery"
                batt_txt = f", battery {round(batt.percent)}% ({batt_state})" if batt else ""
                sys_summary = (
                    f"{platform.system()} {platform.release()}: CPU {cpu:.0f}%, "
                    f"RAM {vm.percent:.0f}% used{batt_txt}"
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "System telemetry unavailable during daily briefing.", exc_info=True
                )
                sys_summary = f"{platform.system()} {platform.release()}: telemetry unavailable"

        lines = [
            f"# Daily Briefing ({now_iso})",
            "",
            f"- **System:** {sys_summary}",
            f"- **Focus Mode:** {'Active' if focus_active else 'Off'}",
            f"- **Due Flashcards:** {due_cards}",
            f"- **News/Weather Snapshot:** {cached_excerpt}",
            "",
            "## Top Upcoming Deadlines",
        ]
        if upcoming:
            lines.extend(f"- {item}" for item in upcoming)
        else:
            lines.append("- No pending deadlines tracked.")

        return CompileDailyBriefingOutput(
            generated_at_utc=now_iso,
            cached_briefing_excerpt=cached_excerpt,
            upcoming_deadlines=tuple(upcoming),
            due_flashcards_count=due_cards,
            focus_mode_active=focus_active,
            system_summary=sys_summary,
            markdown_briefing="\n".join(lines),
        )

    async def execute(self, params: CompileDailyBriefingInput) -> CompileDailyBriefingOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageFocusModeTool(BaseTool[ManageFocusModeInput, ManageFocusModeOutput]):
    def __init__(self, data_dir: Path) -> None:
        self._state_path = data_dir / "productivity" / "focus_state.json"
        self._metadata = ToolMetadata(
            name="manage_focus_mode",
            description=(
                "Activate, inspect, or stop Focus Mode with a Pomodoro timer, notification "
                "silencing state, and optional allowlisted work app launch."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageFocusModeInput]:
        return ManageFocusModeInput

    @property
    def output_model(self) -> type[ManageFocusModeOutput]:
        return ManageFocusModeOutput

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {
                "active": False,
                "session_label": "Deep Work",
                "duration_minutes": 25,
                "started_at_utc": None,
                "completed_today": 0,
                "completed_date": datetime.now(UTC).date().isoformat(),
            }
        return dict(json.loads(self._state_path.read_text(encoding="utf-8")))

    def _save(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _run_sync(self, params: ManageFocusModeInput) -> ManageFocusModeOutput:
        now = datetime.now(UTC)
        today_str = now.date().isoformat()
        state = self._load()
        if state.get("completed_date") != today_str:
            state["completed_date"] = today_str
            state["completed_today"] = 0

        launched: list[str] = []
        if params.action == "start":
            for raw_app in params.launch_apps:
                exe_name = Path(raw_app.strip()).name.lower()
                if exe_name not in _ALLOWED_ROUTINE_APPS:
                    raise ToolExecutionError(f"App '{raw_app}' is not in the Focus Mode allowlist.")
                resolved = shutil.which(raw_app.strip())
                if resolved:
                    subprocess.Popen(
                        [resolved],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched.append(exe_name)

            state["active"] = True
            state["session_label"] = params.session_label.strip()
            state["duration_minutes"] = params.duration_minutes
            state["break_minutes"] = params.break_minutes
            state["started_at_utc"] = now.isoformat()
            self._save(state)
            return ManageFocusModeOutput(
                action="start",
                active=True,
                session_label=str(state["session_label"]),
                duration_minutes=params.duration_minutes,
                remaining_minutes=float(params.duration_minutes),
                notifications_silenced=True,
                launched_apps=tuple(launched),
                detail=(
                    f"Focus Mode '{state['session_label']}' started "
                    f"for {params.duration_minutes} min."
                ),
            )

        if params.action == "stop":
            was_active = bool(state.get("active"))
            if was_active:
                state["completed_today"] = int(state.get("completed_today", 0)) + 1
            state["active"] = False
            state["started_at_utc"] = None
            self._save(state)
            return ManageFocusModeOutput(
                action="stop",
                active=False,
                session_label=str(state.get("session_label", "Deep Work")),
                duration_minutes=int(state.get("duration_minutes", 25)),
                remaining_minutes=0.0,
                notifications_silenced=False,
                detail="Focus Mode stopped and notifications restored.",
            )

        active = bool(state.get("active"))
        dur = int(state.get("duration_minutes", 25))
        rem = 0.0
        if active and state.get("started_at_utc"):
            elapsed_min = (
                now - _parse_iso_utc(str(state["started_at_utc"]))
            ).total_seconds() / 60.0
            rem = max(0.0, round(dur - elapsed_min, 2))
            if rem == 0.0 and params.action == "tick":
                state["active"] = False
                state["completed_today"] = int(state.get("completed_today", 0)) + 1
                self._save(state)
                active = False

        return ManageFocusModeOutput(
            action=params.action,
            active=active,
            session_label=str(state.get("session_label", "Deep Work")),
            duration_minutes=dur,
            remaining_minutes=rem,
            notifications_silenced=active,
            detail=(
                f"Focus Mode active ({rem:.1f} min remaining)."
                if active
                else "Focus Mode is currently inactive."
            ),
        )

    async def execute(self, params: ManageFocusModeInput) -> ManageFocusModeOutput:
        return await asyncio.to_thread(self._run_sync, params)


class TrackScreenTimeWellnessTool(
    BaseTool[TrackScreenTimeWellnessInput, TrackScreenTimeWellnessOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._state_path = data_dir / "productivity" / "screen_time.json"
        self._metadata = ToolMetadata(
            name="track_screen_time_wellness",
            description=(
                "Track uninterrupted screen time and emit eye-rest / stretch break nudges "
                "when continuous screen duration exceeds the configured threshold."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TrackScreenTimeWellnessInput]:
        return TrackScreenTimeWellnessInput

    @property
    def output_model(self) -> type[TrackScreenTimeWellnessOutput]:
        return TrackScreenTimeWellnessOutput

    def _run_sync(self, params: TrackScreenTimeWellnessInput) -> TrackScreenTimeWellnessOutput:
        now = datetime.now(UTC)
        today_str = now.date().isoformat()
        if self._state_path.exists():
            state = dict(json.loads(self._state_path.read_text(encoding="utf-8")))
        else:
            state = {
                "session_start_utc": now.isoformat(),
                "date": today_str,
                "breaks_taken_today": 0,
                "nudge_acknowledged": False,
            }

        if state.get("date") != today_str:
            state["date"] = today_str
            state["breaks_taken_today"] = 0

        if params.action in {"acknowledge_break", "reset"}:
            if params.action == "acknowledge_break":
                state["breaks_taken_today"] = int(state.get("breaks_taken_today", 0)) + 1
            state["session_start_utc"] = now.isoformat()
            state["nudge_acknowledged"] = False
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
            return TrackScreenTimeWellnessOutput(
                action=params.action,
                continuous_minutes=0.0,
                threshold_minutes=params.max_continuous_minutes,
                nudge_due=False,
                breaks_taken_today=int(state["breaks_taken_today"]),
                recommendation="Screen timer reset. Next eye-rest check in 50 minutes.",
            )

        if params.simulated_elapsed_minutes is not None:
            continuous = round(params.simulated_elapsed_minutes, 2)
        else:
            start_dt = _parse_iso_utc(str(state.get("session_start_utc", now.isoformat())))
            continuous = max(0.0, round((now - start_dt).total_seconds() / 60.0, 2))

        nudge_due = continuous >= float(params.max_continuous_minutes)
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

        rec = (
            f"You have been active for {continuous:.0f} min. Take a 2-5 min stretch and follow "
            "the 20-20-20 rule (look 20 ft away for 20 seconds)."
            if nudge_due
            else f"Continuous screen time is {continuous:.0f}/{params.max_continuous_minutes} min."
        )
        return TrackScreenTimeWellnessOutput(
            action=params.action,
            continuous_minutes=continuous,
            threshold_minutes=params.max_continuous_minutes,
            nudge_due=nudge_due,
            breaks_taken_today=int(state.get("breaks_taken_today", 0)),
            recommendation=rec,
        )

    async def execute(
        self,
        params: TrackScreenTimeWellnessInput,
    ) -> TrackScreenTimeWellnessOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageClipboardHistoryTool(
    BaseTool[ManageClipboardHistoryInput, ManageClipboardHistoryOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._history_path = data_dir / "productivity" / "clipboard_history.json"
        self._metadata = ToolMetadata(
            name="manage_clipboard_history",
            description=(
                "Maintain a local, searchable clipboard history with automatic redaction of "
                "passwords, tokens, and payment numbers."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageClipboardHistoryInput]:
        return ManageClipboardHistoryInput

    @property
    def output_model(self) -> type[ManageClipboardHistoryOutput]:
        return ManageClipboardHistoryOutput

    def _load(self) -> list[dict[str, Any]]:
        if not self._history_path.exists():
            return []
        raw = json.loads(self._history_path.read_text(encoding="utf-8"))
        return list(raw.get("entries", []))

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self._history_path.parent.mkdir(parents=True, exist_ok=True)
        self._history_path.write_text(
            json.dumps({"entries": entries[:200]}, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _read_os_clipboard() -> str:
        if os.name == "nt":
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return (res.stdout or "").strip()
        return ""

    def _run_sync(self, params: ManageClipboardHistoryInput) -> ManageClipboardHistoryOutput:
        entries = self._load()
        if params.action == "clear":
            self._save([])
            return ManageClipboardHistoryOutput(
                action="clear",
                total_entries=0,
                detail="Cleared local clipboard history.",
            )

        if params.action == "record":
            raw_text = params.text
            if raw_text is None and params.capture_current:
                raw_text = self._read_os_clipboard()
            if not raw_text or not raw_text.strip():
                raise ToolExecutionError(
                    "Provide 'text' or set capture_current=True with clipboard text."
                )
            cleaned, was_redacted = _redact_sensitive_text(raw_text.strip())
            entry = {
                "entry_id": uuid.uuid4().hex[:10],
                "kind": _classify_clip_kind(cleaned),
                "content": cleaned,
                "redacted": was_redacted,
                "captured_at_utc": datetime.now(UTC).isoformat(),
            }
            entries = [e for e in entries if e.get("content") != cleaned]
            entries.insert(0, entry)
            self._save(entries)
            rec = ClipboardEntryRecord(
                entry_id=entry["entry_id"],
                kind=entry["kind"],
                preview=cleaned[:240],
                redacted=was_redacted,
                captured_at_utc=entry["captured_at_utc"],
            )
            return ManageClipboardHistoryOutput(
                action="record",
                total_entries=len(entries),
                entries=(rec,),
                detail="Recorded clipboard snippet in local history.",
            )

        if params.action == "search":
            if not params.query:
                raise ToolExecutionError("'query' is required for action='search'.")
            q_low = params.query.strip().lower()
            matched = [
                e
                for e in entries
                if q_low in str(e.get("content", "")).lower()
                or q_low in str(e.get("kind", "")).lower()
            ][: params.limit]
        else:
            matched = entries[: params.limit]

        records = tuple(
            ClipboardEntryRecord(
                entry_id=str(e["entry_id"]),
                kind=str(e.get("kind", "text")),
                preview=str(e.get("content", ""))[:240],
                redacted=bool(e.get("redacted", False)),
                captured_at_utc=str(e.get("captured_at_utc", "")),
            )
            for e in matched
        )
        return ManageClipboardHistoryOutput(
            action=params.action,
            total_entries=len(entries),
            entries=records,
            detail=f"Returned {len(records)} clipboard history entry(ies).",
        )

    async def execute(self, params: ManageClipboardHistoryInput) -> ManageClipboardHistoryOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageAppRoutinesTool(BaseTool[ManageAppRoutinesInput, ManageAppRoutinesOutput]):
    def __init__(self, data_dir: Path) -> None:
        self._routines_path = data_dir / "productivity" / "routines.json"
        self._focus_path = data_dir / "productivity" / "focus_state.json"
        self._metadata = ToolMetadata(
            name="manage_app_routines",
            description=(
                "Define and launch named multi-app workspace routines (e.g., 'work_mode') "
                "using allowlisted local executables and HTTPS URLs."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=25.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageAppRoutinesInput]:
        return ManageAppRoutinesInput

    @property
    def output_model(self) -> type[ManageAppRoutinesOutput]:
        return ManageAppRoutinesOutput

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self._routines_path.exists():
            return {}
        return dict(json.loads(self._routines_path.read_text(encoding="utf-8")).get("routines", {}))

    def _save(self, routines: dict[str, dict[str, Any]]) -> None:
        self._routines_path.parent.mkdir(parents=True, exist_ok=True)
        self._routines_path.write_text(
            json.dumps({"routines": routines}, indent=2),
            encoding="utf-8",
        )

    def _run_sync(self, params: ManageAppRoutinesInput) -> ManageAppRoutinesOutput:
        routines = self._load()

        if params.action == "list_routines":
            summaries = tuple(
                AppRoutineSummary(
                    routine_name=name,
                    apps=tuple(cfg.get("apps", ())),
                    urls=tuple(cfg.get("urls", ())),
                    enable_focus_mode=bool(cfg.get("enable_focus_mode", False)),
                )
                for name, cfg in sorted(routines.items())
            )
            return ManageAppRoutinesOutput(
                action="list_routines",
                routines=summaries,
                detail=f"Loaded {len(summaries)} saved routine(s).",
            )

        if not params.routine_name:
            raise ToolExecutionError("'routine_name' is required.")
        key = params.routine_name.strip().lower()

        if params.action == "save_routine":
            clean_apps: list[str] = []
            for raw_app in params.apps:
                exe = Path(raw_app.strip()).name.lower()
                if exe not in _ALLOWED_ROUTINE_APPS:
                    raise ToolExecutionError(f"App '{raw_app}' is not in the routine allowlist.")
                clean_apps.append(exe)
            clean_urls: list[str] = []
            for raw_url in params.urls:
                u = raw_url.strip()
                if not u.startswith("https://"):
                    raise ToolExecutionError("Routine URLs must start with 'https://'.")
                clean_urls.append(u)
            routines[key] = {
                "apps": clean_apps,
                "urls": clean_urls,
                "enable_focus_mode": params.enable_focus_mode,
            }
            self._save(routines)
            summary = AppRoutineSummary(
                routine_name=key,
                apps=tuple(clean_apps),
                urls=tuple(clean_urls),
                enable_focus_mode=params.enable_focus_mode,
            )
            return ManageAppRoutinesOutput(
                action="save_routine",
                routines=(summary,),
                detail=(
                    f"Saved routine '{key}' ({len(clean_apps)} app(s), {len(clean_urls)} URL(s))."
                ),
            )

        if params.action == "delete_routine":
            if key not in routines:
                raise ToolExecutionError(f"Routine '{key}' not found.")
            del routines[key]
            self._save(routines)
            return ManageAppRoutinesOutput(
                action="delete_routine",
                detail=f"Deleted routine '{key}'.",
            )

        if key not in routines:
            raise ToolExecutionError(f"Routine '{key}' not found.")
        cfg = routines[key]
        launched: list[str] = []
        if not params.dry_run:
            for exe in cfg.get("apps", []):
                resolved = shutil.which(exe)
                if resolved:
                    subprocess.Popen(
                        [resolved],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched.append(exe)
            if cfg.get("enable_focus_mode"):
                self._focus_path.parent.mkdir(parents=True, exist_ok=True)
                self._focus_path.write_text(
                    json.dumps(
                        {
                            "active": True,
                            "session_label": key,
                            "duration_minutes": 25,
                            "started_at_utc": datetime.now(UTC).isoformat(),
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                launched.append("focus_mode")

        summary = AppRoutineSummary(
            routine_name=key,
            apps=tuple(cfg.get("apps", ())),
            urls=tuple(cfg.get("urls", ())),
            enable_focus_mode=bool(cfg.get("enable_focus_mode", False)),
        )
        return ManageAppRoutinesOutput(
            action="run_routine",
            routines=(summary,),
            launched_items=tuple(launched),
            detail=f"Executed routine '{key}' (dry_run={params.dry_run}).",
        )

    async def execute(self, params: ManageAppRoutinesInput) -> ManageAppRoutinesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CompileEndOfDayRecapTool(BaseTool[CompileEndOfDayRecapInput, CompileEndOfDayRecapOutput]):
    def __init__(self, approved_directories: Iterable[Path], data_dir: Path) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._data_dir = data_dir
        self._metadata = ToolMetadata(
            name="compile_end_of_day_recap",
            description=(
                "Compile a strictly local end-of-day recap summarizing recently modified files "
                "in approved directories, completed deadlines, and Focus Mode sessions."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CompileEndOfDayRecapInput]:
        return CompileEndOfDayRecapInput

    @property
    def output_model(self) -> type[CompileEndOfDayRecapOutput]:
        return CompileEndOfDayRecapOutput

    def _run_sync(self, params: CompileEndOfDayRecapInput) -> CompileEndOfDayRecapOutput:
        now = datetime.now(UTC)
        cutoff_ts = (now - timedelta(hours=params.hours_lookback)).timestamp()
        modified: list[tuple[float, str]] = []

        for root in self._approved_dirs:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_SCAN_DIRS]
                for fname in filenames:
                    fp = Path(dirpath) / fname
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff_ts:
                        modified.append((st.st_mtime, str(fp)))

        modified.sort(key=lambda pair: -pair[0])
        top_files = tuple(path for _, path in modified[: params.max_files])

        completed_titles: list[str] = []
        dl_file = self._data_dir / "study" / "deadlines.json"
        if dl_file.exists():
            try:
                raw_dl = json.loads(dl_file.read_text(encoding="utf-8"))
                completed_titles = [
                    str(d.get("title", ""))
                    for d in raw_dl.get("deadlines", [])
                    if d.get("completed")
                ]
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        focus_done = 0
        focus_file = self._data_dir / "productivity" / "focus_state.json"
        if focus_file.exists():
            try:
                f_data = json.loads(focus_file.read_text(encoding="utf-8"))
                if f_data.get("completed_date") == now.date().isoformat():
                    focus_done = int(f_data.get("completed_today", 0))
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        recap_dir = self._data_dir / "recaps"
        recap_dir.mkdir(parents=True, exist_ok=True)
        recap_file = recap_dir / f"recap_{now.date().isoformat()}.md"

        lines = [
            f"# Local End-of-Day Recap ({now.date().isoformat()})",
            "",
            f"- **Files Modified (last {params.hours_lookback}h):** {len(modified)}",
            f"- **Completed Deadlines Tracked:** {len(completed_titles)}",
            f"- **Focus Sessions Completed Today:** {focus_done}",
            "",
            "## Recently Worked-On Files",
        ]
        if top_files:
            lines.extend(f"- `{p}`" for p in top_files)
        else:
            lines.append("- No modified files detected in approved directories.")

        rendered = "\n".join(lines) + "\n"
        recap_file.write_text(rendered, encoding="utf-8")

        return CompileEndOfDayRecapOutput(
            recap_markdown_path=str(recap_file),
            modified_files_count=len(modified),
            modified_files=top_files,
            completed_deadlines_count=len(completed_titles),
            focus_sessions_completed=focus_done,
            markdown_recap=rendered,
        )

    async def execute(self, params: CompileEndOfDayRecapInput) -> CompileEndOfDayRecapOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageContextRemindersTool(
    BaseTool[ManageContextRemindersInput, ManageContextRemindersOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._store_path = data_dir / "productivity" / "context_reminders.json"
        self._focus_path = data_dir / "productivity" / "focus_state.json"
        self._metadata = ToolMetadata(
            name="manage_context_reminders",
            description=(
                "Create and evaluate context-triggered reminders (e.g., when an app/process "
                "opens, a window title matches, or Focus Mode activates)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageContextRemindersInput]:
        return ManageContextRemindersInput

    @property
    def output_model(self) -> type[ManageContextRemindersOutput]:
        return ManageContextRemindersOutput

    def _load(self) -> list[ContextReminderRecord]:
        if not self._store_path.exists():
            return []
        raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        return [ContextReminderRecord.model_validate(x) for x in raw.get("reminders", [])]

    def _save(self, records: list[ContextReminderRecord]) -> None:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        self._store_path.write_text(
            json.dumps({"reminders": [r.model_dump() for r in records]}, indent=2),
            encoding="utf-8",
        )

    def _run_sync(self, params: ManageContextRemindersInput) -> ManageContextRemindersOutput:
        records = self._load()

        if params.action == "add":
            if not params.message:
                raise ToolExecutionError("'message' is required for action='add'.")
            if params.trigger_type != "focus_mode_active" and not params.trigger_pattern.strip():
                raise ToolExecutionError(
                    "'trigger_pattern' is required for process/window triggers."
                )
            rec = ContextReminderRecord(
                reminder_id=uuid.uuid4().hex[:10],
                message=params.message.strip(),
                trigger_type=params.trigger_type,
                trigger_pattern=params.trigger_pattern.strip(),
                triggered_count=0,
                active=True,
            )
            records.append(rec)
            self._save(records)
            return ManageContextRemindersOutput(
                action="add",
                total_active=sum(1 for r in records if r.active),
                reminders=(rec,),
                detail=f"Added context reminder '{rec.reminder_id}'.",
            )

        if params.action == "dismiss":
            if not params.reminder_id:
                raise ToolExecutionError("'reminder_id' is required for action='dismiss'.")
            found = False
            for idx, r in enumerate(records):
                if r.reminder_id == params.reminder_id:
                    records[idx] = r.model_copy(update={"active": False})
                    found = True
                    break
            if not found:
                raise ToolExecutionError(f"Reminder '{params.reminder_id}' not found.")
            self._save(records)
            return ManageContextRemindersOutput(
                action="dismiss",
                total_active=sum(1 for r in records if r.active),
                detail=f"Dismissed context reminder '{params.reminder_id}'.",
            )

        if params.action == "list":
            active_list = tuple(r for r in records if r.active)
            return ManageContextRemindersOutput(
                action="list",
                total_active=len(active_list),
                reminders=active_list,
                detail=f"{len(active_list)} active context reminder(s).",
            )

        if params.observed_processes is not None:
            procs = {p.strip().lower() for p in params.observed_processes if p.strip()}
        else:
            procs = {
                str(p.info.get("name") or "").lower()
                for p in psutil.process_iter(["name"])
                if p.info.get("name")
            }

        titles = [t.strip().lower() for t in (params.observed_window_titles or ()) if t.strip()]
        focus_active = False
        if self._focus_path.exists():
            try:
                focus_active = bool(
                    json.loads(self._focus_path.read_text(encoding="utf-8")).get("active")
                )
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        matched: list[ContextReminderRecord] = []
        changed = False
        for idx, r in enumerate(records):
            if not r.active:
                continue
            pat = r.trigger_pattern.lower()
            hit = False
            if r.trigger_type == "process_running" and pat:
                hit = any(pat in proc for proc in procs)
            elif r.trigger_type == "window_title_contains" and pat:
                hit = any(pat in title for title in titles)
            elif r.trigger_type == "focus_mode_active":
                hit = focus_active

            if hit:
                updated = r.model_copy(
                    update={"triggered_count": r.triggered_count + 1, "active": False}
                )
                records[idx] = updated
                matched.append(updated)
                changed = True

        if changed:
            self._save(records)

        return ManageContextRemindersOutput(
            action="evaluate_context",
            total_active=sum(1 for r in records if r.active),
            reminders=tuple(r for r in records if r.active),
            matched_reminders=tuple(matched),
            detail=f"Triggered {len(matched)} context reminder(s).",
        )

    async def execute(self, params: ManageContextRemindersInput) -> ManageContextRemindersOutput:
        return await asyncio.to_thread(self._run_sync, params)


class EvaluateQuietModeStateTool(
    BaseTool[EvaluateQuietModeStateInput, EvaluateQuietModeStateOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._focus_path = data_dir / "productivity" / "focus_state.json"
        self._metadata = ToolMetadata(
            name="evaluate_quiet_mode_state",
            description=(
                "Evaluate whether non-urgent notifications should be silenced due to Focus Mode, "
                "full-screen presentations, media playback, or active calls."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[EvaluateQuietModeStateInput]:
        return EvaluateQuietModeStateInput

    @property
    def output_model(self) -> type[EvaluateQuietModeStateOutput]:
        return EvaluateQuietModeStateOutput

    def _run_sync(self, params: EvaluateQuietModeStateInput) -> EvaluateQuietModeStateOutput:
        activities: list[str] = []
        focus_active = False
        if self._focus_path.exists():
            try:
                focus_active = bool(
                    json.loads(self._focus_path.read_text(encoding="utf-8")).get("active")
                )
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)
        if focus_active:
            activities.append("focus_mode_active")

        if params.fullscreen_active:
            activities.append("fullscreen_presentation_or_video")

        if params.observed_processes is not None:
            procs = {p.strip().lower() for p in params.observed_processes if p.strip()}
        else:
            procs = {
                str(p.info.get("name") or "").lower()
                for p in psutil.process_iter(["name"])
                if p.info.get("name")
            }

        for call_proc in sorted(procs & _CALL_PROCESS_NAMES):
            activities.append(f"process:{call_proc}")

        for title in params.observed_window_titles or ():
            t_low = title.strip().lower()
            for kw in _QUIET_TITLE_KEYWORDS:
                if kw in t_low:
                    activities.append(f"window:{kw}")
                    break

        silence = bool(activities)
        reason = (
            f"Quiet mode recommended ({', '.join(activities)})."
            if silence
            else "No active call, fullscreen session, or Focus Mode detected."
        )
        return EvaluateQuietModeStateOutput(
            should_silence_non_urgent=silence,
            focus_mode_active=focus_active,
            detected_activities=tuple(activities),
            reason=reason,
        )

    async def execute(self, params: EvaluateQuietModeStateInput) -> EvaluateQuietModeStateOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_productivity_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
) -> tuple[Tool, ...]:
    """Create Section 7 productivity, scheduling & workflow tools (Items 61-70)."""
    return (
        CompileDailyBriefingTool(data_dir),
        ManageFocusModeTool(data_dir),
        TrackScreenTimeWellnessTool(data_dir),
        ManageClipboardHistoryTool(data_dir),
        ManageAppRoutinesTool(data_dir),
        CompileEndOfDayRecapTool(approved_directories, data_dir),
        ManageContextRemindersTool(data_dir),
        EvaluateQuietModeStateTool(data_dir),
    )
