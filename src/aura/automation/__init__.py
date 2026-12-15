"""Section 5: Deep OS, Desktop & Developer Automation for Windows."""

from aura.automation.dev_copilot import (
    CodeSearchMatch,
    DeveloperGitCopilot,
    DiffSummary,
    SandboxedCodeRunner,
    SandboxResult,
    TestRunSummary,
    TracebackDiagnosis,
)
from aura.automation.file_organizer import (
    CsvCleanReport,
    FileOperationKind,
    PlannedFileAction,
    SmartFileOrganizer,
)
from aura.automation.health_guard import (
    AlertSeverity,
    CleanupSuggestion,
    HealthAlert,
    HealthReport,
    ProcessSample,
    SystemHealthGuard,
    SystemMetricsSnapshot,
)
from aura.automation.os_control import (
    ClipboardEntry,
    ClipboardHistoryManager,
    ClipboardTransformMode,
    OsActionResult,
    PowerPlanMode,
    WindowsOsController,
    WindowTileLayout,
)
from aura.automation.ui_bridge import (
    AutomationUiCoordinator,
    AutomationUiState,
)

__all__ = [
    "AlertSeverity",
    "AutomationUiCoordinator",
    "AutomationUiState",
    "CleanupSuggestion",
    "ClipboardEntry",
    "ClipboardHistoryManager",
    "ClipboardTransformMode",
    "CodeSearchMatch",
    "CsvCleanReport",
    "DeveloperGitCopilot",
    "DiffSummary",
    "FileOperationKind",
    "HealthAlert",
    "HealthReport",
    "OsActionResult",
    "PlannedFileAction",
    "PowerPlanMode",
    "ProcessSample",
    "SandboxResult",
    "SandboxedCodeRunner",
    "SmartFileOrganizer",
    "SystemHealthGuard",
    "SystemMetricsSnapshot",
    "TestRunSummary",
    "TracebackDiagnosis",
    "WindowTileLayout",
    "WindowsOsController",
]
