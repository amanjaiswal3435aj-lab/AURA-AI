"""PySide6 desktop interface for AURA AI."""

from aura.ui.approval_bridge import DesktopApprovalBridge
from aura.ui.bridge import AsyncBackendBridge, AsyncTaskHandle, ProgressEmitter
from aura.ui.main_window import MainWindow
from aura.ui.runner import run_desktop_app
from aura.ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    ThemeManager,
    ThemeMode,
    ThemePalette,
    build_stylesheet,
    get_palette,
)
from aura.ui.tray import SystemTrayController, create_default_aura_icon
from aura.ui.widgets import (
    ApprovalDialog,
    AutomationDashboardView,
    ChatWorkspace,
    ConversationSidebar,
    DesktopPreferences,
    KnowledgeDashboardView,
    MemoryDashboardView,
    ModelSelectorBar,
    NotificationBanner,
    NotificationItem,
    NotificationManager,
    SettingsPage,
    TaskProgressView,
    ToolHistoryView,
    VoiceBackend,
    VoiceControlsWidget,
    compose_prompt_with_attachments,
    fetch_available_models,
    read_safe_attachment_text,
)
from aura.ui.widgets.integrations_view import IntegrationsView
from aura.ui.widgets.vision_view import VisionView
from aura.ui.widgets.workflow_view import WorkflowView

__all__ = [
    "DARK_PALETTE",
    "LIGHT_PALETTE",
    "ApprovalDialog",
    "AsyncBackendBridge",
    "AsyncTaskHandle",
    "AutomationDashboardView",
    "ChatWorkspace",
    "ConversationSidebar",
    "DesktopApprovalBridge",
    "DesktopPreferences",
    "KnowledgeDashboardView",
    "MainWindow",
    "MemoryDashboardView",
    "ModelSelectorBar",
    "NotificationBanner",
    "NotificationItem",
    "NotificationManager",
    "ProgressEmitter",
    "SettingsPage",
    "SystemTrayController",
    "TaskProgressView",
    "WorkflowView",
    "IntegrationsView",
    "VisionView",
    "ThemeManager",
    "ThemeMode",
    "ThemePalette",
    "ToolHistoryView",
    "VoiceBackend",
    "VoiceControlsWidget",
    "build_stylesheet",
    "compose_prompt_with_attachments",
    "create_default_aura_icon",
    "fetch_available_models",
    "get_palette",
    "read_safe_attachment_text",
    "run_desktop_app",
]
