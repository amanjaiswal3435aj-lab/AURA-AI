"""Modular PySide6 desktop widgets and operational dashboards for AURA AI."""

from aura.ui.widgets.approval_dialog import ApprovalDialog
from aura.ui.widgets.automation_dashboard import AutomationDashboardView
from aura.ui.widgets.chat_workspace import (
    ChatWorkspace,
    compose_prompt_with_attachments,
    read_safe_attachment_text,
)
from aura.ui.widgets.integrations_view import IntegrationsView
from aura.ui.widgets.knowledge_dashboard import KnowledgeDashboardView
from aura.ui.widgets.memory_dashboard import MemoryDashboardView
from aura.ui.widgets.model_selector import ModelSelectorBar, fetch_available_models
from aura.ui.widgets.notifications import (
    NotificationBanner,
    NotificationItem,
    NotificationManager,
)
from aura.ui.widgets.proactive_view import ProactiveDashboardView
from aura.ui.widgets.settings_page import DesktopPreferences, SettingsPage
from aura.ui.widgets.sidebar import ConversationSidebar
from aura.ui.widgets.task_progress_view import TaskProgressView
from aura.ui.widgets.tool_history_view import ToolHistoryView
from aura.ui.widgets.vision_view import VisionView
from aura.ui.widgets.voice_controls import VoiceBackend, VoiceControlsWidget
from aura.ui.widgets.workflow_view import WorkflowView

__all__ = [
    "ApprovalDialog",
    "AutomationDashboardView",
    "ChatWorkspace",
    "ConversationSidebar",
    "DesktopPreferences",
    "KnowledgeDashboardView",
    "MemoryDashboardView",
    "ModelSelectorBar",
    "NotificationBanner",
    "NotificationItem",
    "NotificationManager",
    "ProactiveDashboardView",
    "SettingsPage",
    "TaskProgressView",
    "WorkflowView",
    "IntegrationsView",
    "VisionView",
    "ToolHistoryView",
    "VoiceBackend",
    "VoiceControlsWidget",
    "compose_prompt_with_attachments",
    "fetch_available_models",
    "read_safe_attachment_text",
]
