"""Deterministic policy engine, approval contracts, and bounded execution limits."""

from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aura.browser.contracts import normalize_domain_pattern
from aura.browser.url_security import (
    classify_sensitive_url,
    is_sensitive_form_field,
    is_url_allowed,
)
from aura.tools.contracts import (
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
    risk_level_rank,
)
from aura.tools.path_security import is_path_within_approved_roots

_PATH_ARGUMENT_KEYS = frozenset(
    {
        "path",
        "file_path",
        "filepath",
        "directory",
        "dir_path",
        "root",
        "root_dir",
        "target_path",
        "source_path",
        "destination",
        "destination_path",
        "output_path",
        "archive_path",
        "extract_to",
        "new_path",
        "screenshot_path",
        "pdf_path",
        "input_paths",
        "source_paths",
    }
)

_PROCESS_ARGUMENT_KEYS = frozenset(
    {
        "app_name",
        "application",
        "process_name",
        "executable",
        "target_app",
    }
)

_DESKTOP_INPUT_TOOLS = frozenset(
    {
        "send_keyboard_shortcut",
        "perform_mouse_action",
        "type_into_focused_field",
        "run_verified_ui_macro",
        "interact_ui_control",
    }
)

_CLIPBOARD_READ_TOOLS = frozenset({"read_clipboard"})

_URL_ARGUMENT_KEYS = frozenset(
    {
        "url",
        "urls",
        "start_url",
        "target_url",
        "search_url",
    }
)

_BROWSER_NETWORK_TOOLS = frozenset(
    {
        "browser_open_tab",
        "browser_navigate",
        "browser_search",
        "browser_research",
    }
)

_BROWSER_FORM_TOOLS = frozenset({"browser_fill_form"})
_BROWSER_INTERACT_TOOLS = frozenset({"browser_interact"})
_AUTONOMOUS_SAFE_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset(
    {
        "browser_open_tab",
        "browser_switch_tab",
        "browser_close_tab",
        "browser_navigate",
        "browser_search",
        "browser_research",
        "browser_interact",
        "launch_application",
        "activate_window",
        "manage_window",
        "close_application",
        "interact_ui_control",
        "snap_window",
        "save_window_layout",
        "restore_window_layout",
        "type_into_focused_field",
        "send_keyboard_shortcut",
        "perform_mouse_action",
        "run_verified_ui_macro",
        "write_clipboard",
        "capture_screenshot",
        "capture_screen_to_clipboard",
        "send_desktop_notification",
        "control_media_playback",
        "set_system_volume",
        "set_screen_brightness",
        "set_night_light",
        "manage_focus_mode",
        "manage_audio_ducking",
        "manage_display_profiles",
        "read_aloud_tts",
    }
)
_BROWSER_FILE_TRANSFER_TOOLS = frozenset({"browser_download_file", "browser_upload_file"})
_SECTION6_NETWORK_TOOLS = frozenset(
    {
        "browser.deep_research",
        "browser.persistent_workflow",
        "browser.web_page_watcher",
    }
)
_SECTION6_REPORT_EXPORT_TOOLS = frozenset({"browser.export_research_report"})
_SECTION6_PROFILE_MANAGE_TOOLS = frozenset({"browser.persistent_profile_manage"})
_KNOWLEDGE_PATH_KEYS = frozenset(
    {"directory", "file_path", "path", "pdf_path", "root_path", "path_prefix"}
)
_MULTIMODAL_SCREENSHOT_TOOLS = frozenset(
    {"multimodal_analyze_screenshot", "multimodal_voice_image_workflow"}
)
_KNOWLEDGE_INDEX_MUTATION_TOOLS = frozenset(
    {"knowledge_index_directory", "knowledge_refresh_index"}
)

SENSITIVE_LOCAL_DATA_TOOLS: frozenset[str] = frozenset(
    {
        "read_clipboard",
        "capture_screenshot",
        "get_system_info",
        "get_resource_usage",
        "get_disk_usage",
        "get_battery_status",
        "get_network_status",
        "list_running_processes",
        "list_windows",
        "knowledge_search",
        "knowledge_ask",
        "knowledge_summarize_document",
        "knowledge_compare_documents",
        "multimodal_analyze_screenshot",
        "multimodal_voice_image_workflow",
    }
)

DEFAULT_PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "system",
        "idle",
        "registry",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "svchost.exe",
        "dwm.exe",
        "explorer.exe",
        "taskmgr.exe",
        "sihost.exe",
        "fontdrvhost.exe",
        "audiodg.exe",
        "memory compression",
    }
)


def _normalize_process_name(raw: str) -> str:
    """Extract lowercase executable basename for deterministic process matching."""
    cleaned = raw.strip().replace("\\", "/")
    basename = cleaned.rsplit("/", maxsplit=1)[-1].strip().lower()
    return basename


def _process_name_variants(raw: str) -> set[str]:
    """Return both exact lowercase basename and stem without .exe suffix."""
    base = _normalize_process_name(raw)
    if not base:
        return set()
    if base.endswith(".exe"):
        return {base, base[:-4]}
    return {base, f"{base}.exe"}


class PolicyDecisionKind(StrEnum):
    """Deterministic outcome returned by PolicyEngine.evaluate()."""

    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class ApprovalStatus(StrEnum):
    """Recorded approval state for one tool invocation."""

    NOT_REQUIRED = "not_required"
    APPROVED = "approved"
    DENIED = "denied"
    PENDING = "pending"


class ExecutionLimits(BaseModel):
    """Hard bounds preventing runaway agent loops or unbounded tool calls."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    max_steps_per_task: int = Field(default=10, ge=1, le=50)
    max_tool_calls_per_task: int = Field(default=12, ge=1, le=100)
    max_retries_per_tool_call: int = Field(default=2, ge=0, le=5)
    max_task_duration_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    max_tool_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)


class PolicyConfig(BaseModel):
    """Immutable deterministic permission rules governing tool execution."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    auto_approve_max_risk: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    allow_destructive_with_approval: bool = False
    allow_desktop_input: bool = False
    allow_clipboard_read: bool = False
    allow_cloud_sensitive_data: bool = False
    allowed_tools: frozenset[str] = frozenset()
    denied_tools: frozenset[str] = frozenset()
    approval_required_tools: frozenset[str] = frozenset()
    approved_directories: tuple[Path, ...] = ()
    allowed_applications: frozenset[str] = frozenset()
    protected_processes: frozenset[str] = DEFAULT_PROTECTED_PROCESSES
    browser_allowed_domains: frozenset[str] = frozenset()
    browser_blocked_domains: frozenset[str] = frozenset()
    browser_allow_http: bool = False
    allow_browser_form_submission: bool = False
    allow_browser_file_transfer: bool = False
    autonomous_execution: bool = False
    allow_unrestricted_applications: bool = False
    allow_unrestricted_browser_domains: bool = False

    @field_validator("browser_allowed_domains", "browser_blocked_domains")
    @classmethod
    def normalize_browser_domains(cls, values: frozenset[str]) -> frozenset[str]:
        """Normalize browser domain allowlist/blocklist entries to lowercase hostnames."""
        return frozenset(
            cleaned for item in values if (cleaned := normalize_domain_pattern(str(item)))
        )

    @field_validator("approved_directories")
    @classmethod
    def normalize_approved_directories(
        cls,
        values: tuple[Path, ...],
    ) -> tuple[Path, ...]:
        """Resolve and deduplicate approved directory roots."""
        resolved: list[Path] = []
        seen: set[Path] = set()
        for raw_path in values:
            normalized = raw_path.expanduser().resolve()
            if normalized not in seen:
                seen.add(normalized)
                resolved.append(normalized)
        return tuple(resolved)

    @field_validator("protected_processes")
    @classmethod
    def normalize_protected_processes(cls, values: frozenset[str]) -> frozenset[str]:
        """Normalize protected process names to lowercase basenames."""
        return frozenset(
            normalized for item in values if (normalized := _normalize_process_name(item))
        )

    @field_validator("allowed_applications")
    @classmethod
    def normalize_allowed_applications(cls, values: frozenset[str]) -> frozenset[str]:
        """Preserve canonical executable paths while normalizing bare names to lowercase."""
        normalized_items: set[str] = set()
        for raw_item in values:
            stripped = str(raw_item).strip().strip('"')
            if not stripped:
                continue
            is_path = (
                ("\\" in stripped)
                or ("/" in stripped)
                or (len(stripped) >= 2 and stripped[1] == ":")
            )
            if is_path:
                resolved = str(Path(stripped).expanduser().resolve(strict=False))
                normalized_items.add(resolved)
            else:
                base = _normalize_process_name(stripped)
                if base:
                    normalized_items.add(base)
        return frozenset(normalized_items)


class PolicyDecision(BaseModel):
    """Immutable explanation of why a tool invocation was allowed, gated, or denied."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: PolicyDecisionKind
    reason: str
    tool_name: str
    risk_level: ToolRiskLevel


class ApprovalRequest(BaseModel):
    """Explicit approval prompt generated when policy requires user confirmation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: UUID = Field(default_factory=uuid4)
    invocation_id: UUID
    tool_name: str
    risk_level: ToolRiskLevel
    reason: str
    arguments_preview: dict[str, Any] = Field(default_factory=dict)
    arguments_digest: str | None = Field(default=None, max_length=128)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime | None = None


class ApprovalDecision(BaseModel):
    """Recorded user or handler decision for an ApprovalRequest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: UUID
    approved: bool
    decided_by: str = Field(default="user", min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    decided_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    invocation_id: UUID | None = None
    arguments_digest: str | None = Field(default=None, max_length=128)


@runtime_checkable
class ApprovalHandler(Protocol):
    """Async contract for obtaining user confirmation for gated tool calls."""

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        """Present an approval request and return the decision."""
        ...


class DenyAllApprovalHandler:
    """Safe default approval handler rejecting all approval-gated actions."""

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        """Deny the request deterministically when no interactive approver exists."""
        return ApprovalDecision(
            request_id=request.request_id,
            approved=False,
            decided_by="default_deny_policy",
            note="No interactive approval handler is configured.",
        )


def _extract_string_candidates(
    arguments: Mapping[str, Any],
    keys: frozenset[str],
) -> list[str]:
    """Extract non-empty string candidates from designated argument keys."""
    candidates: list[str] = []
    for key, value in arguments.items():
        if key.lower() not in keys:
            continue
        if isinstance(value, (str, Path)) and str(value).strip():
            candidates.append(str(value))
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, (str, Path)) and str(item).strip():
                    candidates.append(str(item))
    return candidates



_ASK_FIRST_TOOL_PREFIXES: tuple[str, ...] = (
    "send_",
    "email_",
    "mail_",
    "post_",
    "publish_",
    "payment_",
    "checkout_",
    "purchase_",
    "delete_",
    "remove_",
    "revoke_",
    "rotate_",
)
_ASK_FIRST_ACTION_KEYWORDS: tuple[str, ...] = (
    "send email",
    "send message",
    "send sms",
    "post comment",
    "publish post",
    "buy now",
    "checkout",
    "place order",
    "pay ",
    "transfer funds",
    "reset password",
    "change password",
    "update api key",
    "revoke token",
    "iam ",
    "delete file",
    "remove directory",
    "rm -rf",
    "drop table",
)


def requires_ask_first_gate(
    tool_name: str,
    arguments: dict[str, object] | None = None,
    goal_text: str | None = None,
) -> str | None:
    """Return a human-readable Ask-First reason for irreversible or sensitive actions."""
    lowered_tool = tool_name.strip().lower()
    if lowered_tool.startswith(_ASK_FIRST_TOOL_PREFIXES):
        return f"Ask-First gate triggered by sensitive tool '{tool_name}'."

    arg_blob = " ".join(str(v).lower() for v in (arguments or {}).values() if v is not None)
    goal_blob = (goal_text or "").lower()
    combined = f"{lowered_tool} {arg_blob} {goal_blob}"

    for kw in _ASK_FIRST_ACTION_KEYWORDS:
        if kw in combined:
            return f"Ask-First gate triggered by sensitive action ('{kw.strip()}')."

    if lowered_tool in {"run_command", "execute_shell", "powershell"} and any(
        tok in arg_blob for tok in ("remove-item", "del /f", "format ", "shutdown", "taskkill /f")
    ):
        return "Ask-First gate triggered by destructive shell command."

    return None

class PolicyEngine:
    """Deterministic permission evaluator independent of AI model output."""

    def __init__(self, config: PolicyConfig | None = None) -> None:
        self._config = config or PolicyConfig()

    @property
    def config(self) -> PolicyConfig:
        """Return immutable policy configuration."""
        return self._config

    def is_path_approved(self, candidate: str | Path) -> bool:
        """Return whether a candidate path stays safely inside an approved directory."""
        return is_path_within_approved_roots(
            candidate,
            self._config.approved_directories,
        )

    def is_process_protected(self, process_or_app: str) -> bool:
        """Return whether a process or executable name is protected from modification."""
        variants = _process_name_variants(process_or_app)
        if not variants:
            return False
        for protected in self._config.protected_processes:
            if variants & _process_name_variants(protected):
                return True
        return False

    def is_application_allowed(self, process_or_app: str) -> bool:
        """Return whether an application is explicitly allowlisted and not protected."""
        if self.is_process_protected(process_or_app):
            return False
        if not self._config.allowed_applications:
            if self._config.allow_unrestricted_applications:
                return bool(_process_name_variants(process_or_app))
            return False
        variants = _process_name_variants(process_or_app)
        if not variants:
            return False
        target_is_path = ("\\" in process_or_app) or ("/" in process_or_app)
        target_norm = (
            str(Path(process_or_app.strip().strip('"')).expanduser().resolve(strict=False)).lower()
            if target_is_path
            else ""
        )
        for allowed in self._config.allowed_applications:
            allowed_is_path = ("\\" in allowed) or ("/" in allowed)
            if target_is_path and allowed_is_path:
                allowed_norm = str(
                    Path(allowed.strip().strip('"')).expanduser().resolve(strict=False)
                ).lower()
                if target_norm == allowed_norm:
                    return True
                continue
            if variants & _process_name_variants(allowed):
                return True
        return False

    def evaluate(
        self,
        metadata: ToolMetadata,
        arguments: Mapping[str, Any] | None = None,
    ) -> PolicyDecision:
        """Evaluate whether a tool invocation is allowed, approval-gated, or denied."""
        name = metadata.name
        risk = metadata.risk_level
        args = arguments or {}

        if name in self._config.denied_tools:
            return PolicyDecision(
                decision=PolicyDecisionKind.DENY,
                reason=f"Tool '{name}' is explicitly denied by policy.",
                tool_name=name,
                risk_level=risk,
            )

        if self._config.allowed_tools and name not in self._config.allowed_tools:
            return PolicyDecision(
                decision=PolicyDecisionKind.DENY,
                reason=f"Tool '{name}' is not in the configured allowed_tools allowlist.",
                tool_name=name,
                risk_level=risk,
            )

        if risk is ToolRiskLevel.DESTRUCTIVE and not self._config.allow_destructive_with_approval:
            return PolicyDecision(
                decision=PolicyDecisionKind.DENY,
                reason=f"Destructive tool '{name}' is disabled by policy.",
                tool_name=name,
                risk_level=risk,
            )

        path_candidates = _extract_string_candidates(args, _PATH_ARGUMENT_KEYS)
        if metadata.category is ToolCategory.FILESYSTEM:
            if not self._config.approved_directories:
                return PolicyDecision(
                    decision=PolicyDecisionKind.DENY,
                    reason=(
                        f"Filesystem tool '{name}' denied because no approved directories "
                        "are configured."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )
            for raw_path in path_candidates:
                if not self.is_path_approved(raw_path):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Path '{raw_path}' for tool '{name}' is outside approved directories."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
        elif path_candidates and metadata.category is ToolCategory.SYSTEM:
            if not self._config.approved_directories:
                return PolicyDecision(
                    decision=PolicyDecisionKind.DENY,
                    reason=(
                        f"System tool '{name}' requires approved directories to access file paths."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )
            for raw_path in path_candidates:
                if not self.is_path_approved(raw_path):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Path '{raw_path}' for tool '{name}' is outside approved directories."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )

        if metadata.category is ToolCategory.KNOWLEDGE:
            kb_paths = _extract_string_candidates(args, _KNOWLEDGE_PATH_KEYS)
            if kb_paths or name in _KNOWLEDGE_INDEX_MUTATION_TOOLS:
                if not self._config.approved_directories:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Knowledge tool '{name}' denied because no approved "
                            "directories are configured."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_path in kb_paths:
                    if not self.is_path_approved(raw_path):
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=(
                                f"Path '{raw_path}' for knowledge tool '{name}' "
                                "is outside approved directories."
                            ),
                            tool_name=name,
                            risk_level=risk,
                        )

        system_risk = risk_level_rank(ToolRiskLevel.SYSTEM_ACTION)
        if metadata.category is ToolCategory.SYSTEM and (
            metadata.side_effects or risk_level_rank(risk) >= system_risk
        ):
            if name in _DESKTOP_INPUT_TOOLS and not self._config.allow_desktop_input:
                return PolicyDecision(
                    decision=PolicyDecisionKind.DENY,
                    reason=(
                        f"Desktop input tool '{name}' is disabled by policy "
                        "(allow_desktop_input=False)."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

            process_candidates = _extract_string_candidates(args, _PROCESS_ARGUMENT_KEYS)
            for target in process_candidates:
                if self.is_process_protected(target):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Target process '{target}' is protected by policy and "
                            "cannot be modified."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                if not self.is_application_allowed(target):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Application '{target}' is not in the configured "
                            "allowed_applications boundary."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )

            if name == "close_application" and bool(args.get("force")):
                raw_pid = args.get("pid")
                raw_ct = args.get("create_time")
                valid_pid = (
                    isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0
                )
                valid_ct = (
                    isinstance(raw_ct, (int, float))
                    and not isinstance(raw_ct, bool)
                    and float(raw_ct) > 0.0
                )
                if not valid_pid or not valid_ct:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            "Force-closing an application requires both an explicit verified "
                            "target pid and process create_time snapshot."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )

        if name in _CLIPBOARD_READ_TOOLS:
            if not self._config.allow_clipboard_read:
                return PolicyDecision(
                    decision=PolicyDecisionKind.DENY,
                    reason=(
                        f"Clipboard tool '{name}' is disabled by privacy policy "
                        "(allow_clipboard_read=False)."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )
            return PolicyDecision(
                decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                reason=(
                    f"Clipboard tool '{name}' may access passwords, tokens, or private data "
                    "and requires explicit per-operation approval."
                ),
                tool_name=name,
                risk_level=risk,
            )

        if name in _MULTIMODAL_SCREENSHOT_TOOLS:
            if path_candidates:
                if not self._config.approved_directories:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Multimodal tool '{name}' requires approved directories "
                            "to access file paths."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_path in path_candidates:
                    if not self.is_path_approved(raw_path):
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=(
                                f"Path '{raw_path}' for multimodal tool '{name}' "
                                "is outside approved directories."
                            ),
                            tool_name=name,
                            risk_level=risk,
                        )
            is_screen_workflow = bool(args.get("is_screenshot", True))
            if name == "multimodal_analyze_screenshot" or is_screen_workflow:
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Screenshot tool '{name}' may inspect sensitive on-screen data "
                        "and requires explicit per-operation user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

        if metadata.category is ToolCategory.WEB:
            url_candidates = _extract_string_candidates(
                args,
                _URL_ARGUMENT_KEYS | frozenset({"seed_urls"}),
            )
            if name in _SECTION6_REPORT_EXPORT_TOOLS:
                if not self._config.approved_directories:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser report export tool '{name}' denied because no approved "
                            "directories are configured."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_path in path_candidates:
                    if not self.is_path_approved(raw_path):
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=(
                                f"Path '{raw_path}' for browser tool '{name}' "
                                "is outside approved directories."
                            ),
                            tool_name=name,
                            risk_level=risk,
                        )
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Browser report export tool '{name}' writes a local file and "
                        "requires explicit user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

            if name in _SECTION6_PROFILE_MANAGE_TOOLS:
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Persistent profile tool '{name}' modifies browser profile state "
                        "and requires explicit user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

            if name in _SECTION6_NETWORK_TOOLS:
                if not self._config.browser_allowed_domains:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser tool '{name}' denied because no "
                            "browser_allowed_domains are configured."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_url in url_candidates:
                    url_ok, url_reason = is_url_allowed(
                        raw_url,
                        allowed_domains=self._config.browser_allowed_domains,
                        blocked_domains=self._config.browser_blocked_domains,
                        allow_http=self._config.browser_allow_http,
                    )
                    if not url_ok:
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=url_reason,
                            tool_name=name,
                            risk_level=risk,
                        )
                if name == "browser.persistent_workflow":
                    wf_kind = str(args.get("workflow", ""))
                    raw_fields = args.get("fields")
                    if isinstance(raw_fields, list):
                        for entry in raw_fields:
                            if isinstance(entry, Mapping):
                                sel = str(entry.get("selector", ""))
                                fname = str(entry.get("field_name", ""))
                                if is_sensitive_form_field(sel, fname):
                                    return PolicyDecision(
                                        decision=PolicyDecisionKind.DENY,
                                        reason=(
                                            f"Form field '{sel}' targets sensitive data "
                                            "and is blocked by policy."
                                        ),
                                        tool_name=name,
                                        risk_level=risk,
                                    )
                    if (
                        wf_kind == "form_fill"
                        and args.get("submit_selector")
                        and not bool(args.get("dry_run", True))
                        and not self._config.allow_browser_form_submission
                    ):
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=(
                                "Persistent form submission is disabled by policy "
                                "(allow_browser_form_submission=False)."
                            ),
                            tool_name=name,
                            risk_level=risk,
                        )
                    if wf_kind == "dashboard_export":
                        if not self._config.allow_browser_file_transfer:
                            return PolicyDecision(
                                decision=PolicyDecisionKind.DENY,
                                reason=(
                                    "Dashboard export is disabled by policy "
                                    "(allow_browser_file_transfer=False)."
                                ),
                                tool_name=name,
                                risk_level=risk,
                            )
                        if not self._config.approved_directories:
                            return PolicyDecision(
                                decision=PolicyDecisionKind.DENY,
                                reason=(
                                    "Dashboard export denied because no approved "
                                    "directories are configured."
                                ),
                                tool_name=name,
                                risk_level=risk,
                            )
                        for raw_path in path_candidates:
                            if not self.is_path_approved(raw_path):
                                return PolicyDecision(
                                    decision=PolicyDecisionKind.DENY,
                                    reason=(
                                        f"Path '{raw_path}' for dashboard export "
                                        "is outside approved directories."
                                    ),
                                    tool_name=name,
                                    risk_level=risk,
                                )
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Section 6 browser tool '{name}' accesses external web resources "
                        "and requires explicit user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )
            if name in _BROWSER_FORM_TOOLS:
                if not self._config.allow_browser_form_submission:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser form tool '{name}' is disabled by policy "
                            "(allow_browser_form_submission=False)."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                raw_fields = args.get("fields")
                if isinstance(raw_fields, Mapping):
                    for selector in raw_fields:
                        if is_sensitive_form_field(str(selector)):
                            return PolicyDecision(
                                decision=PolicyDecisionKind.DENY,
                                reason=(
                                    f"Form selector '{selector}' targets a sensitive "
                                    "credential or payment field and is blocked."
                                ),
                                tool_name=name,
                                risk_level=risk,
                            )
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Browser form tool '{name}' submits data to an external "
                        "website and requires explicit user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

            if name in _BROWSER_FILE_TRANSFER_TOOLS:
                if not self._config.allow_browser_file_transfer:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser file transfer tool '{name}' is disabled by "
                            "policy (allow_browser_file_transfer=False)."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                if not self._config.approved_directories:
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser tool '{name}' denied because no approved "
                            "directories are configured."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_path in path_candidates:
                    if not self.is_path_approved(raw_path):
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=(
                                f"Path '{raw_path}' for browser tool '{name}' "
                                "is outside approved directories."
                            ),
                            tool_name=name,
                            risk_level=risk,
                        )
                for raw_url in url_candidates:
                    url_ok, url_reason = is_url_allowed(
                        raw_url,
                        allowed_domains=self._config.browser_allowed_domains,
                        blocked_domains=self._config.browser_blocked_domains,
                        allow_http=self._config.browser_allow_http,
                    )
                    if not url_ok:
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=url_reason,
                            tool_name=name,
                            risk_level=risk,
                        )
                return PolicyDecision(
                    decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    reason=(
                        f"Browser file transfer tool '{name}' requires explicit user approval."
                    ),
                    tool_name=name,
                    risk_level=risk,
                )

            if name in _BROWSER_INTERACT_TOOLS:
                act = str(args.get("action") or "").strip().lower()
                raw_sel = args.get("selector")
                if act == "type" and raw_sel and is_sensitive_form_field(str(raw_sel)):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Sensitive selector '{raw_sel}' is blocked for "
                            f"tool '{name}'."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )

            if name in _BROWSER_NETWORK_TOOLS:
                for raw_url in url_candidates:
                    url_ok, url_reason = is_url_allowed(
                        raw_url,
                        allowed_domains=self._config.browser_allowed_domains,
                        blocked_domains=self._config.browser_blocked_domains,
                        allow_http=self._config.browser_allow_http,
                        allow_unrestricted_domains=(
                            self._config.allow_unrestricted_browser_domains
                        ),
                    )
                    if not url_ok:
                        return PolicyDecision(
                            decision=PolicyDecisionKind.DENY,
                            reason=url_reason,
                            tool_name=name,
                            risk_level=risk,
                        )
                needs_allowlist = name != "browser_open_tab" or bool(url_candidates)
                if (
                    needs_allowlist
                    and not self._config.browser_allowed_domains
                    and not self._config.allow_unrestricted_browser_domains
                ):
                    return PolicyDecision(
                        decision=PolicyDecisionKind.DENY,
                        reason=(
                            f"Browser tool '{name}' denied because no "
                            "browser_allowed_domains are configured."
                        ),
                        tool_name=name,
                        risk_level=risk,
                    )
                for raw_url in url_candidates:
                    is_sens, _cat, sens_reason = classify_sensitive_url(raw_url)
                    if is_sens:
                        return PolicyDecision(
                            decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                            reason=sens_reason,
                            tool_name=name,
                            risk_level=risk,
                        )

        if name in self._config.approval_required_tools:
            return PolicyDecision(
                decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                reason=f"Tool '{name}' explicitly requires user approval.",
                tool_name=name,
                risk_level=risk,
            )

        auto_rank = risk_level_rank(self._config.auto_approve_max_risk)
        if risk_level_rank(risk) <= auto_rank and not metadata.side_effects:
            return PolicyDecision(
                decision=PolicyDecisionKind.ALLOW,
                reason=f"Read-only tool '{name}' permitted under auto-approve policy.",
                tool_name=name,
                risk_level=risk,
            )

        if (
            self._config.autonomous_execution
            and risk is not ToolRiskLevel.DESTRUCTIVE
            and name in _AUTONOMOUS_SAFE_SIDE_EFFECT_TOOLS
            and not (name == "close_application" and bool(args.get("force")))
        ):
            return PolicyDecision(
                decision=PolicyDecisionKind.ALLOW,
                reason=(
                    f"Reversible tool '{name}' permitted under autonomous "
                    "execution policy."
                ),
                tool_name=name,
                risk_level=risk,
            )

        return PolicyDecision(
            decision=PolicyDecisionKind.REQUIRE_APPROVAL,
            reason=(
                f"Tool '{name}' (risk={risk.value}, side_effects={metadata.side_effects}) "
                "requires explicit user approval."
            ),
            tool_name=name,
            risk_level=risk,
        )
