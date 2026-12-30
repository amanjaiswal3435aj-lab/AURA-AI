"""Task interpretation, decomposition, and validated planning for AURA's agent."""

import json
import logging
import re
import sys
from collections.abc import Sequence
from enum import StrEnum
from typing import Any
from urllib.parse import quote_plus, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aura.agent.exceptions import ExecutionLimitExceededError, PlanningError
from aura.agent.policy import ExecutionLimits
from aura.ai.contracts import (
    GenerationParameters,
    Message,
    MessageRole,
    StructuredGenerationRequest,
)
from aura.ai.exceptions import AIProviderError
from aura.ai.manager import AIProviderManager
from aura.tools.contracts import ToolSpec
from aura.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

_SEARCH_TRIGGERS = (
    "find",
    "search",
    "locate",
    "look for",
    "lookup",
    "check",
    "read",
    "open",
    "list",
    "show",
)
_SUMMARY_TRIGGERS = (
    "summarize",
    "summary",
    "key concepts",
    "important concepts",
    "overview",
    "recap",
    "highlights",
    "explain",
)
_STOP_WORDS = frozenset(
    {
        "find",
        "search",
        "locate",
        "look",
        "for",
        "my",
        "the",
        "a",
        "an",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "me",
        "please",
        "can",
        "you",
        "summarize",
        "summary",
        "important",
        "concepts",
        "key",
        "points",
        "overview",
        "recap",
        "about",
        "from",
        "files",
        "file",
        "documents",
        "document",
        "notes",
        "note",
        "read",
        "show",
        "get",
        "give",
    }
)
_WORD_RE = re.compile(r"[A-Za-z0-9_.-]+")


class AgentTaskKind(StrEnum):
    """High-level interpreted category of an agent request."""

    RETRIEVE_AND_SUMMARIZE = "retrieve_and_summarize"
    INFORMATION_RETRIEVAL = "information_retrieval"
    TOOL_ACTION = "tool_action"
    DIRECT_RESPONSE = "direct_response"


class PlanStepKind(StrEnum):
    """Supported execution step types inside an ExecutionPlan."""

    TOOL_CALL = "tool_call"
    SYNTHESIZE = "synthesize"


class TaskGoal(BaseModel):
    """Immutable interpreted goal produced from a user request."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    raw_request: str = Field(min_length=1, max_length=4000)
    objective: str = Field(min_length=1, max_length=500)
    task_kind: AgentTaskKind
    requires_tools: bool = False
    search_query: str | None = Field(default=None, max_length=200)
    needs_summarization: bool = False
    requested_tool_name: str | None = Field(default=None, max_length=64)


class PlanStep(BaseModel):
    """One deterministic step in an agent ExecutionPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    step_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=3, max_length=300)
    kind: PlanStepKind
    tool_name: str | None = Field(default=None, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    expand_from_step: str | None = Field(default=None, max_length=64)
    expand_list_field: str | None = Field(default=None, max_length=64)
    expand_item_key: str | None = Field(default=None, max_length=64)
    expand_target_argument: str | None = Field(default=None, max_length=64)
    max_expanded_calls: int = Field(default=3, ge=1, le=10)
    required: bool = True

    @model_validator(mode="after")
    def validate_step_shape(self) -> PlanStep:
        """Ensure tool calls specify a tool_name and expansion fields are complete."""
        if self.kind is PlanStepKind.TOOL_CALL and not self.tool_name:
            raise ValueError("TOOL_CALL steps must specify tool_name.")
        if self.kind is PlanStepKind.SYNTHESIZE and self.tool_name is not None:
            raise ValueError("SYNTHESIZE steps must not specify tool_name.")

        expansion_fields = (
            self.expand_from_step,
            self.expand_list_field,
            self.expand_target_argument,
        )
        if any(expansion_fields) and not all(expansion_fields):
            raise ValueError(
                "Dynamic step expansion requires expand_from_step, "
                "expand_list_field, and expand_target_argument."
            )
        return self


class ExecutionPlan(BaseModel):
    """Validated ordered plan of steps for one agent task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: TaskGoal
    steps: tuple[PlanStep, ...] = Field(min_length=1)
    notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_step_graph(self) -> ExecutionPlan:
        """Reject duplicate step IDs and forward/unknown dependencies."""
        seen: set[str] = set()
        for step in self.steps:
            if step.step_id in seen:
                raise ValueError(f"Duplicate step_id '{step.step_id}' in ExecutionPlan.")
            for dep in step.depends_on:
                if dep not in seen:
                    raise ValueError(
                        f"Step '{step.step_id}' depends on unknown or later step '{dep}'."
                    )
            if step.expand_from_step is not None and step.expand_from_step not in seen:
                raise ValueError(
                    f"Step '{step.step_id}' expands from unknown or later step "
                    f"'{step.expand_from_step}'."
                )
            seen.add(step.step_id)
        return self


class _ProposedStep(BaseModel):
    """Strict schema used when asking an LLM to propose tool steps."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=3, max_length=300)
    kind: PlanStepKind
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)


class _StructuredPlanProposal(BaseModel):
    """Structured LLM plan proposal validated before execution."""

    model_config = ConfigDict(extra="forbid")

    steps: list[_ProposedStep] = Field(min_length=1, max_length=10)


_BATTERY_KEYWORDS: tuple[str, ...] = (
    "battery",
    "charging",
    "charge level",
    "charge percentage",
    "ac power",
    "power plugged",
    "plugged in",
)

_SYSTEM_INFO_KEYWORDS: tuple[str, ...] = (
    "system info",
    "system information",
    "os version",
    "windows version",
    "uptime",
    "hostname",
    "machine info",
)

_RESOURCE_KEYWORDS: tuple[str, ...] = (
    "cpu usage",
    "ram usage",
    "memory usage",
    "swap usage",
    "resource usage",
)

_DISK_KEYWORDS: tuple[str, ...] = (
    "disk space",
    "disk usage",
    "free space",
    "storage space",
    "drive space",
)

_NETWORK_KEYWORDS: tuple[str, ...] = (
    "network status",
    "network adapter",
    "ip address",
    "wifi status",
    "wi-fi status",
)

_PROCESS_KEYWORDS: tuple[str, ...] = (
    "running processes",
    "process list",
    "active processes",
)

_WINDOW_KEYWORDS: tuple[str, ...] = (
    "list windows",
    "open windows",
    "active windows",
    "show windows",
)

_INSTALLED_APPS_KEYWORDS: tuple[str, ...] = (
    "installed apps",
    "installed applications",
    "discover apps",
)

_BROWSER_TABS_KEYWORDS: tuple[str, ...] = (
    "list browser tabs",
    "open browser tabs",
    "show browser tabs",
)

_KNOWLEDGE_STATUS_KEYWORDS: tuple[str, ...] = (
    "knowledge status",
    "knowledge base status",
    "index status",
)

_KNOWLEDGE_LIST_KEYWORDS: tuple[str, ...] = (
    "list indexed documents",
    "list knowledge documents",
    "indexed documents",
)

_KNOWLEDGE_ASK_KEYWORDS: tuple[str, ...] = (
    "ask knowledge",
    "ask my knowledge",
    "from my knowledge base",
)

_KNOWLEDGE_SEARCH_KEYWORDS: tuple[str, ...] = (
    "search knowledge",
    "search my knowledge",
    "knowledge base",
)

_PROACTIVE_TASKS_KEYWORDS: tuple[str, ...] = (
    "list reminders",
    "my reminders",
    "upcoming reminders",
    "scheduled tasks",
    "scheduler status",
    "proactive tasks",
)

_PROACTIVE_NOTIFICATIONS_KEYWORDS: tuple[str, ...] = (
    "list notifications",
    "my notifications",
    "unread notifications",
    "proactive notifications",
)

_DETERMINISTIC_TOOL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("get_battery_status", _BATTERY_KEYWORDS),
    ("get_system_info", _SYSTEM_INFO_KEYWORDS),
    ("get_resource_usage", _RESOURCE_KEYWORDS),
    ("get_disk_usage", _DISK_KEYWORDS),
    ("get_network_status", _NETWORK_KEYWORDS),
    ("list_running_processes", _PROCESS_KEYWORDS),
    ("list_windows", _WINDOW_KEYWORDS),
    ("discover_installed_apps", _INSTALLED_APPS_KEYWORDS),
    ("browser_list_tabs", _BROWSER_TABS_KEYWORDS),
    ("knowledge_status", _KNOWLEDGE_STATUS_KEYWORDS),
    ("knowledge_list_documents", _KNOWLEDGE_LIST_KEYWORDS),
    ("knowledge_ask", _KNOWLEDGE_ASK_KEYWORDS),
    ("knowledge_search", _KNOWLEDGE_SEARCH_KEYWORDS),
    ("proactive_list_tasks", _PROACTIVE_TASKS_KEYWORDS),
    ("proactive_list_notifications", _PROACTIVE_NOTIFICATIONS_KEYWORDS),
)


_KNOWN_WEBSITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "chatgpt": "https://chatgpt.com",
    "reddit": "https://www.reddit.com",
    "wikipedia": "https://www.wikipedia.org",
    "stackoverflow": "https://stackoverflow.com",
    "linkedin": "https://www.linkedin.com",
    "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com",
    "whatsapp": "https://web.whatsapp.com",
    "amazon": "https://www.amazon.com",
}

_WEBSITE_OPEN_VERBS_RE = re.compile(
    r"\b(?:open|launch|visit|go\s+to|navigate\s+to|browse\s+to|load)\b",
    re.IGNORECASE,
)
_EXPLICIT_URL_RE = re.compile(r"(https?://[^\s\x22'<>]+)", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r"\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\."
    r"(?:com|org|net|io|dev|ai|edu|gov|in|app))\b",
    re.IGNORECASE,
)
_FILE_EXT_RE = re.compile(
    r"\.(?:py|md|txt|json|pdf|docx|xlsx|csv|log|yml|yaml|toml)\b",
    re.IGNORECASE,
)


_SITE_SEARCH_QUERY_RE = re.compile(
    r"\b(?:search(?:\s+for)?|look\s+up|find)\s+(.+)$",
    re.IGNORECASE,
)
_TRAILING_BROWSER_CLAUSE_RE = re.compile(
    r"\s+\b(?:in|on|with|using)\s+(?:chrome|edge|msedge|playwright|headless)\b.*$",
    re.IGNORECASE,
)
_SITE_SEARCH_URL_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("youtube.com", "https://www.youtube.com/results?search_query={q}"),
    ("google.com", "https://www.google.com/search?q={q}"),
    ("github.com", "https://github.com/search?q={q}"),
    ("wikipedia.org", "https://en.wikipedia.org/w/index.php?search={q}"),
    ("reddit.com", "https://www.reddit.com/search/?q={q}"),
    ("amazon.in", "https://www.amazon.in/s?k={q}"),
    ("amazon.com", "https://www.amazon.com/s?k={q}"),
)


def _apply_site_search_query(url: str, text: str) -> str:
    """Upgrade a known website root URL to its search results URL when requested."""
    match = _SITE_SEARCH_QUERY_RE.search(text)
    if not match:
        return url
    query = _TRAILING_BROWSER_CLAUSE_RE.sub("", match.group(1)).strip(" \t\r\n.,;!?\"'")
    if not query:
        return url
    parsed_host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    for host, template in _SITE_SEARCH_URL_TEMPLATES:
        if parsed_host == host or parsed_host.endswith(f".{host}"):
            return template.format(q=quote_plus(query))
    return url


def _resolve_default_desktop_browser_exe() -> str:
    """Return the user's preferred Windows desktop browser executable name."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            ) as key:
                prog_id, _ = winreg.QueryValueEx(key, "ProgId")
            prog_lower = str(prog_id).lower()
            if "edge" in prog_lower:
                return "msedge.exe"
            if "chrome" in prog_lower:
                return "chrome.exe"
        except OSError as exc:
            logger.debug("Default browser registry lookup failed: %s", exc)
    return "chrome.exe"


def _extract_website_open_target(text: str) -> tuple[str, str, str | None] | None:
    """Resolve website-open prompts into (tool_name, https_url, optional_browser_exe)."""
    if not _WEBSITE_OPEN_VERBS_RE.search(text) or _FILE_EXT_RE.search(text):
        return None

    lowered = text.lower()
    url: str | None = None

    url_match = _EXPLICIT_URL_RE.search(text)
    if url_match:
        url = url_match.group(1).rstrip(".,;!?")
    else:
        domain_match = _BARE_DOMAIN_RE.search(lowered)
        if domain_match:
            url = f"https://{domain_match.group(1)}"
        else:
            for site_key, site_url in _KNOWN_WEBSITES.items():
                if re.search(rf"\b{re.escape(site_key)}\b", lowered):
                    url = site_url
                    break

    if url is None:
        return None

    url = _apply_site_search_query(url, text)

    if re.search(r"\b(?:in|on|with|using)\s+(?:playwright|headless)\b", lowered):
        return ("browser_open_tab", url, None)
    if re.search(r"\b(?:in|on|with|using)\s+chrome\b", lowered):
        return ("launch_application", url, "chrome.exe")
    if re.search(r"\b(?:in|on|with|using)\s+(?:edge|msedge)\b", lowered):
        return ("launch_application", url, "msedge.exe")
    return ("launch_application", url, _resolve_default_desktop_browser_exe())


def _is_direct_website_open(goal: TaskGoal) -> bool:
    """Return True when the goal is a deterministic website-open action."""
    if goal.requested_tool_name not in {"browser_open_tab", "launch_application"}:
        return False
    return _extract_website_open_target(goal.raw_request) is not None


def _infer_system_tool_name(lowered: str, tool_names: set[str]) -> str | None:
    """Infer a high-frequency read-only tool from natural-language user queries."""
    for tool_name, keywords in _DETERMINISTIC_TOOL_RULES:
        if tool_name in tool_names and any(kw in lowered for kw in keywords):
            return tool_name
    return None


_CHAINED_MULTI_STEP_RE = re.compile(
    r"\b(?:and\s+then|then|after\s+that)\b|;",
    re.IGNORECASE,
)
_PERCENT_NUMBER_RE = re.compile(r"\b(100|[1-9]?\d)\s*%?")
_APP_LAUNCH_PREFIX_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start|run)\s+(.+?)(?:\s+app(?:lication)?)?[.!?]*$",
    re.IGNORECASE,
)
_REFLEX_APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "vs code": "code.exe",
    "vscode": "code.exe",
    "visual studio code": "code.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "msedge": "msedge.exe",
    "firefox": "firefox.exe",
    "mozilla firefox": "firefox.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
}
_POWER_PLAN_ALIASES: tuple[tuple[str, str], ...] = (
    ("high performance", "High Performance"),
    ("power saver", "Power Saver"),
    ("balanced", "Balanced"),
    ("ultimate performance", "Ultimate Performance"),
)


def _extract_reflex_tool_call(
    raw_request: str,
    tool_names: set[str],
) -> tuple[str, dict[str, Any]] | None:
    """Resolve high-frequency single-step OS/media/app/git commands with zero LLM calls."""
    cleaned = raw_request.strip()
    if not cleaned or _CHAINED_MULTI_STEP_RE.search(cleaned):
        return None
    lowered = cleaned.lower()

    if " and " in lowered and not _extract_website_open_target(cleaned):
        return None

    # 1. Master audio volume / mute
    if "set_system_volume" in tool_names:
        if re.search(r"\bunmute\b", lowered):
            return ("set_system_volume", {"muted": False})
        if re.search(r"\bmute\b", lowered) and "unmute" not in lowered:
            return ("set_system_volume", {"muted": True})
        if re.search(
            r"\b(?:set|change|adjust|put|make|turn)\b.*\bvolume\b|^volume\s+\d+",
            lowered,
        ):
            m = _PERCENT_NUMBER_RE.search(lowered)
            if m:
                return ("set_system_volume", {"volume_percent": int(m.group(1))})

    if "get_system_volume" in tool_names and re.search(
        r"\b(?:check|get|show|what(?:'s|\s+is)|current)\b.*\bvolume\b|\bvolume\s+level\b",
        lowered,
    ):
        return ("get_system_volume", {})

    # 2. Screen brightness
    if "set_screen_brightness" in tool_names and re.search(
        r"\b(?:set|change|adjust|dim|brighten|make|put)\b.*\bbrightness\b"
        r"|^brightness\s+\d+",
        lowered,
    ):
        m = _PERCENT_NUMBER_RE.search(lowered)
        if m:
            return ("set_screen_brightness", {"brightness_percent": int(m.group(1))})

    if "get_screen_brightness" in tool_names and re.search(
        r"\b(?:check|get|show|what(?:'s|\s+is)|current)\b.*\bbrightness\b"
        r"|\bbrightness\s+level\b",
        lowered,
    ):
        return ("get_screen_brightness", {})

    # 3. Night Light
    if "night light" in lowered or "nightlight" in lowered:
        if "set_night_light" in tool_names:
            m = _PERCENT_NUMBER_RE.search(lowered)
            if re.search(r"\b(?:turn\s+on|enable|activate|switch\s+on)\b", lowered):
                args: dict[str, Any] = {"enabled": True}
                if m:
                    args["strength_percent"] = int(m.group(1))
                return ("set_night_light", args)
            if re.search(r"\b(?:turn\s+off|disable|deactivate|switch\s+off)\b", lowered):
                return ("set_night_light", {"enabled": False})
            if m and re.search(r"\b(?:set|strength|warmth)\b", lowered):
                return ("set_night_light", {"strength_percent": int(m.group(1))})
        if "get_night_light_status" in tool_names and re.search(
            r"\b(?:status|check|is|show|get)\b",
            lowered,
        ):
            return ("get_night_light_status", {})

    # 4. Media playback & relative volume keys
    if "control_media_playback" in tool_names:
        if re.search(
            r"\b(?:play\s*/?\s*pause|pause\s+(?:music|media|song|video|playback)|"
            r"resume\s+(?:music|media|song|playback))\b",
            lowered,
        ):
            return ("control_media_playback", {"action": "play_pause"})
        if re.search(r"\b(?:next|skip)\s+(?:track|song|music)\b", lowered):
            return ("control_media_playback", {"action": "next_track"})
        if re.search(r"\b(?:prev|previous)\s+(?:track|song|music)\b", lowered):
            return ("control_media_playback", {"action": "previous_track"})
        if re.search(r"\bstop\s+(?:music|media|playback)\b", lowered):
            return ("control_media_playback", {"action": "stop"})
        if re.search(
            r"\b(?:volume\s+up|turn\s+(?:the\s+)?volume\s+up|increase\s+volume|louder)\b",
            lowered,
        ):
            return ("control_media_playback", {"action": "volume_up"})
        if re.search(
            r"\b(?:volume\s+down|turn\s+(?:the\s+)?volume\s+down|"
            r"decrease\s+volume|lower\s+volume)\b",
            lowered,
        ):
            return ("control_media_playback", {"action": "volume_down"})

    # 5. Power plans & power actions (still strictly policy/approval gated by ToolExecutor)
    if "list_power_plans" in tool_names and re.search(
        r"\b(?:list|show|check|current|what(?:'s|\s+is))\b.*\bpower\s+plans?\b",
        lowered,
    ):
        return ("list_power_plans", {})

    if "set_power_plan" in tool_names and "power plan" in lowered:
        for key, canonical in _POWER_PLAN_ALIASES:
            if key in lowered:
                return ("set_power_plan", {"plan": canonical})

    if "system_power_action" in tool_names:
        if re.search(r"\block\s+(?:screen|pc|computer|workstation|windows)\b", lowered):
            return ("system_power_action", {"action": "lock"})
        if re.search(
            r"\b(?:sleep\s+(?:pc|computer)|put\s+(?:pc|computer)\s+to\s+sleep)\b",
            lowered,
        ):
            return ("system_power_action", {"action": "sleep"})
        if re.search(r"\bhibernate\s+(?:pc|computer|windows)\b", lowered):
            return ("system_power_action", {"action": "hibernate"})
        if re.search(r"\bcancel\s+shutdown\b", lowered):
            return ("system_power_action", {"action": "cancel_shutdown"})

    # 6. Wireless radios & audio devices
    if "set_wireless_radio" in tool_names:
        turn_on = bool(re.search(r"\b(?:turn\s+on|enable|switch\s+on)\b", lowered))
        turn_off = bool(re.search(r"\b(?:turn\s+off|disable|switch\s+off)\b", lowered))
        if turn_on != turn_off:
            if re.search(r"\b(?:wi-?fi)\b", lowered):
                return ("set_wireless_radio", {"radio": "wifi", "enabled": turn_on})
            if re.search(r"\bbluetooth\b", lowered):
                return ("set_wireless_radio", {"radio": "bluetooth", "enabled": turn_on})
            if re.search(r"\bairplane\s+mode\b", lowered):
                return ("set_wireless_radio", {"radio": "airplane_mode", "enabled": turn_on})

    if "list_wireless_status" in tool_names and re.search(
        r"\b(?:wireless|bluetooth|airplane\s+mode)\s+status\b|"
        r"\bcheck\s+(?:wireless|bluetooth|airplane\s+mode)\b",
        lowered,
    ):
        return ("list_wireless_status", {})

    if "list_audio_devices" in tool_names and re.search(
        r"\b(?:list|show)\s+(?:audio\s+devices|speakers|microphones|audio\s+outputs|"
        r"audio\s+inputs)\b",
        lowered,
    ):
        direction = "all"
        if "microphone" in lowered or "input" in lowered:
            direction = "input"
        elif "speaker" in lowered or "output" in lowered:
            direction = "output"
        return ("list_audio_devices", {"direction": direction})

    if "find_unresponsive_processes" in tool_names and re.search(
        r"\b(?:unresponsive|frozen|hung)\s+(?:apps?|applications?|processes?|programs?)\b",
        lowered,
    ):
        return ("find_unresponsive_processes", {})

    # 7. Quick Git inspection
    if "git_inspect_repo" in tool_names and re.search(
        r"^(?:check\s+|show\s+)?git\s+(?:status|diff|log)\b|\binspect\s+git\s+repo\b",
        lowered,
    ):
        diff_mode = "full" if "diff" in lowered else "stat"
        return ("git_inspect_repo", {"diff_mode": diff_mode})

    # 8. Common single-app launch (only when NOT a website target)
    if "launch_application" in tool_names and _extract_website_open_target(cleaned) is None:
        m = _APP_LAUNCH_PREFIX_RE.match(cleaned)
        if m:
            candidate = re.sub(r"\s+", " ", m.group(1).strip().lower())
            exe = _REFLEX_APP_ALIASES.get(candidate)
            if exe is not None:
                return ("launch_application", {"app_name": exe})

    return None


_COMPOUND_INTENT_RE = re.compile(
    r"(?:"
    r";\s*\S"
    r"|\b(?:and\s+(?:also|then)|as\s+well\s+as|after\s+that|followed\s+by)\b"
    r"|,\s*(?:also|then|and\s+(?:search|find|check|list|open|close|compare|summarize|read|write|create|save|send|inspect|get|run|start|set|turn|play|pause|delete|remove|move|rename))\b"
    r"|\band\s+(?:search\s+(?:local\s+)?memory|compare|summarize|delete|remove|move|rename|create|write|save|send|inspect|check|list|close|read|run|turn\s+(?:on|off)|set\s+)\b"
    r")",
    re.I,
)


def _has_compound_intent_clause(text: str) -> bool:
    """Return True when a prompt joins multiple distinct actions that should enter ReAct."""
    return bool(_COMPOUND_INTENT_RE.search(text or ""))


def _is_deterministic_fast_path(
    goal: TaskGoal,
    specs: Sequence[ToolSpec] = (),
) -> bool:
    """Return True when the goal resolves unambiguously to a zero-LLM deterministic tool call."""
    if _has_compound_intent_clause(goal.raw_request):
        return False
    if _is_direct_website_open(goal):
        return True
    if goal.task_kind is not AgentTaskKind.TOOL_ACTION or not goal.requested_tool_name:
        return False
    tool_names = {s.name for s in specs} if specs else {goal.requested_tool_name}
    if goal.requested_tool_name not in tool_names:
        return False
    if _extract_reflex_tool_call(goal.raw_request, tool_names) is not None:
        return True
    if _infer_system_tool_name(goal.raw_request.lower(), tool_names) == goal.requested_tool_name:
        return True
    return False


class TaskInterpreter:
    """Interpret a natural-language request into an immutable TaskGoal."""

    def interpret(
        self,
        user_request: str,
        *,
        available_tools: Sequence[ToolSpec] = (),
    ) -> TaskGoal:
        """Analyze user text and available tool names into a structured TaskGoal."""
        cleaned = user_request.strip()
        if not cleaned:
            raise PlanningError("User request must not be empty.")

        lowered = cleaned.lower()
        tool_names = {spec.name for spec in available_tools}

        explicit_tool = next(
            (
                name
                for name in sorted(tool_names)
                if re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", lowered)
            ),
            None,
        )
        inferred_tool = _infer_system_tool_name(lowered, tool_names)
        website_target = _extract_website_open_target(cleaned)
        website_tool: str | None = None
        if website_target is not None:
            if website_target[0] in tool_names:
                website_tool = website_target[0]
            elif "browser_open_tab" in tool_names:
                website_tool = "browser_open_tab"
        reflex_match = _extract_reflex_tool_call(cleaned, tool_names)
        reflex_tool = reflex_match[0] if reflex_match is not None else None
        matched_tool = explicit_tool or inferred_tool or website_tool or reflex_tool
        wants_search = any(trigger in lowered for trigger in _SEARCH_TRIGGERS)
        wants_summary = any(trigger in lowered for trigger in _SUMMARY_TRIGGERS)
        query = self._extract_search_query(cleaned)

        if matched_tool is not None:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.TOOL_ACTION,
                requires_tools=True,
                search_query=query,
                needs_summarization=wants_summary,
                requested_tool_name=matched_tool,
            )

        if wants_search and wants_summary:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.RETRIEVE_AND_SUMMARIZE,
                requires_tools=True,
                search_query=query,
                needs_summarization=True,
            )

        if wants_search:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.INFORMATION_RETRIEVAL,
                requires_tools=True,
                search_query=query,
                needs_summarization=False,
            )

        return TaskGoal(
            raw_request=cleaned,
            objective=cleaned,
            task_kind=AgentTaskKind.DIRECT_RESPONSE,
            requires_tools=False,
            search_query=query,
            needs_summarization=wants_summary,
        )

    @staticmethod
    def _extract_search_query(text: str) -> str | None:
        positive_text = re.sub(
            r"^\s*(?:do\s+not|don't|without|never|avoid)\b[^,.;!?]*[,.;!?]\s*",
            "",
            text,
            flags=re.IGNORECASE,
        )
        positive_text = re.sub(
            r"(?:[.!?;]\s*|\s+)(?:do\s+not|don't|without|never|avoid)\b[^.;!?]*",
            " ",
            positive_text,
            flags=re.IGNORECASE,
        ).strip()
        source = positive_text if positive_text else text

        quoted = re.findall(
            r'"([^"\n]+)"|(?<!\w)\'((?:[^\'\n]|(?<=\w)\'(?=\w))+)\'(?!\w)',
            source,
        )
        for pair in quoted:
            candidate = (pair[0] or pair[1]).strip()
            if candidate:
                return candidate[:200].strip()

        tokens: list[str] = []
        for raw_token in _WORD_RE.findall(source):
            cleaned_token = raw_token.strip(".-_")
            if len(cleaned_token) >= 2 and cleaned_token.lower() not in _STOP_WORDS:
                tokens.append(cleaned_token)
        if not tokens:
            return None
        return " ".join(tokens[:4])[:200].strip()


class PlanningEngine:
    """Decompose an interpreted TaskGoal into a validated, bounded ExecutionPlan."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        ai_manager: AIProviderManager | None = None,
        limits: ExecutionLimits | None = None,
    ) -> None:
        self._registry = registry
        self._ai_manager = ai_manager
        self._limits = limits or ExecutionLimits()

    def validate_plan(self, plan: ExecutionPlan) -> ExecutionPlan:
        """Enforce step limits and verify every referenced tool is registered."""
        if len(plan.steps) > self._limits.max_steps_per_task:
            raise ExecutionLimitExceededError(
                f"ExecutionPlan has {len(plan.steps)} steps, exceeding "
                f"max_steps_per_task ({self._limits.max_steps_per_task})."
            )
        for step in plan.steps:
            if step.kind is PlanStepKind.TOOL_CALL:
                if not step.tool_name:
                    raise PlanningError(f"Plan step '{step.step_id}' is missing a tool_name.")
                if not self._registry.has(step.tool_name):
                    raise PlanningError(
                        f"Plan step '{step.step_id}' references unregistered tool "
                        f"'{step.tool_name}'."
                    )
        return plan

    async def create_plan(
        self,
        goal: TaskGoal,
        *,
        use_llm: bool = False,
        provider_id: str | None = None,
        model_id: str | None = None,
        specs: tuple[ToolSpec, ...] | None = None,
    ) -> ExecutionPlan:
        """Build a validated ExecutionPlan using deterministic or LLM-structured planning."""
        resolved_specs = specs if specs is not None else self._registry.list_specs()
        if (
            use_llm
            and self._ai_manager is not None
            and resolved_specs
            and not _is_deterministic_fast_path(goal, resolved_specs)
        ):
            llm_plan = await self._try_llm_plan(
                goal,
                resolved_specs,
                provider_id=provider_id,
                model_id=model_id,
            )
            if llm_plan is not None:
                return self.validate_plan(llm_plan)

        plan = self._build_deterministic_plan(goal, resolved_specs)
        return self.validate_plan(plan)

    def _build_deterministic_plan(
        self,
        goal: TaskGoal,
        specs: tuple[ToolSpec, ...],
    ) -> ExecutionPlan:
        spec_by_name = {spec.name: spec for spec in specs}
        steps: list[PlanStep] = []
        notes: list[str] = []

        if goal.requested_tool_name and goal.requested_tool_name in spec_by_name:
            args: dict[str, Any] = {}
            schema_props = spec_by_name[goal.requested_tool_name].input_schema.get(
                "properties",
                {},
            )
            website_target = _extract_website_open_target(goal.raw_request)
            if website_target is not None:
                _w_tool, w_url, w_app = website_target
                if goal.requested_tool_name == "browser_open_tab" and "url" in schema_props:
                    args["url"] = w_url
                elif goal.requested_tool_name == "launch_application" and w_app is not None:
                    args["app_name"] = w_app
                    args["arguments"] = [w_url]
            if not args:
                reflex_match = _extract_reflex_tool_call(
                    goal.raw_request,
                    set(spec_by_name),
                )
                if reflex_match is not None and reflex_match[0] == goal.requested_tool_name:
                    args.update(reflex_match[1])
            if not args and "query" in schema_props:
                args["query"] = goal.search_query or goal.raw_request
            if not args and "question" in schema_props:
                args["question"] = goal.raw_request
            steps.append(
                PlanStep(
                    step_id="step-1",
                    description=f"Invoke registered tool '{goal.requested_tool_name}'.",
                    kind=PlanStepKind.TOOL_CALL,
                    tool_name=goal.requested_tool_name,
                    arguments=args,
                )
            )
            steps.append(
                PlanStep(
                    step_id="step-2",
                    description="Report verified tool results and any gaps.",
                    kind=PlanStepKind.SYNTHESIZE,
                    depends_on=("step-1",),
                )
            )
            return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

        if goal.task_kind in (
            AgentTaskKind.RETRIEVE_AND_SUMMARIZE,
            AgentTaskKind.INFORMATION_RETRIEVAL,
        ):
            has_search = "search_files" in spec_by_name
            has_read = "read_text_file" in spec_by_name

            if has_search:
                query = goal.search_query or goal.raw_request
                steps.append(
                    PlanStep(
                        step_id="step-1",
                        description=f"Search approved directories for '{query}'.",
                        kind=PlanStepKind.TOOL_CALL,
                        tool_name="search_files",
                        arguments={"query": query},
                    )
                )
                if has_read:
                    steps.append(
                        PlanStep(
                            step_id="step-2",
                            description="Read top matching documents from approved directories.",
                            kind=PlanStepKind.TOOL_CALL,
                            tool_name="read_text_file",
                            arguments={},
                            depends_on=("step-1",),
                            expand_from_step="step-1",
                            expand_list_field="matches",
                            expand_item_key="path",
                            expand_target_argument="path",
                            max_expanded_calls=3,
                            required=False,
                        )
                    )
                    synth_deps = ("step-1", "step-2")
                    synth_id = "step-3"
                else:
                    notes.append("No document reader tool is registered.")
                    synth_deps = ("step-1",)
                    synth_id = "step-2"

                summary_desc = (
                    "Summarize key concepts with verified source references and report gaps."
                    if goal.needs_summarization
                    else "Report found documents with verified paths and any gaps."
                )
                steps.append(
                    PlanStep(
                        step_id=synth_id,
                        description=summary_desc,
                        kind=PlanStepKind.SYNTHESIZE,
                        depends_on=synth_deps,
                    )
                )
                return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

            notes.append("No matching retrieval tools are currently registered.")

        steps.append(
            PlanStep(
                step_id="step-1",
                description="Respond directly using verified available context.",
                kind=PlanStepKind.SYNTHESIZE,
            )
        )
        return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

    @staticmethod
    def _is_read_only_request(raw_request: str) -> bool:
        """Return True when the prompt asks only to inspect/read state without mutations."""
        import re

        tokens = set(re.findall(r"[a-z0-9]+", raw_request.lower()))
        read_verbs = {
            "check",
            "get",
            "show",
            "list",
            "what",
            "status",
            "current",
            "inspect",
            "read",
            "find",
            "search",
        }
        action_verbs = {
            "set",
            "change",
            "switch",
            "turn",
            "adjust",
            "mute",
            "unmute",
            "increase",
            "decrease",
            "raise",
            "lower",
            "dim",
            "brighten",
            "open",
            "launch",
            "start",
            "close",
            "kill",
            "terminate",
            "lock",
            "sleep",
            "hibernate",
            "restart",
            "shutdown",
            "cancel",
            "create",
            "write",
            "delete",
            "remove",
            "move",
            "copy",
            "rename",
            "organize",
            "extract",
            "capture",
            "screenshot",
            "send",
            "draft",
            "click",
            "type",
            "press",
            "schedule",
            "pause",
            "resume",
            "approve",
            "run",
            "execute",
            "install",
            "update",
            "modify",
            "toggle",
            "enable",
            "disable",
            "connect",
            "disconnect",
            "snap",
            "tile",
            "save",
            "restore",
            "dictate",
            "macro",
            "commit",
            "stage",
            "unstage",
            "push",
            "pull",
            "stash",
            "reset",
            "lint",
            "test",
            "recycle",
            "trash",
            "cleanup",
            "deduplicate",
            "merge",
            "split",
            "compress",
            "zip",
            "convert",
            "empty",
            "encrypt",
            "decrypt",
            "vault",
            "unlock",
            "protect",
        }
        return bool(tokens & read_verbs) and not bool(tokens & action_verbs)

    @staticmethod
    def _select_relevant_specs(
        goal: TaskGoal,
        specs: tuple[ToolSpec, ...],
        *,
        max_tools: int = 8,
    ) -> tuple[ToolSpec, ...]:
        """Filter large tool registries down to the top-K most relevant schemas for local LLMs."""
        if len(specs) <= max_tools:
            return specs

        import re

        stop_words = {
            "a",
            "an",
            "and",
            "are",
            "at",
            "be",
            "by",
            "can",
            "check",
            "do",
            "for",
            "from",
            "get",
            "have",
            "i",
            "in",
            "is",
            "it",
            "me",
            "my",
            "of",
            "on",
            "or",
            "please",
            "run",
            "show",
            "tell",
            "that",
            "the",
            "this",
            "to",
            "use",
            "what",
            "with",
            "you",
        }
        raw_tokens = {
            tok
            for tok in re.findall(r"[a-z0-9]+", goal.raw_request.lower())
            if len(tok) > 1 and tok not in stop_words
        }

        alias_map: dict[str, set[str]] = {
            "open": {"launch", "application", "window", "browser", "tab"},
            "start": {"launch", "application"},
            "launch": {"launch", "application"},
            "close": {"close", "application", "window", "tab"},
            "kill": {"close", "process", "application"},
            "notepad": {"launch", "application", "window", "close"},
            "chrome": {"launch", "application", "browser"},
            "edge": {"launch", "application", "browser"},
            "vscode": {"launch", "application"},
            "calc": {"launch", "application"},
            "calculator": {"launch", "application"},
            "cpu": {"resource", "usage", "system", "process"},
            "ram": {"resource", "usage", "memory", "system", "process"},
            "memory": {"resource", "usage", "memory", "system"},
            "battery": {"battery", "power", "status"},
            "charge": {"battery", "power"},
            "disk": {"disk", "storage", "usage"},
            "storage": {"disk", "usage"},
            "wifi": {"wireless", "radio", "network", "status"},
            "network": {"network", "status"},
            "internet": {"network", "status", "browser"},
            "file": {"file", "search", "read", "write", "copy", "move", "rename"},
            "files": {"file", "search", "organize", "directory"},
            "folder": {"directory", "organize", "file", "move", "copy"},
            "screenshot": {"screenshot", "capture", "clipboard", "screen", "analyze"},
            "screen": {"brightness", "display", "screen", "window"},
            "clipboard": {"clipboard", "read", "write"},
            "email": {"email", "draft", "send", "search"},
            "mail": {"email", "draft", "send", "search"},
            "calendar": {"calendar", "event", "schedule"},
            "remind": {"proactive", "schedule", "task", "notification"},
            "reminder": {"proactive", "schedule", "task", "notification"},
            "search": {"search", "files", "knowledge", "browser"},
            "web": {"browser", "search", "navigate", "research"},
            "website": {"browser", "navigate", "open", "summarize"},
            "pdf": {
                "convert",
                "extract",
                "knowledge",
                "merge",
                "multimodal",
                "pages",
                "pdf",
                "pdfs",
                "text",
                "transform",
            },
            "image": {"image", "multimodal", "analyze"},
            "zip": {"archive", "create", "extract", "zip"},
            "volume": {"volume", "audio", "system", "mute"},
            "sound": {"volume", "audio", "system", "mute"},
            "audio": {"volume", "audio", "system", "mute"},
            "mute": {"volume", "audio", "system", "mute"},
            "unmute": {"volume", "audio", "system", "mute"},
            "brightness": {"brightness", "display", "screen", "system"},
            "dim": {"brightness", "display", "screen", "system"},
            "power": {"power", "plan", "battery", "system", "action"},
            "plan": {"power", "plan", "system"},
            "plans": {"power", "plan", "system"},
            "lock": {"power", "action", "lock", "system"},
            "sleep": {"power", "action", "sleep", "system"},
            "hibernate": {"power", "action", "hibernate", "system"},
            "restart": {"power", "action", "restart", "system"},
            "shutdown": {"power", "action", "shutdown", "system"},
            "night": {"night", "light", "system"},
            "nightlight": {"night", "light", "system"},
            "warmth": {"night", "light", "strength", "system"},
            "strength": {"night", "light", "strength", "system"},
            "light": {"night", "light", "brightness", "system"},
            "wireless": {"wireless", "radio", "bluetooth", "wifi", "status"},
            "radio": {"wireless", "radio", "bluetooth", "wifi"},
            "airplane": {"wireless", "radio", "status"},
            "bluetooth": {"bluetooth", "wireless", "radio", "device"},
            "headset": {"bluetooth", "audio", "device"},
            "headphones": {"bluetooth", "audio", "device", "default"},
            "earbuds": {"bluetooth", "audio", "device"},
            "buds": {"bluetooth", "audio", "device"},
            "speaker": {"audio", "device", "default", "output"},
            "speakers": {"audio", "device", "default", "output"},
            "mic": {"audio", "device", "default", "input"},
            "microphone": {"audio", "device", "default", "input"},
            "frozen": {"unresponsive", "process", "find", "terminate"},
            "hung": {"unresponsive", "process", "find", "terminate"},
            "unresponsive": {"unresponsive", "process", "find", "terminate"},
            "terminate": {"terminate", "unresponsive", "process"},
            "snap": {"snap", "window", "tile", "preset"},
            "tile": {"snap", "window", "tile", "preset"},
            "layout": {"layout", "layouts", "window", "save", "restore", "list"},
            "layouts": {"layout", "layouts", "window", "save", "restore", "list"},
            "workspace": {"layout", "layouts", "window", "save", "restore"},
            "type": {"type", "focused", "field", "text", "macro"},
            "dictate": {"type", "focused", "field", "text"},
            "typing": {"type", "focused", "field", "text"},
            "macro": {"macro", "verified", "ui", "shortcut", "click", "type"},
            "hotkey": {"shortcut", "keyboard", "macro"},
            "shortcut": {"shortcut", "keyboard", "macro"},
            "git": {"git", "repo", "inspect", "workflow", "destructive", "branch", "commit"},
            "repo": {"git", "repo", "inspect", "status", "diff"},
            "repository": {"git", "repo", "inspect", "status", "diff"},
            "diff": {"git", "repo", "inspect", "diff"},
            "branch": {"git", "repo", "workflow", "destructive", "branch"},
            "commit": {"git", "workflow", "commit", "repo"},
            "stage": {"git", "workflow", "stage"},
            "push": {"git", "workflow", "destructive", "push"},
            "pull": {"git", "workflow", "pull"},
            "stash": {"git", "workflow", "stash"},
            "pytest": {"pytest", "tests", "lint", "run", "command"},
            "tests": {"pytest", "tests", "lint", "run"},
            "test": {"pytest", "tests", "lint", "run"},
            "ruff": {"ruff", "lint", "tests", "run", "command"},
            "lint": {"ruff", "lint", "tests", "run"},
            "command": {"command", "validated", "run"},
            "terminal": {"command", "validated", "run"},
            "shell": {"command", "validated", "run"},
            "batch": {"batch", "rename", "preview", "apply"},
            "rename": {"rename", "batch", "preview", "apply", "path"},
            "duplicate": {"duplicate", "duplicates", "scan", "large", "files"},
            "duplicates": {"duplicate", "duplicates", "scan", "large", "files"},
            "large": {"large", "duplicate", "scan", "files"},
            "cleanup": {"duplicate", "large", "scan", "recycle", "delete", "files"},
            "recycle": {"recycle", "bin", "move", "delete"},
            "trash": {"recycle", "bin", "move", "delete"},
            "delete": {"delete", "permanently", "recycle", "bin", "path"},
            "merge": {"merge", "pdfs", "pdf"},
            "split": {"transform", "pdf", "pages", "split"},
            "reorder": {"transform", "pdf", "pages"},
            "compress": {"transform", "pdf", "archive", "create", "zip"},
            "archive": {"archive", "create", "extract"},
            "convert": {"convert", "file", "format", "docx", "pdf", "xlsx", "csv"},
            "empty": {"empty", "recycle", "bin"},
            "vault": {"vault", "lock", "unlock", "list", "files", "encrypt", "decrypt"},
            "encrypt": {"vault", "lock", "file", "encrypt"},
            "decrypt": {"vault", "unlock", "file", "decrypt"},
            "password": {"vault", "lock", "unlock", "file"},
            "backup": {"archive", "create", "zip"},
            "modified": {"search", "files"},
            "recent": {"search", "files"},
            "thermal": {"system", "thermals", "workload", "check"},
            "thermals": {"system", "thermals", "workload", "check"},
            "logs": {"rotate", "compress", "logs"},
            "rotate": {"rotate", "compress", "logs"},
            "offline": {"network", "llm", "fallback", "check"},
            "fallback": {"network", "llm", "fallback", "check"},
            "cache": {"clean", "temp", "stale", "caches"},
            "caches": {"clean", "temp", "stale", "caches"},
            "retry": {"run", "retry", "fallback"},
            "snapshot": {"create", "rolling", "backup"},
            "sqlite": {"verify", "repair", "sqlite", "dbs"},
            "startup": {"audit", "startup", "programs"},
            "submodule": {"manage", "sub", "module", "health"},
            "http": {"test", "local", "http", "endpoint"},
            "endpoint": {"test", "local", "http", "endpoint"},
            "api": {"test", "local", "http", "endpoint"},
            "server": {"open", "dev", "workspace", "server"},
            "winget": {"manage", "dev", "environment", "path"},
            "table": {"extract", "web", "tables", "csv"},
            "watch": {"watch", "webpage", "changes"},
            "briefing": {"prefetch", "daily", "briefing"},
            "flashcard": {"manage", "study", "flashcards", "quiz"},
            "quiz": {"manage", "study", "flashcards", "quiz"},
            "lecture": {"sort", "lecture", "materials", "subject"},
            "deadline": {"track", "academic", "deadlines"},
            "exam": {"track", "academic", "deadlines"},
            "transcribe": {"transcribe", "local", "audio", "lecture"},
            "wiki": {"build", "personal", "wiki", "graph"},
            "backlink": {"build", "personal", "wiki", "graph"},
            "focus": {"manage", "focus", "mode"},
            "pomodoro": {"manage", "focus", "mode"},
            "screentime": {"track", "screen", "time", "wellness"},
            "stretch": {"track", "screen", "time", "wellness"},
            "routine": {"manage", "app", "routines"},
            "recap": {"compile", "end", "day", "recap"},
            "quiet": {"evaluate", "quiet", "mode", "state"},
            "phishing": {"scan", "attachment", "links", "safety"},
            "attachment": {"scan", "attachment", "links", "safety"},
            "template": {"manage", "message", "templates"},
            "outreach": {"manage", "message", "templates"},
            "meeting": {"manage", "live", "call", "session"},
            "gaming": {"manage", "gaming", "performance", "mode"},
            "subtitle": {"process", "local", "video", "clip"},
            "srt": {"process", "local", "video", "clip"},
            "thumbnail": {"batch", "process", "images"},
            "aloud": {"read", "aloud", "tts"},
            "tts": {"read", "aloud", "tts"},
            "monitor": {"manage", "display", "profiles"},
            "duck": {"manage", "audio", "ducking"},
            "incognito": {"manage", "privacy", "incognito", "mode"},
            "privacy": {"manage", "privacy", "incognito", "mode"},
            "redact": {"redact", "sensitive", "payload"},
            "pii": {"redact", "sensitive", "payload"},
            "audit": {"manage", "tamper", "evident", "audit"},
            "webcam": {"guard", "media", "egress", "capture"},
        }

        expanded_tokens = set(raw_tokens)
        for tok in raw_tokens:
            expanded_tokens.update(alias_map.get(tok, ()))

        read_only_intent = PlanningEngine._is_read_only_request(goal.raw_request)
        requested = (goal.requested_tool_name or "").lower()
        lowered_req = goal.raw_request.lower()

        scored: list[tuple[int, int, ToolSpec]] = []
        for idx, spec in enumerate(specs):
            score = 0
            name_lower = spec.name.lower()
            if requested and name_lower == requested:
                score += 100
            if name_lower in lowered_req:
                score += 50

            name_parts = set(name_lower.split("_"))
            desc_tokens = set(re.findall(r"[a-z0-9]+", spec.description.lower()))
            cat_tokens = set(re.findall(r"[a-z0-9]+", str(spec.category).lower()))
            prop_tokens = {
                str(k).lower() for k in (spec.input_schema.get("properties", {}) or {}).keys()
            }

            score += 6 * len(expanded_tokens & name_parts)
            score += 3 * len(expanded_tokens & cat_tokens)
            score += 2 * len(expanded_tokens & desc_tokens)
            score += 2 * len(expanded_tokens & prop_tokens)

            if score > 0 and read_only_intent:
                if not spec.side_effects:
                    score += 4
                else:
                    score = max(1, score - 3)

            if score > 0:
                scored.append((score, -idx, spec))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        chosen = [spec for _, _, spec in scored[:max_tools]]

        if len(chosen) < max_tools:
            chosen_names = {s.name for s in chosen}
            for spec in specs:
                if spec.name not in chosen_names:
                    chosen.append(spec)
                    chosen_names.add(spec.name)
                if len(chosen) >= max_tools:
                    break
        return tuple(chosen)

    @staticmethod
    def _compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
        props = schema.get("properties")
        if not isinstance(props, dict):
            return {"type": "object", "properties": {}}
        defs = schema.get("$defs") or schema.get("definitions") or {}

        def _unwrap_prop(raw: dict[str, Any]) -> dict[str, Any]:
            ref = raw.get("$ref")
            if isinstance(ref, str) and isinstance(defs, dict):
                target = defs.get(ref.rsplit("/", 1)[-1])
                if isinstance(target, dict):
                    merged = dict(target)
                    for k_extra, v_extra in raw.items():
                        if k_extra != "$ref" and k_extra not in merged:
                            merged[k_extra] = v_extra
                    return merged
            return raw

        compact_props: dict[str, Any] = {}
        for k, raw_v in props.items():
            if not isinstance(raw_v, dict):
                continue
            v = _unwrap_prop(raw_v)
            entry: dict[str, Any] = {}
            for field_name in ("type", "enum", "default", "minimum", "maximum"):
                if field_name in v:
                    entry[field_name] = v[field_name]
            if "const" in v and "enum" not in entry:
                entry["enum"] = [v["const"]]
            variants = v.get("anyOf") or v.get("oneOf")
            if isinstance(variants, list):
                variant_types: list[str] = []
                variant_enums: list[Any] = []
                nullable = False
                for item in variants:
                    if not isinstance(item, dict):
                        continue
                    unwrapped = _unwrap_prop(item)
                    vt = unwrapped.get("type")
                    if vt == "null":
                        nullable = True
                        continue
                    if isinstance(unwrapped.get("enum"), list):
                        for ev in unwrapped["enum"]:
                            if ev not in variant_enums:
                                variant_enums.append(ev)
                    elif "const" in unwrapped and unwrapped["const"] not in variant_enums:
                        variant_enums.append(unwrapped["const"])
                    if isinstance(vt, str) and vt not in variant_types:
                        variant_types.append(vt)
                if variant_enums and "enum" not in entry:
                    entry["enum"] = variant_enums[:8]
                if variant_types and "type" not in entry:
                    entry["type"] = (
                        variant_types[0] if len(variant_types) == 1 else "|".join(variant_types)
                    )
                if nullable:
                    entry["nullable"] = True
            if "description" in v:
                entry["description"] = str(v["description"])[:72]
            compact_props[k] = entry
        out: dict[str, Any] = {"type": "object", "properties": compact_props}
        if schema.get("required"):
            out["required"] = list(schema["required"])
        return out

    @staticmethod
    def _normalize_proposed_tool_step(
        item: _ProposedStep,
        candidate_specs: tuple[ToolSpec, ...],
    ) -> tuple[str | None, dict[str, Any]]:
        """Repair common small-LLM structured-output quirks without inventing tools."""
        import re

        spec_by_name = {s.name: s for s in candidate_specs}
        tool_name = (
            item.tool_name.strip()
            if isinstance(item.tool_name, str) and item.tool_name.strip()
            else None
        )
        args: dict[str, Any] = dict(item.arguments) if isinstance(item.arguments, dict) else {}

        # 1. Unwrap nested {"tool_name": "...", "tool_input": {...}} produced by small models
        if tool_name is None:
            for key in ("tool_name", "name", "tool"):
                raw = args.get(key)
                if isinstance(raw, str) and raw.strip() in spec_by_name:
                    tool_name = raw.strip()
                    for nested_key in ("tool_input", "arguments", "params", "input"):
                        nested = args.get(nested_key)
                        if isinstance(nested, dict):
                            args = dict(nested)
                            break
                    else:
                        args = {k: v for k, v in args.items() if k != key}
                    break

        # 2. Match unambiguously against top candidate schemas/descriptions if tool_name is still
        # missing
        if tool_name is None and candidate_specs:
            desc_tokens = set(re.findall(r"[a-z0-9]+", item.description.lower()))
            arg_keys = {str(k).lower() for k in args.keys()}
            best_score = 0
            best_name: str | None = None
            for idx, spec in enumerate(candidate_specs):
                name_parts = set(spec.name.lower().split("_"))
                prop_keys = {
                    str(k).lower() for k in (spec.input_schema.get("properties") or {}).keys()
                }
                score = 4 * len(desc_tokens & name_parts) + 3 * len(arg_keys & prop_keys)
                if idx == 0 and score > 0:
                    score += 1
                if score > best_score:
                    best_score = score
                    best_name = spec.name
            if best_score >= 4 and best_name is not None:
                tool_name = best_name

        if tool_name is None or tool_name not in spec_by_name:
            return tool_name, args

        # 3. Align argument names, strip invalid/placeholder optional paths, and clamp numeric
        # bounds
        schema = spec_by_name[tool_name].input_schema or {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = list(schema.get("required") or [])

        # Map common small-LLM argument synonyms to exact schema keys before pruning
        synonym_groups = (
            (
                "source_path",
                "source",
                "source_dir",
                "directory",
                "folder",
                "path",
                "file_path",
                "input_path",
            ),
            (
                "archive_path",
                "output_path",
                "destination_path",
                "destination",
                "target_path",
                "zip_path",
            ),
            ("output_path", "destination_path", "destination", "target_path"),
            ("pdf_path", "source_path", "file_path", "path"),
            ("input_paths", "pdf_paths", "files", "source_paths", "paths"),
            ("passphrase", "password", "secret"),
        )
        remapped = dict(args)
        for group in synonym_groups:
            target_key = next((k for k in group if k in props and k not in remapped), None)
            if target_key is None:
                continue
            for alt in group:
                if alt in remapped and alt not in props:
                    remapped[target_key] = remapped.pop(alt)
                    break
        args = remapped

        if len(required) == 1 and required[0] not in args and len(args) == 1:
            only_key, only_val = next(iter(args.items()))
            if only_key not in props:
                args = {required[0]: only_val}

        placeholder_re = re.compile(
            r"^(?:/path/to|path/to|<[^>]+>|your[/_\s-]*(?:project|repo|dir|path))",
            re.IGNORECASE,
        )
        dev_tools = {
            "git_inspect_repo",
            "git_workflow_action",
            "git_destructive_action",
            "run_validated_command",
            "run_tests_and_lint",
        }
        cleaned: dict[str, Any] = {}
        allow_extra = schema.get("additionalProperties", True) is not False
        for k, v in args.items():
            if k not in props:
                if allow_extra:
                    cleaned[k] = v
                continue
            if (
                k in {"directory", "dir_path", "root", "root_dir", "path"}
                and k not in required
                and isinstance(v, str)
            ):
                sv = v.strip()
                if (
                    not sv
                    or placeholder_re.search(sv)
                    or (sv in {".", "./", ".\\"} and tool_name in dev_tools)
                ):
                    continue
            prop_def = props[k] if isinstance(props[k], dict) else {}
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                min_v = prop_def.get("minimum")
                max_v = prop_def.get("maximum")
                if isinstance(min_v, (int, float)) and v < min_v:
                    v = min_v
                if isinstance(max_v, (int, float)) and v > max_v:
                    v = max_v
            cleaned[k] = v
        return tool_name, cleaned

    @staticmethod
    def _prune_overplanned_steps(
        steps: list[PlanStep],
        goal: TaskGoal,
        spec_by_name: dict[str, ToolSpec],
    ) -> list[PlanStep]:
        """Drop hallucinated steps missing required inputs, duplicates, or unrequested mutations."""
        read_only_req = PlanningEngine._is_read_only_request(goal.raw_request)
        lowered_req = goal.raw_request.lower()

        kept_tool_steps: list[PlanStep] = []
        seen_calls: set[tuple[str, str]] = set()
        synth_steps: list[PlanStep] = []

        for step in steps:
            if step.kind is not PlanStepKind.TOOL_CALL:
                synth_steps.append(step)
                continue
            spec = spec_by_name.get(step.tool_name or "")
            if spec is not None:
                required = list((spec.input_schema or {}).get("required") or [])
                missing_req = [
                    k for k in required if k not in step.arguments or step.arguments.get(k) is None
                ]
                if missing_req:
                    logging.getLogger(__name__).debug(
                        "Pruning incomplete LLM step '%s' (%s) missing required args: %s",
                        step.step_id,
                        spec.name,
                        missing_req,
                    )
                    continue
            call_sig = (
                step.tool_name or "",
                json.dumps(step.arguments, sort_keys=True, default=str),
            )
            if call_sig in seen_calls:
                continue
            seen_calls.add(call_sig)
            kept_tool_steps.append(step)

        # On purely read-only prompts, drop unrequested side-effect tools if read-only steps exist
        if read_only_req and kept_tool_steps:
            has_read_only_step = any(
                (spec_by_name.get(s.tool_name or "") is not None)
                and not spec_by_name[s.tool_name or ""].side_effects
                for s in kept_tool_steps
            )
            if has_read_only_step:
                kept_tool_steps = [
                    s
                    for s in kept_tool_steps
                    if (
                        spec_by_name.get(s.tool_name or "") is None
                        or not spec_by_name[s.tool_name or ""].side_effects
                        or (s.tool_name or "").lower() in lowered_req
                    )
                ]

        if not kept_tool_steps:
            return steps

        # Rebuild clean depends_on references so no step depends on a pruned step_id
        kept_ids = {s.step_id for s in kept_tool_steps}
        cleaned_tools = [
            s.model_copy(update={"depends_on": tuple(d for d in s.depends_on if d in kept_ids)})
            for s in kept_tool_steps
        ]
        tool_ids = tuple(s.step_id for s in cleaned_tools)
        if synth_steps:
            last_synth = synth_steps[-1].model_copy(update={"depends_on": tool_ids})
            return cleaned_tools + [last_synth]
        return cleaned_tools

    async def _try_llm_plan(
        self,
        goal: TaskGoal,
        specs: tuple[ToolSpec, ...],
        *,
        provider_id: str | None,
        model_id: str | None,
    ) -> ExecutionPlan | None:
        if self._ai_manager is None:
            return None
        selected = self._ai_manager.selected_model
        resolved_model = model_id or (selected.model_id if selected is not None else None)
        resolved_provider = provider_id or (selected.provider_id if selected is not None else None)
        if resolved_model is None:
            return None

        candidate_specs = self._select_relevant_specs(goal, specs, max_tools=5)
        spec_by_name = {s.name: s for s in specs}
        tools_json = json.dumps(
            [
                {
                    "name": s.name,
                    "description": s.description[:100],
                    "risk_level": s.risk_level.value,
                    "input_schema": self._compact_schema(s.input_schema),
                }
                for s in candidate_specs
            ],
            separators=(",", ":"),
        )
        system_msg = (
            "You are AURA's planning module. Build the SHORTEST ordered plan using ONLY the "
            "provided tools.\n"
            "Rules:\n"
            "1. Include ONLY the minimum tool_call steps strictly needed to answer the "
            "user's request. "
            "Do NOT call extra, unrequested, or mutating (set_*/capture_*) tools when the "
            "user only asks to check or read status.\n"
            "2. For every tool_call step, set top-level 'tool_name' to the exact tool name "
            "string and provide ALL required input_schema arguments.\n"
            "2b. NEVER invent placeholder paths like '/path/to/your/project'; omit optional "
            "directory arguments when the user refers to the current project.\n"
            "3. NEVER leave tool_name as null on a tool_call step, NEVER nest tool_name "
            "inside arguments, and NEVER emit a tool_call with missing required arguments.\n"
            "4. End with one kind='synthesize' step with tool_name=null, arguments={}, and "
            "depends_on listing prior step_ids.\n"
            "Example output:\n"
            '{"steps":['
            '{"step_id":"step-1","description":"Check '
            'battery","kind":"tool_call","tool_name":"get_battery_status","arguments":{},"dep'
            'ends_on":[]},'
            '{"step_id":"step-2","description":"Summarize '
            'results","kind":"synthesize","tool_name":null,"arguments":{},"depends_on":["step'
            '-1"]}'
            "]}"
        )
        user_msg = (
            f"User goal: {goal.raw_request}\n"
            f"Max steps: {self._limits.max_steps_per_task}\n"
            f"Available tools:\n{tools_json}"
        )

        try:
            response = await self._ai_manager.generate_structured(
                StructuredGenerationRequest(
                    model_id=resolved_model,
                    messages=(
                        Message(role=MessageRole.SYSTEM, content=system_msg),
                        Message(role=MessageRole.USER, content=user_msg),
                    ),
                    response_model=_StructuredPlanProposal,
                    parameters=GenerationParameters(
                        temperature=0.0,
                        max_tokens=320,
                        think=False,
                    ),
                ),
                provider_id=resolved_provider,
            )
        except AIProviderError as exc:
            logging.getLogger(__name__).debug("LLM planning skipped due to provider error: %s", exc)
            return None

        proposal = response.output
        if not isinstance(proposal, _StructuredPlanProposal):
            return None
        try:
            raw_steps: list[PlanStep] = []
            for item in proposal.steps:
                if item.kind is PlanStepKind.TOOL_CALL:
                    norm_name, norm_args = self._normalize_proposed_tool_step(item, candidate_specs)
                    raw_steps.append(
                        PlanStep(
                            step_id=item.step_id,
                            description=item.description,
                            kind=item.kind,
                            tool_name=norm_name,
                            arguments=norm_args,
                            depends_on=tuple(item.depends_on),
                        )
                    )
                else:
                    raw_steps.append(
                        PlanStep(
                            step_id=item.step_id,
                            description=item.description,
                            kind=item.kind,
                            tool_name=None,
                            arguments={},
                            depends_on=tuple(item.depends_on),
                        )
                    )
            raw_steps = self._prune_overplanned_steps(raw_steps, goal, spec_by_name)
            if (
                raw_steps
                and raw_steps[-1].kind is not PlanStepKind.SYNTHESIZE
                and len(raw_steps) < self._limits.max_steps_per_task
            ):
                prior_ids = tuple(s.step_id for s in raw_steps)
                raw_steps.append(
                    PlanStep(
                        step_id=f"step-{len(raw_steps) + 1}",
                        description="Summarize verified tool results.",
                        kind=PlanStepKind.SYNTHESIZE,
                        depends_on=prior_ids,
                    )
                )
            plan = ExecutionPlan(goal=goal, steps=tuple(raw_steps))
            return self.validate_plan(plan)
        except (ValueError, PlanningError, ExecutionLimitExceededError) as exc:
            logging.getLogger(__name__).debug("LLM plan rejected during validation: %s", exc)
            return None
