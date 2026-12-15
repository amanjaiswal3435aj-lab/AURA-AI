"""Typed BaseTool wrappers for Section 5 Windows OS, file, developer, and health automation."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field

from aura.automation.dev_copilot import DeveloperGitCopilot, SandboxedCodeRunner
from aura.automation.file_organizer import SmartFileOrganizer
from aura.automation.health_guard import CleanupSuggestion, SystemHealthGuard
from aura.automation.os_control import (
    ClipboardHistoryManager,
    ClipboardTransformMode,
    PowerPlanMode,
    WindowsOsController,
    WindowTileLayout,
)
from aura.tools.base import BaseTool
from aura.tools.contracts import StrictToolModel, ToolCategory, ToolMetadata, ToolRiskLevel


class SmartFileOrganizerInput(StrictToolModel):
    """Input schema for SmartFileOrganizerTool."""

    operation: Literal[
        "plan_rename",
        "apply_rename",
        "plan_deduplicate",
        "apply_deduplicate",
        "plan_downloads_sort",
        "apply_downloads_sort",
        "clean_csv",
    ]
    directory: str | None = None
    instruction: str = ""
    glob_pattern: str = "*"
    recursive: bool = True
    input_csv: str | None = None
    output_csv: str | None = None
    fill_empty: str = ""


class SmartFileOrganizerOutput(StrictToolModel):
    """Output schema for SmartFileOrganizerTool."""

    operation: str
    permission_tier: Literal["Direct", "Ask First"]
    executed: bool
    action_count: int
    actions: list[str] = Field(default_factory=list)
    summary: str


class SmartFileOrganizerTool(BaseTool[SmartFileOrganizerInput, SmartFileOrganizerOutput]):
    """Root-confined natural renaming, deduplication, Downloads sorting, and CSV cleaning."""

    def __init__(self, organizer: SmartFileOrganizer) -> None:
        self._organizer = organizer
        self._metadata = ToolMetadata(
            name="automation.smart_file_organizer",
            description=(
                "Plan or apply natural-language batch renames, SHA-256 deduplication, "
                "Downloads sorting, and CSV cleaning inside approved directories."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SmartFileOrganizerInput]:
        return SmartFileOrganizerInput

    @property
    def output_model(self) -> type[SmartFileOrganizerOutput]:
        return SmartFileOrganizerOutput

    def _run_sync(self, params: SmartFileOrganizerInput) -> SmartFileOrganizerOutput:
        if params.operation == "clean_csv":
            if not params.input_csv or not params.output_csv:
                raise ValueError("clean_csv requires both input_csv and output_csv.")
            report = self._organizer.clean_csv(
                params.input_csv,
                params.output_csv,
                fill_empty=params.fill_empty,
            )
            return SmartFileOrganizerOutput(
                operation=params.operation,
                permission_tier="Ask First",
                executed=True,
                action_count=report.output_rows,
                actions=report.headers,
                summary=(
                    f"Cleaned CSV: {report.input_rows} -> {report.output_rows} rows "
                    f"(dropped {report.removed_blank_rows} blank, "
                    f"{report.removed_duplicate_rows} duplicate)."
                ),
            )

        if not params.directory:
            raise ValueError(f"{params.operation} requires directory.")

        if params.operation in ("plan_rename", "apply_rename"):
            if not params.instruction.strip():
                raise ValueError("Rename operations require a non-empty instruction.")
            plan = self._organizer.plan_natural_rename(
                params.directory,
                params.instruction,
                glob_pattern=params.glob_pattern,
            )
        elif params.operation in ("plan_deduplicate", "apply_deduplicate"):
            plan = self._organizer.plan_deduplication(
                params.directory,
                recursive=params.recursive,
            )
        else:
            plan = self._organizer.plan_downloads_sort(params.directory)

        is_apply = params.operation.startswith("apply_")
        applied = self._organizer.apply_plan(plan, dry_run=not is_apply)
        formatted = [
            f"{a.kind.value}: {a.source.name} -> "
            f"{a.destination.name if a.destination else 'delete'}"
            for a in applied
        ]
        return SmartFileOrganizerOutput(
            operation=params.operation,
            permission_tier="Ask First" if is_apply else "Direct",
            executed=is_apply,
            action_count=len(applied),
            actions=formatted,
            summary=f"{'Applied' if is_apply else 'Planned'} {len(applied)} file action(s).",
        )

    async def execute(self, params: SmartFileOrganizerInput) -> SmartFileOrganizerOutput:
        return await asyncio.to_thread(self._run_sync, params)


class WindowsOsControlInput(StrictToolModel):
    """Input schema for WindowsOsControlTool."""

    action: Literal[
        "launch_app",
        "focus_window",
        "tile_window",
        "set_dark_mode",
        "set_do_not_disturb",
        "set_wireless_state",
        "set_audio_output",
        "set_power_plan",
    ]
    target: str = ""
    args: list[str] = Field(default_factory=list)
    enabled: bool = True
    layout: WindowTileLayout = WindowTileLayout.LEFT
    power_plan: PowerPlanMode = PowerPlanMode.BALANCED
    dry_run: bool = True


class WindowsOsControlOutput(StrictToolModel):
    """Output schema for WindowsOsControlTool."""

    action: str
    permission_tier: Literal["Direct", "Ask First"]
    executed: bool
    command: list[str]
    output: str


class WindowsOsControlTool(BaseTool[WindowsOsControlInput, WindowsOsControlOutput]):
    """Windows app launch, window tiling, Dark Mode, DND, wireless, audio, and power control."""

    def __init__(self, controller: WindowsOsController) -> None:
        self._controller = controller
        self._metadata = ToolMetadata(
            name="automation.windows_os_control",
            description=(
                "Control Windows apps, window tiling, Dark Mode, Do Not Disturb, "
                "Wi-Fi/Bluetooth, audio output, and power plans with dry-run previews."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[WindowsOsControlInput]:
        return WindowsOsControlInput

    @property
    def output_model(self) -> type[WindowsOsControlOutput]:
        return WindowsOsControlOutput

    def _run_sync(self, params: WindowsOsControlInput) -> WindowsOsControlOutput:
        if params.action == "launch_app":
            res = self._controller.launch_app(params.target, params.args, dry_run=params.dry_run)
        elif params.action == "focus_window":
            res = self._controller.focus_window(params.target, dry_run=params.dry_run)
        elif params.action == "tile_window":
            res = self._controller.tile_window(params.target, params.layout, dry_run=params.dry_run)
        elif params.action == "set_dark_mode":
            res = self._controller.set_dark_mode(params.enabled, dry_run=params.dry_run)
        elif params.action == "set_do_not_disturb":
            res = self._controller.set_do_not_disturb(params.enabled, dry_run=params.dry_run)
        elif params.action == "set_wireless_state":
            res = self._controller.set_wireless_state(
                params.target,
                params.enabled,
                dry_run=params.dry_run,
            )
        elif params.action == "set_audio_output":
            res = self._controller.set_audio_output(params.target, dry_run=params.dry_run)
        else:
            res = self._controller.set_power_plan(params.power_plan, dry_run=params.dry_run)

        tier: Literal["Direct", "Ask First"] = (
            "Ask First" if res.risk_tier == "Ask First" else "Direct"
        )
        return WindowsOsControlOutput(
            action=res.action,
            permission_tier=tier,
            executed=res.executed,
            command=res.command,
            output=res.output,
        )

    async def execute(self, params: WindowsOsControlInput) -> WindowsOsControlOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ClipboardHistoryInput(StrictToolModel):
    """Input schema for ClipboardHistoryTool."""

    operation: Literal["record", "list", "pin", "transform"]
    text: str = ""
    entry_id: str = ""
    query: str = ""
    pinned: bool = True
    transform_mode: ClipboardTransformMode = ClipboardTransformMode.SUMMARIZE
    target_language: str = "English"


class ClipboardHistoryOutput(StrictToolModel):
    """Output schema for ClipboardHistoryTool."""

    operation: str
    permission_tier: Literal["Direct", "Ask First"] = "Direct"
    entry_id: str | None = None
    entries: list[str] = Field(default_factory=list)
    transformed_text: str = ""


class ClipboardHistoryTool(BaseTool[ClipboardHistoryInput, ClipboardHistoryOutput]):
    """Manage clipboard history and run JSON, email, URL, summary, or translation transforms."""

    def __init__(self, manager: ClipboardHistoryManager) -> None:
        self._manager = manager
        self._metadata = ToolMetadata(
            name="automation.clipboard_history",
            description=(
                "Record, pin, search, and transform clipboard history entries "
                "(format JSON, extract emails/URLs, summarize, or translate)."
            ),
            category=ToolCategory.PRODUCTIVITY,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ClipboardHistoryInput]:
        return ClipboardHistoryInput

    @property
    def output_model(self) -> type[ClipboardHistoryOutput]:
        return ClipboardHistoryOutput

    async def execute(self, params: ClipboardHistoryInput) -> ClipboardHistoryOutput:
        if params.operation == "record":
            entry = self._manager.record(params.text)
            return ClipboardHistoryOutput(
                operation="record",
                entry_id=entry.entry_id,
                entries=[entry.text],
            )
        if params.operation == "pin":
            updated = self._manager.pin(params.entry_id, pinned=params.pinned)
            if updated is None:
                raise ValueError(f"Clipboard entry not found: {params.entry_id}")
            return ClipboardHistoryOutput(
                operation="pin",
                entry_id=updated.entry_id,
                entries=[updated.text],
            )
        if params.operation == "list":
            items = self._manager.list_entries(query=params.query)
            return ClipboardHistoryOutput(
                operation="list",
                entries=[f"{e.entry_id}: {e.text}" for e in items],
            )
        target = params.entry_id or params.text
        transformed = self._manager.transform(
            target,
            params.transform_mode,
            target_language=params.target_language,
        )
        return ClipboardHistoryOutput(
            operation="transform",
            entry_id=params.entry_id or None,
            transformed_text=transformed,
        )


class DeveloperGitCopilotInput(StrictToolModel):
    """Input schema for DeveloperGitCopilotTool."""

    operation: Literal[
        "search_code",
        "summarize_diff",
        "suggest_commit",
        "run_tests",
        "diagnose_traceback",
    ]
    query: str = ""
    regex: bool = False
    extensions: list[str] = Field(default_factory=list)
    max_results: int = Field(default=50, ge=1, le=200)
    diff_text: str = ""
    test_target: str = "tests/unit"
    log_text: str = ""


class DeveloperGitCopilotOutput(StrictToolModel):
    """Output schema for DeveloperGitCopilotTool."""

    operation: str
    permission_tier: Literal["Direct", "Ask First"] = "Direct"
    summary: str
    items: list[str] = Field(default_factory=list)


class DeveloperGitCopilotTool(BaseTool[DeveloperGitCopilotInput, DeveloperGitCopilotOutput]):
    """Code search, PR/diff summaries, commit generation, pytest runs, and log diagnosis."""

    def __init__(self, copilot: DeveloperGitCopilot) -> None:
        self._copilot = copilot
        self._metadata = ToolMetadata(
            name="automation.dev_git_copilot",
            description=(
                "Search local repo code, summarize diffs, suggest Conventional Commits, "
                "run pytest targets, and diagnose stack traces."
            ),
            category=ToolCategory.UTILITY,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            timeout_seconds=120.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[DeveloperGitCopilotInput]:
        return DeveloperGitCopilotInput

    @property
    def output_model(self) -> type[DeveloperGitCopilotOutput]:
        return DeveloperGitCopilotOutput

    def _run_sync(self, params: DeveloperGitCopilotInput) -> DeveloperGitCopilotOutput:
        if params.operation == "search_code":
            hits = self._copilot.search_code(
                params.query,
                regex=params.regex,
                extensions=params.extensions or None,
                max_results=params.max_results,
            )
            return DeveloperGitCopilotOutput(
                operation="search_code",
                summary=f"Found {len(hits)} match(es).",
                items=[f"{h.path.as_posix()}:{h.line_number}: {h.line_text}" for h in hits],
            )
        if params.operation == "summarize_diff":
            diff_summary = self._copilot.summarize_diff(params.diff_text)
            return DeveloperGitCopilotOutput(
                operation="summarize_diff",
                summary=diff_summary.markdown,
                items=diff_summary.files_changed,
            )
        if params.operation == "suggest_commit":
            commit = self._copilot.suggest_commit_message(params.diff_text)
            return DeveloperGitCopilotOutput(
                operation="suggest_commit",
                summary=commit,
                items=[commit],
            )
        if params.operation == "run_tests":
            res = self._copilot.run_tests(params.test_target)
            return DeveloperGitCopilotOutput(
                operation="run_tests",
                summary=(
                    f"exit={res.exit_code} passed={res.passed} "
                    f"failed={res.failed} skipped={res.skipped}"
                ),
                items=res.failed_tests,
            )
        diag = self._copilot.diagnose_traceback(params.log_text)
        loc = f"{diag.source_file}:{diag.line_number}" if diag.source_file else "unknown"
        return DeveloperGitCopilotOutput(
            operation="diagnose_traceback",
            summary=f"{diag.error_type}: {diag.error_message} ({loc})",
            items=diag.hints,
        )

    async def execute(self, params: DeveloperGitCopilotInput) -> DeveloperGitCopilotOutput:
        return await asyncio.to_thread(self._run_sync, params)


class SandboxedCodeRunnerInput(StrictToolModel):
    """Input schema for SandboxedCodeRunnerTool."""

    code: str = Field(min_length=1)
    language: Literal["python", "powershell"] = "python"


class SandboxedCodeRunnerOutput(StrictToolModel):
    """Output schema for SandboxedCodeRunnerTool."""

    language: str
    permission_tier: Literal["Direct", "Ask First"] = "Ask First"
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: float
    chart_files: list[str] = Field(default_factory=list)


class SandboxedCodeRunnerTool(BaseTool[SandboxedCodeRunnerInput, SandboxedCodeRunnerOutput]):
    """Execute Python or PowerShell snippets in an isolated, timeout-bounded sandbox."""

    def __init__(self, runner: SandboxedCodeRunner) -> None:
        self._runner = runner
        self._metadata = ToolMetadata(
            name="automation.sandbox_code_runner",
            description=(
                "Run Python or PowerShell snippets inside an isolated temporary sandbox "
                "with env scrubbing, timeouts, and captured stdout/stderr/charts."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SandboxedCodeRunnerInput]:
        return SandboxedCodeRunnerInput

    @property
    def output_model(self) -> type[SandboxedCodeRunnerOutput]:
        return SandboxedCodeRunnerOutput

    async def execute(self, params: SandboxedCodeRunnerInput) -> SandboxedCodeRunnerOutput:
        result = await asyncio.to_thread(
            self._runner.run,
            params.code,
            language=params.language,
        )
        return SandboxedCodeRunnerOutput(
            language=result.language,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            timed_out=result.timed_out,
            duration_ms=result.duration_ms,
            chart_files=[str(p) for p in result.chart_files],
        )


class SystemHealthGuardInput(StrictToolModel):
    """Input schema for SystemHealthGuardTool."""

    operation: Literal["snapshot_and_evaluate", "cleanup_temp_caches"]
    disk_path: str = "."
    temp_dirs: list[str] = Field(default_factory=list)
    dry_run: bool = True


class SystemHealthGuardOutput(StrictToolModel):
    """Output schema for SystemHealthGuardTool."""

    operation: str
    permission_tier: Literal["Direct", "Ask First"]
    cpu_percent: float = 0.0
    ram_percent: float = 0.0
    disk_used_percent: float = 0.0
    disk_free_gb: float = 0.0
    alerts: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    cleanup_summary: str = ""


class SystemHealthGuardTool(BaseTool[SystemHealthGuardInput, SystemHealthGuardOutput]):
    """Proactive CPU/RAM/disk/battery monitoring and approved-root cache cleanup."""

    def __init__(
        self,
        guard: SystemHealthGuard,
        *,
        allowed_roots: Sequence[str | Path],
    ) -> None:
        self._guard = guard
        self._allowed_roots = tuple(Path(root).resolve() for root in allowed_roots)
        self._metadata = ToolMetadata(
            name="automation.system_health_guard",
            description=(
                "Monitor CPU, RAM, disk, battery, and runaway processes, emitting alerts "
                "and safe approved-root temporary cache cleanup actions."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SystemHealthGuardInput]:
        return SystemHealthGuardInput

    @property
    def output_model(self) -> type[SystemHealthGuardOutput]:
        return SystemHealthGuardOutput

    def _run_sync(self, params: SystemHealthGuardInput) -> SystemHealthGuardOutput:
        temp_paths = tuple(Path(p) for p in params.temp_dirs)
        if params.operation == "snapshot_and_evaluate":
            snap = self._guard.collect_snapshot(params.disk_path)
            report = self._guard.evaluate(snap, temp_dirs=temp_paths)
            return SystemHealthGuardOutput(
                operation=params.operation,
                permission_tier="Direct",
                cpu_percent=snap.cpu_percent,
                ram_percent=snap.ram_percent,
                disk_used_percent=snap.disk_used_percent,
                disk_free_gb=snap.disk_free_gb,
                alerts=[f"[{a.severity.value}] {a.code}: {a.detail}" for a in report.alerts],
                suggestions=[
                    f"[{s.risk_tier}] {s.action_id}: {s.title}" for s in report.suggestions
                ],
            )

        suggestion = CleanupSuggestion(
            action_id="clean_temp_caches",
            title="Clean temporary and build cache directories",
            risk_tier="Ask First",
            estimated_reclaim_mb=0.0,
            target_paths=temp_paths,
        )
        res = self._guard.execute_safe_cleanup(
            suggestion,
            allowed_roots=self._allowed_roots,
            dry_run=params.dry_run,
        )
        return SystemHealthGuardOutput(
            operation=params.operation,
            permission_tier="Direct" if params.dry_run else "Ask First",
            cleanup_summary=(
                f"matched={res['files_matched']} files, "
                f"reclaimed_mb={res['reclaimed_mb']}, executed={bool(res['executed'])}"
            ),
        )

    async def execute(self, params: SystemHealthGuardInput) -> SystemHealthGuardOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_section5_automation_tools(
    approved_directories: Sequence[str | Path],
    *,
    repo_root: str | Path | None = None,
    chart_output_dir: str | Path | None = None,
    file_organizer: SmartFileOrganizer | None = None,
    os_controller: WindowsOsController | None = None,
    clipboard_manager: ClipboardHistoryManager | None = None,
    dev_copilot: DeveloperGitCopilot | None = None,
    sandbox_runner: SandboxedCodeRunner | None = None,
    health_guard: SystemHealthGuard | None = None,
) -> tuple[BaseTool[StrictToolModel, StrictToolModel], ...]:
    """Instantiate all six Section 5 Windows automation tools for ToolRegistry."""
    roots = [Path(d) for d in approved_directories]
    if not roots:
        roots = [Path.cwd()]

    resolved_repo = Path(repo_root) if repo_root is not None else Path.cwd()
    organizer = file_organizer or SmartFileOrganizer(roots)
    controller = os_controller or WindowsOsController(dry_run_default=True)
    clipboard = clipboard_manager or ClipboardHistoryManager()
    copilot = dev_copilot or DeveloperGitCopilot(resolved_repo)
    sandbox = sandbox_runner or SandboxedCodeRunner(chart_output_dir=chart_output_dir)
    guard = health_guard or SystemHealthGuard()

    return (
        SmartFileOrganizerTool(organizer),
        WindowsOsControlTool(controller),
        ClipboardHistoryTool(clipboard),
        DeveloperGitCopilotTool(copilot),
        SandboxedCodeRunnerTool(sandbox),
        SystemHealthGuardTool(guard, allowed_roots=roots),
    )
