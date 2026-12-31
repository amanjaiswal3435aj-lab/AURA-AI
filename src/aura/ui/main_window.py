"""Primary PySide6 MainWindow coordinating navigation, chat, dashboards, and tray."""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from aura.agent.audit import AuditRecord
from aura.agent.engine import AgentExecutionResult, AgentProgressEvent
from aura.agent.policy import ApprovalRequest, ExecutionLimits
from aura.automation.health_guard import HealthReport, SystemMetricsSnapshot
from aura.automation.os_control import ClipboardTransformMode
from aura.automation.ui_bridge import AutomationUiCoordinator
from aura.browser.page_watcher import WatchCheckResult, WebPageWatcherService
from aura.conversation.contracts import (
    ConversationMessage,
    ConversationRecord,
    ConversationSearchHit,
)
from aura.conversation.engine import ConversationStreamEvent
from aura.core.config import Settings
from aura.multimodal.ui_bridge import MultimodalUiCoordinator, MultimodalUiState
from aura.multimodal.voice_vision import CaptureMode, RegionBox, ScreenContextSnapshot
from aura.tools.contracts import ToolExecutionStatus, ToolMetadata
from aura.ui.approval_bridge import DesktopApprovalBridge
from aura.ui.bridge import AsyncBackendBridge, AsyncTaskHandle, ProgressEmitter
from aura.ui.controllers import (
    IntegrationsController,
    ProactiveController,
    VisionController,
    WorkflowController,
)
from aura.ui.theme import ThemeManager, ThemeMode
from aura.ui.theme_palette import build_unified_qss
from aura.ui.tray import SystemTrayController, create_default_aura_icon
from aura.ui.widgets.approval_dialog import ApprovalDialog
from aura.ui.widgets.automation_dashboard import AutomationDashboardView
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.command_palette import CommandEntry, CommandPaletteDialog
from aura.ui.widgets.conversation_branches import ConversationBranchStore
from aura.ui.widgets.integrations_view import IntegrationsView
from aura.ui.widgets.knowledge_dashboard import KnowledgeDashboardView
from aura.ui.widgets.memory_dashboard import MemoryDashboardView
from aura.ui.widgets.model_selector import (
    ModelFetchResult,
    ModelSelectorBar,
    fetch_available_models_with_status,
)
from aura.ui.widgets.notifications import (
    NotificationBanner,
    NotificationItem,
    NotificationManager,
)
from aura.ui.widgets.proactive_view import ProactiveDashboardView
from aura.ui.widgets.settings_page import (
    DESKTOP_PREFERENCES_FILENAME,
    DesktopPreferences,
    SettingsPage,
    load_desktop_preferences,
    save_desktop_preferences,
)
from aura.ui.widgets.sidebar import ConversationSidebar
from aura.ui.widgets.slash_commands import PromptTemplateStore
from aura.ui.widgets.studio_chrome import (
    StudioBrandHeader,
    StudioPrimaryNav,
    StudioSidebarFooter,
    StudioTitleBar,
    StudioTopBar,
)
from aura.ui.widgets.studio_inspector import StudioInspectorPane
from aura.ui.widgets.system_tray import AuraSystemTrayController, QuickAskOverlay
from aura.ui.widgets.task_progress_view import TaskProgressView
from aura.ui.widgets.tool_history_view import ToolHistoryView
from aura.ui.widgets.vision_view import VisionView
from aura.ui.widgets.workflow_view import WorkflowView

_NAV_PAGES: tuple[tuple[str, str], ...] = (
    ("chat", "Chat"),
    ("tasks", "Task Progress"),
    ("history", "Tool History"),
    ("memory", "Memory"),
    ("knowledge", "Knowledge"),
    ("automation", "Automation"),
    ("workflows", "Workflows"),
    ("integrations", "Integrations"),
    ("vision", "Vision"),
    ("proactive", "Proactive"),
    ("settings", "Settings"),
)


def format_active_session_target(session_ctx: object) -> str:
    """Return a concise status label for the active browser window or project path."""
    if session_ctx is None:
        return "Target: none"

    parts: list[str] = []
    browser = (
        getattr(session_ctx, "active_browser", None)
        or getattr(session_ctx, "browser_session", None)
        or getattr(session_ctx, "browser", None)
    )
    hwnd = getattr(session_ctx, "active_hwnd", None) or getattr(browser, "hwnd", None)
    query = getattr(session_ctx, "last_search_query", None) or getattr(browser, "last_query", None)
    if hwnd or query:
        browser_label = f"Chrome #{hwnd}" if hwnd else "Chrome"
        if query:
            browser_label = f"{browser_label} ({query})"
        parts.append(browser_label)

    project_path = (
        getattr(session_ctx, "active_project_path", None)
        or getattr(session_ctx, "active_project_dir", None)
        or getattr(session_ctx, "last_touched_file", None)
        or getattr(session_ctx, "active_directory", None)
    )
    if project_path:
        parts.append(f"Dir: {project_path}")

    return "Target: " + " | ".join(parts) if parts else "Target: none"


def reset_active_session_target(session_ctx: object) -> None:
    """Clear active browser/project target state when supported by the session context."""
    if session_ctx is None:
        return
    for method_name in ("clear_active_target", "reset_target", "clear"):
        fn = getattr(session_ctx, method_name, None)
        if callable(fn):
            fn()
            return
    for attr in ("active_hwnd", "last_search_query", "active_project_path", "last_touched_file"):
        if hasattr(session_ctx, attr):
            setattr(session_ctx, attr, None)


class MainWindow(QMainWindow):
    quit_requested = Signal()
    notification_requested = Signal(str, str)
    login_authenticated = Signal(str)
    conversation_updated = Signal(object)
    agent_progress_received = Signal(object)
    agent_run_finished = Signal(object)
    _connectivity_probed = Signal(bool)
    _mode_filter_requested = Signal(object)
    _status_message_requested = Signal(str, int)
    _orb_cadence_received = Signal(float)

    def refresh_active_target_indicator(self) -> None:
        """Sync the compact target label from the current session context."""
        session_ctx = getattr(self, "session_context", None) or getattr(self, "_session_ctx", None)
        summary = format_active_session_target(session_ctx)
        label = getattr(self, "active_target_label", None)
        if label is not None and hasattr(label, "setText"):
            label.setText(summary)

    def on_engine_run_completed(self, *_args: object) -> None:
        """Refresh the active-target indicator after an AgentEngine turn."""
        self.refresh_active_target_indicator()

    def bind_session_context(self, session_ctx: object) -> None:
        """Bind SessionContext and refresh the active-target status indicator."""
        self.session_context = session_ctx
        self.refresh_active_target_indicator()

    def attach_target_controls(self, parent_layout: object) -> object:
        """Mount active_target_label and Reset Target button into parent_layout."""
        from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

        bar = QWidget(self)
        row = QHBoxLayout(bar)
        row.setContentsMargins(8, 2, 8, 2)
        row.setSpacing(8)

        self.active_target_label = QLabel("Target: none", bar)
        self.active_target_label.setObjectName("activeTargetLabel")

        self.reset_target_button = QPushButton("Reset Target", bar)
        self.reset_target_button.setObjectName("resetTargetButton")
        self.reset_target_button.clicked.connect(self.on_reset_active_target_clicked)

        row.addWidget(self.active_target_label, stretch=1)
        row.addWidget(self.reset_target_button)

        if hasattr(parent_layout, "addWidget"):
            parent_layout.addWidget(bar)

        self.refresh_active_target_indicator()
        return bar

    def bind_engine_signals(self, worker: object, *, force: bool = False) -> None:
        """Connect worker/engine completion signals once per worker identity."""
        if worker is None:
            return
        worker_id = id(worker)
        bound_ids = getattr(self, "_bound_engine_signal_ids", None)
        if not isinstance(bound_ids, set):
            bound_ids = set()
            self._bound_engine_signal_ids = bound_ids

        if not force and worker_id in bound_ids:
            return

        connected = False
        for attr in ("finished", "turn_completed", "completed"):
            sig = getattr(worker, attr, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(self.on_engine_run_completed)
                except TypeError:
                    sig.connect(lambda *_args: self.on_engine_run_completed())
                connected = True

        if connected:
            bound_ids.add(worker_id)

    def on_reset_active_target_clicked(self, *, clear_bound_engines: bool = False) -> None:
        """One-click reset for active browser window and project path state."""
        session_ctx = getattr(self, "session_context", None) or getattr(self, "_session_ctx", None)
        if session_ctx is not None:
            clear_active = getattr(session_ctx, "clear_active_target", None)
            clear_browser = getattr(session_ctx, "clear_browser_target", None)
            if callable(clear_active):
                clear_active()
            elif callable(clear_browser):
                clear_browser()
            else:
                if hasattr(session_ctx, "active_hwnd"):
                    session_ctx.active_hwnd = None
                if hasattr(session_ctx, "active_browser_hwnd"):
                    session_ctx.active_browser_hwnd = None
                if hasattr(session_ctx, "active_browser_app"):
                    session_ctx.active_browser_app = None
            if hasattr(session_ctx, "active_project_path"):
                session_ctx.active_project_path = None
            if hasattr(session_ctx, "last_search_query"):
                session_ctx.last_search_query = None

        if clear_bound_engines:
            bound_ids = getattr(self, "_bound_engine_signal_ids", None)
            if isinstance(bound_ids, set):
                bound_ids.clear()

        self.refresh_active_target_indicator()

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        *,
        theme_manager: ThemeManager | None = None,
        approval_bridge: DesktopApprovalBridge | None = None,
        enable_tray: bool = False,
        health_poll_interval_ms: int | None = None,
        health_alert_cooldown_seconds: float | None = None,
        enable_health_polling: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._theme_manager = theme_manager or ThemeManager(ThemeMode.DARK, parent=self)
        self._approval_bridge = approval_bridge or DesktopApprovalBridge(parent=self)
        self._preferences = DesktopPreferences(
            theme_mode=self._theme_manager.mode,
            minimize_to_tray=False,
        )
        self._preferences_path: Path | None = None
        self._enable_tray = enable_tray
        app_obj = getattr(bridge, "application", None)
        app_settings = getattr(app_obj, "settings", None)
        if health_poll_interval_ms is not None:
            if health_poll_interval_ms < 0:
                raise ValueError("health_poll_interval_ms must be non-negative.")
            self._health_poll_interval_ms = int(health_poll_interval_ms)
        elif app_settings is not None and hasattr(app_settings, "health_poll_interval_seconds"):
            self._health_poll_interval_ms = int(
                float(app_settings.health_poll_interval_seconds) * 1000
            )
        else:
            self._health_poll_interval_ms = 60_000
        if health_alert_cooldown_seconds is not None:
            if health_alert_cooldown_seconds < 0.0:
                raise ValueError("health_alert_cooldown_seconds must be non-negative.")
            self._health_alert_cooldown_seconds = float(health_alert_cooldown_seconds)
        elif app_settings is not None and hasattr(app_settings, "health_alert_cooldown_seconds"):
            self._health_alert_cooldown_seconds = float(app_settings.health_alert_cooldown_seconds)
        else:
            self._health_alert_cooldown_seconds = 300.0
        if enable_health_polling is not None:
            self._enable_health_polling = bool(enable_health_polling)
        else:
            env_name = getattr(app_settings, "environment", None)
            self._enable_health_polling = (
                self._health_poll_interval_ms > 0 and env_name != "testing"
            )
        raw_watcher_interval = getattr(app_settings, "web_watcher_poll_interval_seconds", 60.0)
        try:
            watcher_interval_sec = max(0.0, float(raw_watcher_interval))
        except TypeError, ValueError:
            watcher_interval_sec = 60.0
        self._web_watcher_poll_interval_ms = int(watcher_interval_sec * 1000)
        self._web_watcher_paused = False
        self._web_watcher_in_flight = False
        self._web_watcher_task_handle: Any = None
        self._web_watcher_alert_sink: Callable[[str, str, bool], None] | None = None
        self._web_watcher_last_results: tuple[WatchCheckResult, ...] = ()
        self._section7_runner: Any = None
        self._follow_up_tracker: Any = None
        self._hybrid_router: Any = None
        self._mcp_registry: Any = None
        self._messaging_bridge: Any = None
        self._notes_connector: Any = None
        self._mail_client: Any = None
        self._telegram_transport: Any = None
        self._notes_vault_dir: Path | None = None
        self._notes_vault_target: str = "obsidian"
        self._section8_poll_interval_ms: int = 30_000
        self._telegram_poll_in_flight: bool = False
        self._telegram_poll_task_handle: Any = None
        self._vault_sync_in_flight: bool = False
        self._vault_sync_task_handle: Any = None
        self._mail_triage_in_flight: bool = False
        self._mail_triage_task_handle: Any = None
        self._mail_triage_fetch_limit: int = 10
        self._notified_urgent_mail_ids: set[str] = set()
        self._section8_alert_sink: Callable[[str, str], None] | None = None
        self._preferences = DesktopPreferences(
            theme_mode=self._preferences.theme_mode,
            default_workspace_mode=self._preferences.default_workspace_mode,
            notifications_enabled=self._preferences.notifications_enabled,
            minimize_to_tray=self._preferences.minimize_to_tray,
            health_poll_interval_seconds=self._health_poll_interval_ms / 1000.0,
            health_alert_cooldown_seconds=self._health_alert_cooldown_seconds,
        )
        self._force_closing = False

        self._active_conversation_id: UUID | None = None
        self._active_session_id: UUID | None = None
        self._active_task_handle: AsyncTaskHandle | None = None
        self._active_approval_dialog: ApprovalDialog | None = None
        self._page_widgets: dict[str, QWidget] = {}
        self._page_keys: list[str] = []

        self.setWindowTitle("AURA AI — Studio Workspace")
        self.setWindowIcon(create_default_aura_icon())
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(1440, max(1060, avail.width() - 60))
            target_h = min(860, max(620, avail.height() - 60))
            self.resize(target_w, target_h)
            self.move(
                avail.x() + max(0, (avail.width() - target_w) // 2),
                avail.y() + max(0, (avail.height() - target_h) // 2),
            )
        else:
            self.resize(1380, 840)

        self._tray = SystemTrayController(parent=self)
        self._build_ui()
        self._workflow_controller = WorkflowController(
            self._bridge,
            self._workflow_view,
            self._approval_bridge,
            on_error=self._show_error,
            on_status=self._show_status_message,
        )
        self._integrations_controller = IntegrationsController(
            self._bridge,
            self._integrations_view,
            on_error=self._show_error,
        )
        self._vision_controller = VisionController(
            self._bridge,
            self._vision_view,
            on_error=self._show_error,
        )
        self._proactive_controller = ProactiveController(
            self._bridge,
            self._proactive_view,
            on_error=self._show_error,
            on_status=self._show_status_message,
        )
        self._connect_signals()
        self._theme_manager.set_theme(self._theme_manager.mode, target=self)
        self._model_bar.set_theme_label(self._theme_manager.mode.value)
        if self._enable_tray:
            self._tray.show()

    @property
    def bridge(self) -> AsyncBackendBridge:
        """Return the AsyncBackendBridge backing this window."""
        return self._bridge

    @property
    def theme_manager(self) -> ThemeManager:
        """Return active ThemeManager."""
        return self._theme_manager

    @property
    def approval_bridge(self) -> DesktopApprovalBridge:
        """Return thread-safe DesktopApprovalBridge."""
        return self._approval_bridge

    @property
    def active_approval_dialog(self) -> ApprovalDialog | None:
        """Return the currently open modeless ApprovalDialog, if any."""
        return self._active_approval_dialog

    @property
    def sidebar(self) -> ConversationSidebar:
        """Return the ConversationSidebar widget."""
        return self._sidebar

    @property
    def chat_workspace(self) -> ChatWorkspace:
        """Return the ChatWorkspace widget."""
        return self._chat_workspace

    @property
    def model_bar(self) -> ModelSelectorBar:
        """Return the top ModelSelectorBar widget."""
        return self._model_bar

    @property
    def task_progress_view(self) -> TaskProgressView:
        """Return the TaskProgressView dashboard."""
        return self._task_progress_view

    @property
    def tool_history_view(self) -> ToolHistoryView:
        """Return the ToolHistoryView dashboard."""
        return self._tool_history_view

    @property
    def memory_dashboard(self) -> MemoryDashboardView:
        """Return the MemoryDashboardView dashboard."""
        return self._memory_dashboard

    @property
    def integrations_view(self) -> IntegrationsView:
        """Return the Phase 13 external integrations dashboard widget."""
        return self._integrations_view

    @property
    def vision_view(self) -> VisionView:
        """Return the Phase 14 multimodal intelligence dashboard widget."""
        return self._vision_view

    @property
    def proactive_view(self) -> ProactiveDashboardView:
        """Return the Phase 15 proactive assistant dashboard widget."""
        return self._proactive_view

    @property
    def knowledge_dashboard(self) -> KnowledgeDashboardView:
        """Return the KnowledgeDashboardView dashboard."""
        return self._knowledge_dashboard

    @property
    def automation_dashboard(self) -> AutomationDashboardView:
        """Return the AutomationDashboardView dashboard."""
        return self._automation_dashboard

    @property
    def workflow_view(self) -> WorkflowView:
        """Return the Phase 12 autonomous workflows dashboard widget."""
        return self._workflow_view

    @property
    def settings_page(self) -> SettingsPage:
        """Return the SettingsPage view."""
        return self._settings_page

    @property
    def notification_manager(self) -> NotificationManager:
        """Return the in-app and tray NotificationManager."""
        return self._notification_manager

    @property
    def tray_controller(self) -> SystemTrayController:
        """Return the SystemTrayController."""
        return self._tray

    @property
    def active_conversation_id(self) -> UUID | None:
        """Return currently open conversation UUID, if any."""
        return self._active_conversation_id

    @property
    def studio_top_bar(self) -> StudioTopBar:
        """Return the top Studio title bar widget."""
        return self._studio_top_bar

    @property
    def studio_inspector(self) -> StudioInspectorPane:
        """Return the right-hand Live Agent & Approval inspector pane."""
        return self._studio_inspector

    @property
    def studio_brand_header(self) -> StudioBrandHeader:
        """Return the left-pane Studio brand header."""
        return self._studio_brand_header

    @property
    def studio_sidebar_footer(self) -> StudioSidebarFooter:
        """Return the left-pane Studio Settings, Ollama & user profile footer."""
        return self._studio_sidebar_footer

    def _update_studio_nav_badges(
        self,
        *,
        chats: int | None = None,
        knowledge_docs: int | None = None,
        memories: int | None = None,
        workflows: int | None = None,
        integrations: int | None = None,
    ) -> None:
        """Update live numeric pill badges in the left Studio navigation rail."""
        nav = getattr(self, "_studio_primary_nav", None)
        if nav is not None and hasattr(nav, "set_badge_counts"):
            nav.set_badge_counts(
                chats=chats,
                knowledge_docs=knowledge_docs,
                memories=memories,
                workflows=workflows,
                integrations=integrations,
            )

    def refresh_studio_nav_badges(self) -> AsyncTaskHandle | None:
        """Hydrate left-rail Studio badges from Knowledge, Memory & Workflows."""
        if not self._is_bridge_available():
            return None

        async def _collect(_emit: ProgressEmitter) -> dict[str, int]:
            app = self._bridge.application
            counts: dict[str, int] = {}
            try:
                ks = getattr(app, "knowledge_service", None)
                if ks is not None:
                    k_stats = await ks.get_stats()
                    doc_cnt = getattr(k_stats, "document_count", None)
                    if doc_cnt is None:
                        docs = await ks.list_documents(limit=500)
                        doc_cnt = len(docs)
                    counts["knowledge_docs"] = int(doc_cnt)
            except Exception as exc:
                logging.getLogger(__name__).debug("UI probe skipped: %s", exc)
            try:
                ms = getattr(app, "memory_service", None)
                if ms is not None:
                    m_stats = await ms.get_stats()
                    mem_cnt = getattr(m_stats, "total_memories", None)
                    if mem_cnt is None:
                        mem_cnt = getattr(m_stats, "active_count", None)
                    if mem_cnt is None:
                        mem_cnt = getattr(m_stats, "total_count", None)
                    if mem_cnt is None:
                        recs = await ms.list_memories(limit=500)
                        mem_cnt = len(recs)
                    counts["memories"] = int(mem_cnt)
            except Exception as exc:
                logging.getLogger(__name__).debug("UI probe skipped: %s", exc)
            try:
                we = getattr(app, "workflow_engine", None)
                if we is not None and getattr(we, "is_started", False):
                    runs = await we.list_runs(limit=50)
                    counts["workflows"] = len(runs)
            except Exception as exc:
                logging.getLogger(__name__).debug("UI probe skipped: %s", exc)
            try:
                im = getattr(app, "integration_manager", None)
                if im is not None:
                    conns = im.list_connections()
                    connected = sum(
                        1
                        for c in conns
                        if str(getattr(getattr(c, "status", None), "value", "")) == "connected"
                    )
                    counts["integrations"] = connected
            except Exception as exc:
                logging.getLogger(__name__).debug("UI probe skipped: %s", exc)
            return counts

        def _apply(payload: object) -> None:
            if isinstance(payload, dict):
                self._update_studio_nav_badges(
                    knowledge_docs=payload.get("knowledge_docs"),
                    memories=payload.get("memories"),
                    workflows=payload.get("workflows"),
                    integrations=payload.get("integrations"),
                )

        return self._bridge.submit(
            _collect,
            on_succeeded=_apply,
            on_failed=lambda _err: None,
        )

    def _toggle_maximize_window(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _cycle_connectivity_mode(self) -> None:
        combo = getattr(self, "_connectivity_mode_combo", None)
        if combo is not None and combo.count() > 0:
            next_idx = (combo.currentIndex() + 1) % combo.count()
            combo.setCurrentIndex(next_idx)

    def _sync_studio_model_pills(self) -> None:
        key = self._model_bar.selected_model_key
        if key is not None:
            provider, _model_id = key
            short_prov = "Ollama" if provider.lower() == "ollama" else "Cloud API"
            self._studio_sidebar_footer.set_ollama_status(
                f"{short_prov} Connected",
                connected=True,
            )

    def _on_delete_active_chat_clicked(self) -> None:
        if self._active_conversation_id is not None:
            self.delete_conversation(self._active_conversation_id)

    def _open_workspace_tools_menu(self) -> None:
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        extra_pages = (
            ("Automation & Tools", "automation"),
            ("Tool History / Audit Log", "history"),
            ("Task Progress", "tasks"),
            ("External Integrations", "integrations"),
            ("Proactive Scheduler", "proactive"),
            ("Multimodal Vision", "vision"),
            ("Settings", "settings"),
        )
        for label, key in extra_pages:
            act = menu.addAction(label)
            act.triggered.connect(lambda _checked=False, k=key: self.select_page(k))
        menu.addSeparator()
        act_canvas = menu.addAction("Toggle Canvas Editor (Ctrl+Shift+E)")
        act_canvas.triggered.connect(self.toggle_canvas_pane)
        act_voice = menu.addAction("Toggle Voice Controls Bar")
        act_voice.triggered.connect(
            lambda: self._chat_workspace.voice_controls.setVisible(
                not self._chat_workspace.voice_controls.isVisible()
            )
        )
        act_cmd = menu.addAction("Command Palette (Ctrl+K)")
        act_cmd.triggered.connect(self.open_command_palette)
        menu.exec(QCursor.pos())

    def _refresh_studio_tools_snapshot(self) -> None:
        """Populate the Studio Inspector tool count from the registered ToolRegistry."""
        inspector = getattr(self, "_studio_inspector", None)
        if inspector is None:
            return
        app_obj = getattr(self._bridge, "application", None)
        registry = getattr(app_obj, "tool_registry", None)
        if registry is None or not hasattr(registry, "list_metadata"):
            return
        try:
            metas = list(registry.list_metadata())
            policy_engine = getattr(app_obj, "policy_engine", None)
            rows: list[tuple[ToolMetadata, str]] = []
            for meta in metas:
                label = "ask-first" if getattr(meta, "side_effects", False) else "auto"
                if policy_engine is not None and hasattr(policy_engine, "preview_policy"):
                    try:
                        label = str(policy_engine.preview_policy(meta))
                    except Exception as exc:
                        logging.getLogger(__name__).debug("UI probe skipped: %s", exc)
                rows.append((meta, label))
            inspector.set_registered_tools(rows)
        except Exception:
            return

    def _update_studio_context_meter(self) -> None:
        """Update titlebar session summary and estimate active token context."""
        top_bar = getattr(self, "_studio_top_bar", None)
        if top_bar is None:
            return
        try:
            plain = self._chat_workspace.transcript_plain_text()
            est_tokens = max(0, len(plain) // 4)
            app_obj = getattr(self._bridge, "application", None)
            settings = getattr(app_obj, "settings", None)
            max_ctx = int(getattr(settings, "conversation_max_context_tokens", 4096) or 4096)
            top_bar.set_context_usage(est_tokens, max_ctx)
        except Exception:
            return

    def _refresh_studio_telemetry(self) -> None:
        """Refresh lightweight CPU/RAM telemetry for tooltips and Tools drawer."""
        footer = getattr(self, "_studio_sidebar_footer", None)
        inspector = getattr(self, "_studio_inspector", None)
        if footer is None and inspector is None:
            return
        try:
            import psutil

            cpu = float(psutil.cpu_percent(interval=None))
            ram_gb = float(psutil.virtual_memory().used) / (1024.0**3)
            if footer is not None:
                footer.set_system_telemetry(cpu, ram_gb)
            if inspector is not None:
                inspector.set_health_metrics(cpu_percent=cpu, ram_gb=ram_gb)
        except Exception:
            return

    def _build_ui(self) -> None:
        from PySide6.QtWidgets import QSizeGrip

        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinMaxButtonsHint
        )

        central = QWidget()
        root_vbox = QVBoxLayout(central)
        root_vbox.setContentsMargins(0, 0, 0, 0)
        root_vbox.setSpacing(0)

        # Full-width 34px frameless Studio Title Bar
        self._studio_title_bar = StudioTitleBar(central)
        root_vbox.addWidget(self._studio_title_bar)

        # --- LEFT PANE (Brand + Emerald New Chat + 7-Item Badged Nav + Threads + Footer) ---
        self._studio_left_pane = QFrame(central)
        self._studio_left_pane.setObjectName("studioLeftPane")
        self._studio_left_pane.setMinimumWidth(226)
        self._studio_left_pane.setMaximumWidth(280)
        left_layout = QVBoxLayout(self._studio_left_pane)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)
        # keep composer actions aligned

        self._studio_brand_header = StudioBrandHeader(self._studio_left_pane)
        left_layout.addWidget(self._studio_brand_header)

        self._studio_primary_nav = StudioPrimaryNav(self._studio_left_pane)
        left_layout.addWidget(self._studio_primary_nav)

        nav_sep = QFrame(self._studio_left_pane)
        nav_sep.setFrameShape(QFrame.Shape.HLine)
        nav_sep.setFixedHeight(1)
        left_layout.addWidget(nav_sep)

        self._nav_list = QListWidget(self._studio_left_pane)
        self._nav_list.setVisible(False)
        left_layout.addWidget(self._nav_list)

        self._sidebar = ConversationSidebar(self._studio_left_pane)
        if hasattr(self._sidebar, "set_studio_mode"):
            self._sidebar.set_studio_mode(True)
        left_layout.addWidget(self._sidebar, 1)

        self._studio_sidebar_footer = StudioSidebarFooter(parent=self._studio_left_pane)
        left_layout.addWidget(self._studio_sidebar_footer)

        # --- RIGHT AREA (50px Top Command Bar spanning Center + Inspector panes) ---
        main_col = QWidget(central)
        main_col_layout = QVBoxLayout(main_col)
        main_col_layout.setContentsMargins(0, 0, 0, 0)
        main_col_layout.setSpacing(0)

        self._studio_top_bar = StudioTopBar(main_col)
        self._connectivity_mode = getattr(self, "_connectivity_mode", "auto")
        self._studio_top_bar.mount_connectivity_selector(self._build_connectivity_mode_selector())
        if hasattr(self, "attach_target_controls"):
            self.attach_target_controls(self._studio_top_bar.target_layout)
        main_col_layout.addWidget(self._studio_top_bar)

        self._notification_banner = NotificationBanner()
        self._notification_manager = NotificationManager(
            self._notification_banner,
            enabled=self._preferences.notifications_enabled,
            parent=self,
        )
        main_col_layout.addWidget(self._notification_banner)

        self._model_bar = ModelSelectorBar()
        import threading as _ollama_threading

        self._active_ollama_model: str | None = None
        self._ollama_switch_seq: int = 0
        self._ollama_op_lock = _ollama_threading.Lock()
        from PySide6.QtWidgets import QApplication

        qt_app = QApplication.instance()
        if qt_app is not None and not getattr(self, "_ollama_exit_hooked", False):
            self._ollama_exit_hooked = True
            qt_app.aboutToQuit.connect(self._unload_ollama_on_exit)
        if hasattr(self._model_bar, "set_compact_mode"):
            self._model_bar.set_compact_mode(True)

        self._pages = QStackedWidget()
        self._chat_workspace = ChatWorkspace()
        if hasattr(self._chat_workspace, "mount_model_bar"):
            self._chat_workspace.mount_model_bar(self._model_bar)
        self._task_progress_view = TaskProgressView()
        self._tool_history_view = ToolHistoryView()
        self._memory_dashboard = MemoryDashboardView()
        self._knowledge_dashboard = KnowledgeDashboardView()
        self._automation_dashboard = AutomationDashboardView()
        self._workflow_view = WorkflowView()
        self._integrations_view = IntegrationsView()
        self._vision_view = VisionView()
        self._proactive_view = ProactiveDashboardView()
        self._settings_page = SettingsPage(initial_preferences=self._preferences)

        page_map: dict[str, QWidget] = {
            "chat": self._chat_workspace,
            "tasks": self._task_progress_view,
            "history": self._tool_history_view,
            "memory": self._memory_dashboard,
            "knowledge": self._knowledge_dashboard,
            "automation": self._automation_dashboard,
            "workflows": self._workflow_view,
            "integrations": self._integrations_view,
            "vision": self._vision_view,
            "proactive": self._proactive_view,
            "settings": self._settings_page,
        }

        for key, title in _NAV_PAGES:
            item = QListWidgetItem(title)
            item.setData(int(Qt.ItemDataRole.UserRole), key)
            self._nav_list.addItem(item)
            self._page_keys.append(key)
            widget = page_map[key]
            self._page_widgets[key] = widget
            self._pages.addWidget(widget)

        self._nav_list.setCurrentRow(0)

        self._studio_inspector = StudioInspectorPane(main_col)

        self._workspace_splitter = QSplitter(Qt.Orientation.Horizontal, main_col)
        self._workspace_splitter.setChildrenCollapsible(False)
        self._workspace_splitter.addWidget(self._pages)
        self._workspace_splitter.addWidget(self._studio_inspector)
        self._workspace_splitter.setStretchFactor(0, 1)
        self._workspace_splitter.setStretchFactor(1, 0)
        self._workspace_splitter.setSizes([770, 365])
        main_col_layout.addWidget(self._workspace_splitter, 1)

        self._root_studio_splitter = QSplitter(Qt.Orientation.Horizontal, central)
        self._root_studio_splitter.setChildrenCollapsible(False)
        self._root_studio_splitter.addWidget(self._studio_left_pane)
        self._root_studio_splitter.addWidget(main_col)
        self._root_studio_splitter.setStretchFactor(0, 0)
        self._root_studio_splitter.setStretchFactor(1, 1)
        self._root_studio_splitter.setSizes([240, 1140])
        root_vbox.addWidget(self._root_studio_splitter, 1)

        grip_row = QHBoxLayout()
        grip_row.setContentsMargins(0, 0, 0, 0)
        grip_row.addStretch(1)
        self._size_grip = QSizeGrip(central)
        self._size_grip.setFixedSize(12, 12)
        grip_row.addWidget(self._size_grip)
        root_vbox.addLayout(grip_row)

        self.setCentralWidget(central)
        status_bar = QStatusBar()
        status_bar.showMessage("Ready")
        status_bar.setVisible(False)
        self.setStatusBar(status_bar)

        self._refresh_studio_tools_snapshot()
        self._refresh_studio_telemetry()

        app_obj = getattr(self._bridge, "application", None)
        app_settings = getattr(app_obj, "settings", None)
        env_name = getattr(app_settings, "environment", None)
        self._studio_telemetry_timer = QTimer(self)
        self._studio_telemetry_timer.setInterval(5000)
        self._studio_telemetry_timer.timeout.connect(self._refresh_studio_telemetry)
        if env_name != "testing":
            self._studio_telemetry_timer.start()

    def _connect_signals(self) -> None:
        self._nav_list.currentRowChanged.connect(self._on_nav_changed)
        self._mode_filter_requested.connect(
            self._apply_mode_and_filter_models,
            Qt.ConnectionType.QueuedConnection,
        )
        self._status_message_requested.connect(
            self._apply_status_message,
            Qt.ConnectionType.QueuedConnection,
        )
        self._model_bar.model_selected.connect(self._on_model_selected)
        self._model_bar.refresh_requested.connect(lambda: self.refresh_models(refresh=True))
        self._model_bar.theme_toggle_requested.connect(self._on_toggle_theme)

        self._sidebar.new_conversation_requested.connect(self.create_new_conversation)
        self._sidebar.conversation_selected.connect(self.load_conversation)
        self._sidebar.delete_conversation_requested.connect(self.delete_conversation)
        self._sidebar.conversation_renamed.connect(self._on_sidebar_conversation_renamed)
        self._sidebar.conversation_meta_changed.connect(self._on_sidebar_conversation_meta_changed)
        self._sidebar.search_requested.connect(self.search_conversations)

        self._chat_workspace.send_requested.connect(self._on_send_requested)
        self._chat_workspace.cancel_requested.connect(self.cancel_active_task)
        self._chat_workspace.attachment_error.connect(self._show_error)
        self._chat_workspace.voice_controls.push_to_talk_pressed.connect(self._on_voice_ptt_pressed)
        self._chat_workspace.voice_controls.push_to_talk_released.connect(
            self._on_voice_ptt_released
        )
        self._chat_workspace.voice_controls.interrupt_requested.connect(self._on_voice_interrupt)
        self._chat_workspace.voice_controls.microphone_selected.connect(
            self._on_voice_microphone_selected
        )
        self._chat_workspace.voice_controls.voice_selected.connect(self._on_voice_selected)
        self._chat_workspace.voice_controls.vad_toggled.connect(self._on_voice_vad_toggled)
        self._chat_workspace.voice_controls.wake_word_toggled.connect(
            self._on_voice_wake_word_toggled
        )

        self._studio_brand_header.new_chat_requested.connect(self.create_new_conversation)
        self._studio_primary_nav.page_selected.connect(self.select_page)
        self._studio_title_bar.minimize_requested.connect(self.showMinimized)
        self._studio_title_bar.maximize_requested.connect(self._toggle_maximize_window)
        self._studio_title_bar.close_requested.connect(self.close)
        self._studio_top_bar.search_clicked.connect(self.open_command_palette)
        self._studio_sidebar_footer.settings_requested.connect(lambda: self.select_page("settings"))
        self._chat_workspace.screen_capture_requested.connect(self._on_tray_ask_about_screen)
        self._studio_sidebar_footer.theme_toggle_requested.connect(self._on_toggle_theme)
        self._studio_inspector.stop_requested.connect(self.cancel_active_task)
        self._studio_inspector.health_check_requested.connect(self._on_tray_health_check)
        self._chat_workspace.delete_active_requested.connect(self._on_delete_active_chat_clicked)
        self._chat_workspace.more_tools_requested.connect(self._open_workspace_tools_menu)
        self._chat_workspace.model_menu_requested.connect(self._model_bar.open_model_popup)
        self._model_bar.model_selected.connect(lambda _p, _m: self._sync_studio_model_pills())
        self._model_bar.models_updated.connect(self._sync_studio_model_pills)
        if hasattr(self, "_workflow_controller") and hasattr(
            self._workflow_controller, "set_count_callback"
        ):
            self._workflow_controller.set_count_callback(
                lambda count: self._update_studio_nav_badges(workflows=count)
            )
        if hasattr(self, "_integrations_controller") and hasattr(
            self._integrations_controller, "set_count_callback"
        ):
            self._integrations_controller.set_count_callback(
                lambda count: self._update_studio_nav_badges(integrations=count)
            )

        self.agent_progress_received.connect(self._task_progress_view.update_progress)
        self.agent_progress_received.connect(self._studio_inspector.update_progress)
        self.agent_run_finished.connect(self._task_progress_view.set_result)
        self.agent_run_finished.connect(self._studio_inspector.set_result)
        self.agent_run_finished.connect(lambda _res: self.refresh_tool_history())

        self._tool_history_view.refresh_requested.connect(self._on_tool_history_filter)
        self._memory_dashboard.refresh_requested.connect(self.refresh_memory_dashboard)
        self._memory_dashboard.search_requested.connect(self.search_memory_dashboard)
        self._memory_dashboard.memory_filter_requested.connect(self.filter_memory_items)
        self._memory_dashboard.memory_add_requested.connect(self.create_memory_item)
        self._memory_dashboard.memory_edit_requested.connect(self.update_memory_item)
        self._memory_dashboard.memory_review_requested.connect(self.review_memory_item)
        self._memory_dashboard.memory_delete_requested.connect(self.delete_memory_item)
        self._memory_dashboard.memory_export_requested.connect(self.export_memory_items)
        self._knowledge_dashboard.refresh_requested.connect(self.refresh_knowledge_dashboard)
        self._connect_workflow_signals()
        self._integrations_view.refresh_requested.connect(self.refresh_integrations_view)
        self._integrations_view.router_cloud_toggled.connect(self._on_section8_router_cloud_toggled)
        self._integrations_view.allow_sender_requested.connect(
            self._on_section8_allow_sender_requested
        )
        self._integrations_view.connect_requested.connect(self.connect_integration)
        self._integrations_view.disconnect_requested.connect(self.disconnect_integration)
        self._vision_view.refresh_requested.connect(self.refresh_vision_view)
        self._vision_view.analyze_requested.connect(self.analyze_multimodal_from_ui)
        self._vision_view.approve_fix_requested.connect(self.approve_multimodal_fix)
        self._proactive_view.refresh_requested.connect(self.refresh_proactive_view)
        self._proactive_view.scheduler_pause_requested.connect(self.pause_proactive_scheduler)
        self._proactive_view.scheduler_resume_requested.connect(self.resume_proactive_scheduler)
        self._proactive_view.tick_requested.connect(self.tick_proactive_scheduler)
        self._proactive_view.schedule_task_requested.connect(self.schedule_proactive_task_from_ui)
        self._proactive_view.task_action_requested.connect(self.manage_proactive_task_from_ui)
        self._proactive_view.notification_action_requested.connect(
            self.update_proactive_notification_from_ui
        )
        self._knowledge_dashboard.index_directory_requested.connect(
            self._on_knowledge_index_directory
        )
        self._knowledge_dashboard.search_requested.connect(self._on_knowledge_search)
        self._knowledge_dashboard.ask_requested.connect(self._on_knowledge_ask)
        self._knowledge_dashboard.delete_document_requested.connect(
            self._on_knowledge_delete_document
        )
        self._automation_dashboard.refresh_requested.connect(self.refresh_automation_dashboard)
        self._automation_dashboard.run_task_requested.connect(self._launch_from_automation)

        self._settings_page.preferences_applied.connect(self._apply_preferences)
        self._approval_bridge.approval_requested.connect(self._on_approval_requested)
        self.notification_requested.connect(self._handle_notification_request)
        self._notification_manager.notification_emitted.connect(self._forward_to_tray)

        self._tray.restore_requested.connect(self.restore_from_tray)
        self._tray.new_chat_requested.connect(self._tray_new_chat)
        self._tray.toggle_theme_requested.connect(self._on_toggle_theme)
        self._tray.quit_requested.connect(self.force_quit)

        self._init_prompt_templates()
        self._init_conversation_branches()
        self._init_system_tray_and_quick_ask()
        self._setup_command_palette_shortcut()
        self._sync_theme_to_widgets()
        if hasattr(self._sidebar, "attach_file_requested"):
            self._sidebar.attach_file_requested.connect(self._chat_workspace.open_attachment_dialog)
        if hasattr(self._chat_workspace, "run_in_sandbox_requested"):
            self._chat_workspace.run_in_sandbox_requested.connect(
                self._on_run_code_in_sandbox_requested
            )

    def set_page(self, page_key: str, widget: QWidget) -> None:
        """Replace a navigation page widget cleanly by key."""
        if page_key not in self._page_widgets:
            raise KeyError(f"Unknown navigation page '{page_key}'.")
        old_widget = self._page_widgets[page_key]
        idx = self._pages.indexOf(old_widget)
        self._pages.removeWidget(old_widget)
        old_widget.deleteLater()
        self._pages.insertWidget(idx, widget)
        self._page_widgets[page_key] = widget
        if self._nav_list.currentRow() == idx:
            self._pages.setCurrentIndex(idx)

    def select_page(self, page_key: str) -> None:
        """Navigate to one page by key."""
        if page_key in self._page_keys:
            idx = self._page_keys.index(page_key)
            self._nav_list.setCurrentRow(idx)

    def _on_nav_changed(self, row: int) -> None:
        if 0 <= row < self._pages.count():
            self._pages.setCurrentIndex(row)
            key = self._page_keys[row]
            if hasattr(self, "_studio_primary_nav"):
                self._studio_primary_nav.set_active_page(key)
            if self._bridge.is_running:
                if key == "history":
                    self.refresh_tool_history()
                elif key == "memory":
                    self.refresh_memory_dashboard()
                elif key == "knowledge":
                    self.refresh_knowledge_dashboard()
                elif key == "automation":
                    self.refresh_automation_dashboard()
                elif key == "workflows":
                    self.refresh_workflow_runs()
                elif key == "integrations":
                    self.refresh_integrations_view()
                elif key == "vision":
                    self.refresh_vision_view()
                elif key == "proactive":
                    self.refresh_proactive_view()
                elif key == "settings":
                    self._sync_prompting_settings()

    def _on_toggle_theme(self) -> None:
        new_mode = self._theme_manager.toggle(target=self)
        self._model_bar.set_theme_label(new_mode.value)
        self._settings_page.sync_theme_mode(new_mode)
        self._preferences = DesktopPreferences(
            theme_mode=new_mode,
            default_workspace_mode=self._preferences.default_workspace_mode,
            notifications_enabled=self._preferences.notifications_enabled,
            minimize_to_tray=self._preferences.minimize_to_tray,
            health_poll_interval_seconds=self._preferences.health_poll_interval_seconds,
            health_alert_cooldown_seconds=self._preferences.health_alert_cooldown_seconds,
            active_window_perception_enabled=(self._preferences.active_window_perception_enabled),
        )
        self._persist_preferences(self._preferences)
        self.statusBar().showMessage(f"Switched to {new_mode.value} theme", 3000)
        self._sync_theme_to_widgets()

    def _persist_preferences(self, prefs: DesktopPreferences) -> None:
        if self._preferences_path is None:
            return
        try:
            save_desktop_preferences(self._preferences_path, prefs)
        except OSError as exc:
            self.statusBar().showMessage(f"Failed to save preferences: {exc}", 5000)

    def _apply_preferences_runtime(self, prefs: DesktopPreferences) -> None:
        self._preferences = prefs
        self._theme_manager.set_theme(prefs.theme_mode, target=self)
        self._model_bar.set_theme_label(prefs.theme_mode.value)
        self._chat_workspace.set_mode(prefs.default_workspace_mode)
        self._notification_manager.set_enabled(prefs.notifications_enabled)
        if hasattr(self, "_automation_coordinator"):
            self.set_health_alert_cooldown(prefs.health_alert_cooldown_seconds)
        if hasattr(self, "_health_poll_timer"):
            interval_ms = int(round(max(0.0, prefs.health_poll_interval_seconds) * 1000.0))
            self.set_health_poll_interval(interval_ms)
            if (
                interval_ms > 0
                and self._enable_health_polling
                and not self._health_poll_timer.isActive()
            ):
                self.start_health_polling(interval_ms)
        self._settings_page.set_preferences(prefs)
        self._sync_theme_to_widgets()

    def _apply_preferences(self, prefs: object) -> None:
        if not isinstance(prefs, DesktopPreferences):
            return
        self._apply_preferences_runtime(prefs)
        self._persist_preferences(prefs)
        self.statusBar().showMessage("Desktop preferences updated", 3000)
        if prefs.notifications_enabled:
            self._notification_manager.notify(
                "Preferences Saved",
                f"Theme={prefs.theme_mode.value}, mode={prefs.default_workspace_mode}",
            )

    def _handle_notification_request(self, title: str, message: str) -> None:
        self._notification_manager.notify(title, message)

    def _forward_to_tray(self, item: object) -> None:
        if getattr(self, "_force_closing", False):
            return
        tray = getattr(self, "_tray", None)
        if tray is not None and isinstance(item, NotificationItem):
            try:
                tray.show_message(item.title, item.message)
            except RuntimeError:
                logging.getLogger(__name__).debug(
                    "Tray notification skipped: Qt object deleted", exc_info=True
                )

    def _on_approval_requested(self, request: object) -> None:
        if not isinstance(request, ApprovalRequest):
            return
        dialog = ApprovalDialog(request, parent=self)
        self._active_approval_dialog = dialog
        inspector = getattr(self, "_studio_inspector", None)
        if inspector is not None:
            inspector.show_approval_request(request)

        resolved_flag = {"done": False}

        def _on_decision(req_id: object, approved: bool, note: str) -> None:
            if req_id != request.request_id or resolved_flag["done"]:
                return
            resolved_flag["done"] = True
            if isinstance(req_id, UUID):
                self._approval_bridge.resolve(req_id, approved=approved, note=note)
            if self._active_approval_dialog is dialog:
                self._active_approval_dialog = None
            if dialog.isVisible():
                dialog.close()
            if inspector is not None and inspector.pending_approval_request is request:
                status_word_ins = "Approved" if approved else "Denied"
                inspector.clear_approval_request(
                    status_note=f"{status_word_ins}: {request.tool_name}"
                )
            status_word = "Approved" if approved else "Denied"
            self.statusBar().showMessage(
                f"{status_word} tool '{request.tool_name}'",
                4000,
            )

        dialog.decision_made.connect(_on_decision)
        if inspector is not None:
            inspector.approval_decided.connect(_on_decision)
        if not (self.isVisible() and inspector is not None and inspector.isVisible()):
            dialog.open()

    def restore_from_tray(self) -> None:
        """Show and focus the main desktop window."""
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_new_chat(self) -> None:
        self.restore_from_tray()
        self.select_page("chat")
        if self._bridge.is_running:
            self.create_new_conversation()

    def force_quit(self) -> None:
        """Bypass minimize-to-tray and perform a clean full shutdown."""
        self._force_closing = True
        login = getattr(self, "_active_login_window", None)
        if login is not None and hasattr(login, "close"):
            try:
                login.close()
            except Exception as exc:
                logging.getLogger(__name__).debug(
                    "Ignoring login window close error during force_quit: %s", exc
                )
        tray = getattr(self, "_system_tray", None)
        if tray is not None and hasattr(tray, "cleanup"):
            tray.cleanup()
        if getattr(self, "_tray", None) is not None:
            self._tray.hide()
        self.quit_requested.emit()
        self.close()

    def _show_error(self, message: str) -> None:
        self.statusBar().showMessage(f"Error: {message}", 6000)
        self.notification_requested.emit("Error", message)

    def _launch_from_automation(self, task_prompt: str) -> None:
        self.select_page("tasks")
        self.send_agent_task(task_prompt)

    def open_with_login(self, on_authenticated: object | None = None) -> object:
        """Show LoginWindow first and reveal MainWindow after authentication."""
        from aura.core.auth import LocalAuthService
        from aura.ui.aurora_login import LoginWindow

        data_dir = getattr(getattr(self._bridge, "application", None), "data_dir", None)
        auth_file = Path(data_dir) / "auth_users.json" if data_dir else None
        login = LoginWindow(auth_service=LocalAuthService(auth_file=auth_file))

        authenticated = False

        def _on_login_requested(email: str, password: str, remember: bool) -> None:
            nonlocal authenticated
            authenticated = True
            del password, remember
            self.initialize_state()
            self._attach_desktop_voice_backend()
            self.show()
            self.raise_()
            self.activateWindow()
            self.login_authenticated.emit(email)
            if callable(on_authenticated):
                on_authenticated(email)
            login.close()

        class _LoginCloseFilter(QObject):
            def eventFilter(self_filter, watched: QObject, event: QEvent) -> bool:  # noqa: N802
                if watched is login and event.type() == QEvent.Type.Close:
                    if not authenticated and not getattr(self, "_force_closing", False):
                        QTimer.singleShot(0, self.force_quit)
                return False

        login_close_filter = _LoginCloseFilter(login)
        login.installEventFilter(login_close_filter)
        self._login_close_filter = login_close_filter

        login.canvas.login_requested.connect(_on_login_requested)
        self._active_login_window = login
        login.show()
        return login

    def _resolve_voice_controls(self) -> object | None:
        """Return the active VoiceControlsWidget instance if available."""
        workspace = getattr(self, "_chat_workspace", None)
        if workspace is not None and hasattr(workspace, "voice_controls"):
            return workspace.voice_controls
        return getattr(self, "_voice_controls", None) or getattr(self, "voice_controls", None)

    def _attach_desktop_voice_backend(self) -> None:
        """Connect DesktopVoiceBackend when no VoiceService backend is attached."""
        from aura.voice.desktop_backend import DesktopVoiceBackend

        voice_widget = self._resolve_voice_controls()
        if voice_widget is None or not hasattr(voice_widget, "set_backend"):
            return

        is_avail = getattr(voice_widget, "is_available", None)
        already_available = is_avail() if callable(is_avail) else bool(is_avail)
        if already_available:
            return

        voice_service = getattr(self._bridge, "voice_service", None)
        on_transcript = getattr(self, "_on_voice_transcript", None)
        backend = DesktopVoiceBackend(
            voice_service=voice_service,
            on_transcript=on_transcript if callable(on_transcript) else None,
        )
        self._desktop_voice_backend = backend
        voice_widget.set_backend(backend)

        if hasattr(voice_widget, "microphone_selected"):
            voice_widget.microphone_selected.connect(backend.set_microphone)
        if hasattr(voice_widget, "voice_selected"):
            voice_widget.voice_selected.connect(backend.set_voice)
        if hasattr(voice_widget, "interrupt_requested"):
            voice_widget.interrupt_requested.connect(backend.interrupt_speech)
        if hasattr(backend, "set_activity_callback"):
            backend.set_activity_callback(self._on_voice_activity_state)
        if not getattr(self, "_orb_cadence_connected", False):
            self._orb_cadence_received.connect(self._set_orb_cadence)
            self._orb_cadence_connected = True
        if hasattr(backend, "set_cadence_callback"):
            backend.set_cadence_callback(self._on_voice_cadence_pulse)
        self._mount_companion_orb_controls()

    def _speak_assistant_reply(self, text: str) -> None:
        """Speak assistant output when TTS is enabled in VoiceControlsWidget."""
        if not isinstance(text, str):
            return
        cleaned = text.strip()
        if not cleaned:
            return
        voice_widget = self._resolve_voice_controls()
        if voice_widget is not None and hasattr(voice_widget, "speak_if_enabled"):
            voice_widget.speak_if_enabled(cleaned)

    def on_assistant_reply(self, text: str) -> None:
        """Public hook for completed assistant chat replies."""
        self._speak_assistant_reply(text)

    def _get_reflex_router(self) -> Any:
        """Return a lazily initialized local ReflexRouter instance."""
        router = getattr(self, "_reflex_router", None)
        if router is None:
            from aura.routing.reflex_router import ReflexRouter

            router = ReflexRouter(cloud_enabled=False)
            self._reflex_router = router
        return router

    @property
    def companion_orb(self) -> Any | None:
        """Return the active Floating Companion Orb widget if created."""
        return getattr(self, "_companion_orb", None)

    def _is_dark_mode_active(self) -> bool:
        return bool(getattr(self, "_is_dark_theme", getattr(self, "_is_dark", True)))

    def get_or_create_companion_orb(self) -> Any:
        """Create and wire the always-on-top Floating Companion Orb lazily."""
        orb = getattr(self, "_companion_orb", None)
        if orb is not None:
            return orb
        from aura.ui.widgets.companion_orb import CompanionOrbWidget

        orb = CompanionOrbWidget(is_dark=self._is_dark_mode_active())
        orb.show_main_requested.connect(self._restore_from_companion_orb)
        orb.interrupt_requested.connect(self._interrupt_voice_playback)
        orb.clicked.connect(self._on_orb_clicked)
        orb.listen_requested.connect(self._on_orb_clicked)
        toggle_fn = getattr(self, "_toggle_theme", None)
        if callable(toggle_fn):
            orb.theme_toggle_requested.connect(toggle_fn)
        self._companion_orb = orb
        return orb

    def _restore_from_companion_orb(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _interrupt_voice_playback(self) -> None:
        backend = getattr(self, "_desktop_voice_backend", None)
        if backend is not None and hasattr(backend, "interrupt_speech"):
            backend.interrupt_speech()

    def _on_orb_clicked(self) -> None:
        backend = getattr(self, "_desktop_voice_backend", None)
        if backend is None:
            self._attach_desktop_voice_backend()
            backend = getattr(self, "_desktop_voice_backend", None)
        if backend is None:
            self._restore_from_companion_orb()
            return
        if getattr(backend, "is_speaking", False):
            backend.interrupt_speech()
            self._set_orb_state("interrupted", detail="Speech stopped")
            return
        is_listening = bool(getattr(self, "_orb_listening", False))
        if is_listening:
            self._orb_listening = False
            if hasattr(backend, "stop_listening"):
                backend.stop_listening()
            self._set_orb_state("thinking", detail="Transcribing…")
        else:
            self._orb_listening = True
            if hasattr(backend, "start_listening"):
                backend.start_listening()
            self._set_orb_state("listening", detail="Click orb to stop")

    def _set_orb_state(self, state: str, *, detail: str = "") -> None:
        orb = getattr(self, "_companion_orb", None)
        if orb is not None:
            orb.set_state(state, detail=detail)

    def _on_voice_activity_state(self, state: str) -> None:
        from PySide6.QtCore import QTimer as _OrbTimer

        if state in {"idle", "interrupted"}:
            self._orb_listening = False
        _OrbTimer.singleShot(0, lambda s=state: self._set_orb_state(s))

    def _set_orb_cadence(self, level: float) -> None:
        orb = getattr(self, "_companion_orb", None)
        if orb is not None and hasattr(orb, "set_cadence_level"):
            orb.set_cadence_level(level)

    def _on_voice_cadence_pulse(self, level: float) -> None:
        clamped = max(0.0, min(1.0, float(level)))
        try:
            self._orb_cadence_received.emit(clamped)
        except RuntimeError:
            return

    def show_companion_orb(self) -> None:
        """Display the Floating Companion Orb synced with the active theme."""
        orb = self.get_or_create_companion_orb()
        orb.apply_theme(self._is_dark_mode_active())
        orb.show()
        orb.raise_()

    def hide_companion_orb(self) -> None:
        """Hide the Floating Companion Orb and halt its animation timer."""
        orb = getattr(self, "_companion_orb", None)
        if orb is not None:
            orb.hide()

    def toggle_companion_orb(self) -> None:
        """Toggle visibility of the Floating Companion Orb (Ctrl+Shift+O)."""
        orb = getattr(self, "_companion_orb", None)
        if orb is not None and orb.isVisible():
            self.hide_companion_orb()
        else:
            self.show_companion_orb()

    def _mount_companion_orb_controls(self) -> None:
        """Add Ctrl+Shift+O shortcut and compact Orb pill button once."""
        if getattr(self, "_orb_controls_mounted", False):
            return
        self._orb_controls_mounted = True
        try:
            from PySide6.QtGui import QKeySequence, QShortcut

            shortcut = QShortcut(QKeySequence("Ctrl+Shift+O"), self)
            shortcut.activated.connect(self.toggle_companion_orb)
            self._orb_shortcut = shortcut
        except Exception as exc:
            logging.getLogger(__name__).debug("Orb shortcut skipped: %s", exc)
        top_bar = getattr(self, "_studio_top_bar", None)
        if top_bar is not None:
            try:
                from PySide6.QtWidgets import QPushButton

                btn = QPushButton("Orb")
                btn.setObjectName("companionOrbToggleButton")
                btn.setFixedHeight(26)
                btn.setToolTip("Toggle Floating Companion Orb (Ctrl+Shift+O)")
                btn.clicked.connect(self.toggle_companion_orb)
                bar_layout = top_bar.layout()
                if bar_layout is not None:
                    insert_at = max(0, bar_layout.count() - 1)
                    bar_layout.insertWidget(insert_at, btn)
                    self._orb_toggle_button = btn
                else:
                    btn.deleteLater()
            except Exception as exc:
                logging.getLogger(__name__).debug("Orb button skipped: %s", exc)

    def initialize_state(self) -> AsyncTaskHandle:
        """Load initial session, models, conversations, audit logs, and tool snapshot."""

        self._attach_desktop_voice_backend()

        async def _bootstrap(
            _emit: ProgressEmitter,
        ) -> tuple[
            UUID,
            tuple[ConversationRecord, ...],
            tuple,
            object,
            tuple[AuditRecord, ...],
            tuple[tuple[ToolMetadata, str], ...],
            tuple[Path, ...],
            ExecutionLimits,
            Settings,
        ]:
            app = self._bridge.application
            session = await app.session_manager.create_session()
            conversations = await app.conversation_engine.list_conversations()
            model_result = await fetch_available_models_with_status(app.ai_manager, refresh=False)
            models = model_result.models
            audits = await app.audit_repository.list_records(limit=100)
            tools = tuple(
                (meta, app.policy_engine.evaluate(meta, {}).decision.value)
                for meta in app.tool_registry.list_metadata()
            )
            settings = app.resolve_service(Settings)
            return (
                session.session_id,
                conversations,
                models,
                app.ai_manager.selected_model,
                audits,
                tools,
                app.policy_engine.config.approved_directories,
                app.agent_engine.limits,
                settings,
            )

        return self._bridge.submit(
            _bootstrap,
            on_succeeded=self._on_bootstrap_loaded,
            on_failed=self._show_error,
        )

    def _resolve_ollama_settings(self) -> tuple[str, float, int | None]:
        """Resolve local Ollama base URL, read timeout, and optional num_ctx from Settings."""
        base_url = "http://127.0.0.1:11434"
        read_timeout = 120.0
        num_ctx: int | None = None
        bridge = getattr(self, "_bridge", None)
        app = getattr(bridge, "application", None)
        settings = getattr(app, "settings", None)
        if settings is None and app is not None and hasattr(app, "resolve_service"):
            try:
                settings = app.resolve_service(Settings)
            except Exception as exc:
                import logging

                logging.getLogger(__name__).debug("Using default Ollama settings: %s", exc)
        if settings is not None:
            raw_url = str(getattr(settings, "ollama_base_url", "") or "").strip()
            if raw_url:
                base_url = raw_url
            raw_timeout = getattr(settings, "ollama_read_timeout_seconds", None)
            if raw_timeout is not None:
                read_timeout = max(5.0, float(raw_timeout))
            raw_ctx = getattr(settings, "ollama_num_ctx", None)
            if raw_ctx is not None:
                num_ctx = int(raw_ctx)
        return base_url, read_timeout, num_ctx

    def _run_ollama_switch_and_load(
        self,
        *,
        prev_model: str | None,
        target_model: str,
        seq: int,
    ) -> bool:
        """Evict non-target models, wait for /api/ps to clear, then preload target as Forever."""
        import contextlib
        import logging

        from aura.routing.reflex_router import (
            load_ollama_model,
            switch_ollama_model,
            unload_ollama_model,
            wait_for_ollama_eviction,
        )

        log = logging.getLogger(__name__)
        lock = getattr(self, "_ollama_op_lock", None)
        guard = lock if lock is not None else contextlib.nullcontext()
        base_url, read_timeout, num_ctx = self._resolve_ollama_settings()
        target = target_model.strip()

        with guard:
            if getattr(self, "_ollama_switch_seq", seq) != seq:
                log.debug(
                    "Skipped superseded Ollama switch seq=%s for %s",
                    seq,
                    target or "<cloud>",
                )
                return False
            switch_ollama_model(prev_model, target, base_url=base_url)
            if not target:
                return True
            evicted_clean = wait_for_ollama_eviction(target, base_url=base_url, timeout=5.0)
            if not evicted_clean:
                log.warning(
                    "Previous Ollama model still listed in /api/ps after 5.0s; "
                    "relying on server limit"
                )
            if getattr(self, "_ollama_switch_seq", seq) != seq or getattr(
                self, "_force_closing", False
            ):
                log.debug("Skipped stale/closing Ollama preload seq=%s for %s", seq, target)
                return False
            loaded = load_ollama_model(
                target,
                base_url=base_url,
                keep_alive=-1,
                timeout=read_timeout,
                num_ctx=num_ctx,
            )
            if loaded and getattr(self, "_force_closing", False):
                log.info(
                    "Evicting late-loaded Ollama model %s after shutdown began",
                    target,
                )
                unload_ollama_model(target, base_url=base_url, timeout=5.0)
                return False
            return loaded

    def _warmup_default_ollama_model(self, model_id: str | None = None) -> None:
        """Set default Ollama model and preload it as Forever off the GUI and event loop threads."""
        import asyncio
        import logging
        import os

        if not self._is_bridge_available():
            return
        target = (model_id or os.environ.get("AURA_OLLAMA_MODEL", "") or "gemma3:4b").strip()
        if not target:
            return
        log = logging.getLogger(__name__)
        ai_manager = getattr(self._bridge.application, "ai_manager", None)
        if ai_manager is not None and hasattr(ai_manager, "set_default_model"):
            try:
                ai_manager.set_default_model("ollama", target)
                if hasattr(ai_manager, "select_model"):
                    ai_manager.select_model("ollama", target)
            except Exception as exc:
                log.debug("Ollama warmup model selection skipped: %s", exc)
        self._active_ollama_model = target
        self._last_auto_selected_model = ("ollama", target)
        seq = int(getattr(self, "_ollama_switch_seq", 0)) + 1
        self._ollama_switch_seq = seq

        async def _warm(_emit: ProgressEmitter) -> bool:
            return await asyncio.to_thread(
                self._run_ollama_switch_and_load,
                prev_model=None,
                target_model=target,
                seq=seq,
            )

        self._bridge.submit(
            _warm,
            on_succeeded=lambda ok: (
                log.info("Startup Ollama warmup ready for %s", target)
                if ok
                else log.warning("Startup Ollama warmup did not load %s", target)
            ),
            on_failed=lambda err: log.warning(
                "Startup Ollama warmup failed for %s: %s",
                target,
                err,
            ),
        )

    def _unload_ollama_on_exit(self) -> None:
        """Evict loaded Ollama models only when the app exits completely."""
        import os

        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        self._force_closing = True
        self._ollama_switch_seq = int(getattr(self, "_ollama_switch_seq", 0)) + 1
        try:
            from aura.routing.reflex_router import (
                unload_all_ollama_models,
                unload_ollama_model,
            )

            unloaded = set(unload_all_ollama_models(timeout=2.0))
            active = getattr(self, "_active_ollama_model", None)
            if active and active not in unloaded:
                unload_ollama_model(active, timeout=2.0)
        except Exception:
            return

    def _on_bootstrap_loaded(self, payload: object) -> None:
        if not isinstance(payload, tuple):
            return
        extra_knowledge = payload[9:] if len(payload) >= 11 else ()
        (
            session_id,
            conversations,
            models,
            selected_model,
            audits,
            tools,
            approved_dirs,
            limits,
            settings,
        ) = payload[:9]
        self._active_session_id = session_id
        self._apply_mode_and_filter_models(models)
        if not getattr(self, "_did_initial_model_refresh", False):
            self._did_initial_model_refresh = True
            from PySide6.QtCore import QTimer

            QTimer.singleShot(
                0,
                lambda: (
                    self.refresh_models(refresh=True)
                    if not self._force_closing and self._is_bridge_available()
                    else None
                ),
            )
        first_id = conversations[0].conversation_id if conversations else None
        self._sidebar.set_conversations(conversations, select_id=first_id)
        self._update_studio_nav_badges(chats=len(conversations))
        self._memory_dashboard.set_conversations(conversations)
        self._tool_history_view.set_records(audits)
        self._automation_dashboard.set_snapshot(
            tools=tools,
            approved_directories=approved_dirs,
            limits=limits,
        )
        self._settings_page.set_runtime_settings(settings)
        self._sync_prompting_settings()
        self._proactive_view.set_default_timezone(settings.proactive_default_timezone)
        self._knowledge_dashboard.set_llm_synthesis_enabled(settings.knowledge_enable_llm_synthesis)
        self._knowledge_dashboard.set_privacy_posture(
            allow_cloud_sensitive_data=settings.agent_allow_cloud_sensitive_data
        )
        if len(extra_knowledge) >= 2:
            self._knowledge_dashboard.set_stats(extra_knowledge[0])
            self._knowledge_dashboard.set_documents(extra_knowledge[1])
            doc_cnt = getattr(extra_knowledge[0], "document_count", len(extra_knowledge[1]))
            self._update_studio_nav_badges(knowledge_docs=int(doc_cnt))
        self._preferences_path = settings.data_dir / DESKTOP_PREFERENCES_FILENAME
        saved_prefs = load_desktop_preferences(self._preferences_path)
        if saved_prefs is not None:
            self._apply_preferences_runtime(saved_prefs)
        if first_id is not None:
            self.load_conversation(first_id)
        else:
            self._chat_workspace.set_messages(())
            self._chat_workspace.set_conversation_title("New Conversation")
        self._attach_voice_service_if_available()
        if getattr(settings, "environment", None) != "testing":
            from PySide6.QtCore import QTimer as _StudioBadgeTimer

            _StudioBadgeTimer.singleShot(
                0,
                lambda: (
                    self.refresh_studio_nav_badges()
                    if not self._force_closing and self._is_bridge_available()
                    else None
                ),
            )
            import os as _os

            if (
                not _os.environ.get("PYTEST_CURRENT_TEST")
                and getattr(self, "_ollama_switch_seq", 0) == 0
                and getattr(self, "_last_auto_selected_model", None) is None
            ):
                _StudioBadgeTimer.singleShot(
                    0,
                    lambda: (
                        self._warmup_default_ollama_model()
                        if not self._force_closing and self._is_bridge_available()
                        else None
                    ),
                )
        self.statusBar().showMessage("Ready")

    def _sync_prompting_settings(self) -> None:
        """Sync Prompting, Profile, and Context Diagnostics state into SettingsPage."""
        try:
            app = (
                getattr(self._bridge, "application", None)
                or getattr(self._bridge, "_application", None)
                or getattr(self._bridge, "_app", None)
            )
            if app is None or not hasattr(app, "system_prompt_manager"):
                return
            conv_engine = getattr(app, "conversation_engine", None)
            diagnostics = getattr(conv_engine, "last_context_diagnostics", None)
            context_builder = getattr(app, "prompt_context_builder", None)
            episodic_store = getattr(context_builder, "episodic_store", None)
            self._settings_page.set_prompting_state(
                prompt_manager=app.system_prompt_manager,
                profile_manager=app.user_profile_manager,
                diagnostics=diagnostics,
                episodic_store=episodic_store,
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("Skipped prompting settings sync: %s", exc)

    def refresh_models(self, *, refresh: bool = False) -> AsyncTaskHandle:
        """Refresh model selector options in the background with honest error reporting."""

        async def _load(_emit: ProgressEmitter) -> tuple[ModelFetchResult, object, bool]:
            ai = self._bridge.application.ai_manager
            result = await fetch_available_models_with_status(ai, refresh=refresh)
            return result, ai.selected_model, refresh

        def _on_loaded(payload: object) -> None:
            if not isinstance(payload, tuple):
                return
            result, selected, was_refresh = payload
            if not isinstance(result, ModelFetchResult):
                return
            self._apply_mode_and_filter_models(
                result.models,
                error_message=result.error_message,
            )
            if result.error_message:
                if was_refresh:
                    self._show_error(f"Model discovery issue: {result.error_message}")
                else:
                    self.statusBar().showMessage(
                        f"Model provider issue: {result.error_message}",
                        6000,
                    )
            elif was_refresh:
                count = len(result.models)
                suffix = "model" if count == 1 else "models"
                self.statusBar().showMessage(f"Refreshed {count} {suffix}", 3000)

        return self._bridge.submit(
            _load,
            on_succeeded=_on_loaded,
            on_failed=self._show_error,
        )

    def _is_bridge_available(self) -> bool:
        """Return False when a real AsyncBackendBridge exists but is not running."""
        bridge = getattr(self, "_bridge", None)
        if bridge is None:
            return False
        if type(bridge).__name__ == "AsyncBackendBridge":
            return bool(getattr(bridge, "is_running", False))
        return True

    def _on_model_selected(self, provider_id: str, model_id: str) -> None:
        if not getattr(self, "_applying_mode_filter", False):
            local_providers = {"ollama", "fake", "local"}
            route_key = "offline" if provider_id in local_providers else "online"
            user_models = getattr(self, "_user_selected_models", None)
            if not isinstance(user_models, dict):
                user_models = {}
                self._user_selected_models = user_models
            user_models[route_key] = (provider_id, model_id)
            self._last_auto_selected_model = (provider_id, model_id)

        if not self._is_bridge_available():
            return

        prev_ollama = getattr(self, "_active_ollama_model", None)
        next_ollama = model_id if provider_id == "ollama" else None
        self._active_ollama_model = next_ollama
        seq = int(getattr(self, "_ollama_switch_seq", 0)) + 1
        self._ollama_switch_seq = seq

        async def _select(_emit: ProgressEmitter) -> str:
            import asyncio
            import logging
            import os

            if getattr(self, "_ollama_switch_seq", seq) == seq:
                self._bridge.application.ai_manager.select_model(provider_id, model_id)
            if os.environ.get("PYTEST_CURRENT_TEST"):
                return f"{provider_id} / {model_id}"
            loaded = await asyncio.to_thread(
                self._run_ollama_switch_and_load,
                prev_model=prev_ollama,
                target_model=next_ollama or "",
                seq=seq,
            )
            if next_ollama and not loaded and getattr(self, "_ollama_switch_seq", seq) == seq:
                logging.getLogger(__name__).warning(
                    "Ollama preload did not complete for %s", next_ollama
                )
            return f"{provider_id} / {model_id}"

        self._bridge.submit(
            _select,
            on_succeeded=lambda label: self.statusBar().showMessage(
                f"Selected model: {label}",
                4000,
            ),
            on_failed=self._show_error,
        )

    def refresh_tool_history(
        self,
        *,
        tool_name: str | None = None,
        status: ToolExecutionStatus | None = None,
    ) -> AsyncTaskHandle:
        """Reload filtered audit records into ToolHistoryView."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[AuditRecord, ...]:
            return await self._bridge.application.audit_repository.list_records(
                tool_name=tool_name or None,
                execution_status=status,
                limit=100,
            )

        return self._bridge.submit(
            _fetch,
            on_succeeded=self._tool_history_view.set_records,
            on_failed=self._show_error,
        )

    def _on_tool_history_filter(self, tool_name: str, status: object) -> None:
        resolved_status = status if isinstance(status, ToolExecutionStatus) else None
        self.refresh_tool_history(tool_name=tool_name or None, status=resolved_status)

    def refresh_memory_dashboard(self) -> AsyncTaskHandle:
        """Reload conversation checkpoints and Phase 10 structured memory records."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            app = self._bridge.application
            convs = await app.conversation_engine.list_conversations()
            records = await app.memory_service.list_memories(limit=300)
            stats = await app.memory_service.get_stats()
            return convs, records, stats

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            convs, records, stats = payload
            self._memory_dashboard.set_conversations(convs)
            self._memory_dashboard.set_memory_snapshot(records, stats)
            mem_cnt = getattr(
                stats,
                "total_memories",
                getattr(
                    stats,
                    "active_count",
                    getattr(
                        stats,
                        "total_count",
                        len(records) if hasattr(records, "__len__") else 0,
                    ),
                ),
            )
            self._update_studio_nav_badges(
                chats=len(convs) if hasattr(convs, "__len__") else None,
                memories=int(mem_cnt),
            )

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def filter_memory_items(
        self,
        category: str = "",
        status: str = "",
        query: str = "",
    ) -> AsyncTaskHandle:
        """Filter structured memories by category, approval status, and search text."""
        from aura.memory.contracts import MemoryApprovalStatus, MemoryCategory

        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object]:
            svc = self._bridge.application.memory_service
            cats = (MemoryCategory(category),) if category else None
            statuses = (MemoryApprovalStatus(status),) if status else None
            records = await svc.list_memories(
                categories=cats,
                statuses=statuses,
                limit=300,
            )
            q = query.strip().lower()
            if q:
                records = tuple(
                    r
                    for r in records
                    if q in r.title.lower()
                    or q in r.content.lower()
                    or any(q in t.lower() for t in r.tags)
                )
            stats = await svc.get_stats()
            return records, stats

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 2:
                return
            self._memory_dashboard.set_memory_snapshot(payload[0], payload[1])

        return self._bridge.submit(_fetch, on_succeeded=_apply, on_failed=self._show_error)

    def create_memory_item(self, payload: dict[str, object]) -> AsyncTaskHandle:
        """Create a user-authorized Phase 10 memory item and refresh the dashboard."""
        from aura.memory.contracts import (
            MemoryCategory,
            MemoryOrigin,
            MemoryProvenance,
            MemoryWriteAuthority,
            MemoryWriteRequest,
        )

        async def _create(_emit: ProgressEmitter) -> object:
            svc = self._bridge.application.memory_service
            tags_raw = payload.get("tags") or ()
            tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, (list, tuple)) else ()
            req = MemoryWriteRequest(
                category=MemoryCategory(str(payload["category"])),
                title=str(payload["title"]),
                content=str(payload["content"]),
                origin=MemoryOrigin.EXPLICIT_USER,
                authority=MemoryWriteAuthority.USER_DIRECT,
                importance=float(payload.get("importance", 0.7)),
                tags=tags,
                project_key=(str(payload["project_key"]) if payload.get("project_key") else None),
                provenance=MemoryProvenance(source_type="memory_dashboard_ui"),
            )
            return await svc.write_memory(req)

        def _after(_res: object) -> None:
            self.statusBar().showMessage("Memory saved", 3000)
            self.refresh_memory_dashboard()

        return self._bridge.submit(_create, on_succeeded=_after, on_failed=self._show_error)

    def update_memory_item(self, memory_id: str, payload: dict[str, object]) -> AsyncTaskHandle:
        """Update a memory record via user-direct authority and refresh the dashboard."""
        from aura.memory.contracts import (
            MemoryCategory,
            MemoryUpdateRequest,
            MemoryWriteAuthority,
        )

        async def _update(_emit: ProgressEmitter) -> object:
            svc = self._bridge.application.memory_service
            tags_raw = payload.get("tags")
            tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, (list, tuple)) else None
            req = MemoryUpdateRequest(
                authority=MemoryWriteAuthority.USER_DIRECT,
                category=(
                    MemoryCategory(str(payload["category"])) if payload.get("category") else None
                ),
                title=str(payload["title"]) if payload.get("title") else None,
                content=str(payload["content"]) if payload.get("content") else None,
                importance=(
                    float(payload["importance"]) if payload.get("importance") is not None else None
                ),
                tags=tags,
                project_key=(str(payload["project_key"]) if payload.get("project_key") else None),
            )
            return await svc.update_memory(memory_id, req)

        def _after(_res: object) -> None:
            self.statusBar().showMessage("Memory updated", 3000)
            self.refresh_memory_dashboard()

        return self._bridge.submit(_update, on_succeeded=_after, on_failed=self._show_error)

    def review_memory_item(self, memory_id: str, approve: bool) -> AsyncTaskHandle:
        """Approve or reject a pending memory record and refresh the dashboard."""
        from aura.memory.contracts import MemoryWriteAuthority

        async def _review(_emit: ProgressEmitter) -> object:
            svc = self._bridge.application.memory_service
            return await svc.review_memory(
                memory_id,
                approve=approve,
                authority=MemoryWriteAuthority.USER_APPROVED,
                clear_uncertainty=approve,
            )

        def _after(_res: object) -> None:
            msg = "Memory approved" if approve else "Memory rejected"
            self.statusBar().showMessage(msg, 3000)
            self.refresh_memory_dashboard()

        return self._bridge.submit(_review, on_succeeded=_after, on_failed=self._show_error)

    def delete_memory_item(self, memory_id: str) -> AsyncTaskHandle:
        """Permanently delete a memory record via user authority and refresh."""
        from aura.memory.contracts import MemoryWriteAuthority

        async def _delete(_emit: ProgressEmitter) -> bool:
            return await self._bridge.application.memory_service.delete_memory(
                memory_id,
                authority=MemoryWriteAuthority.USER_DIRECT,
            )

        def _after(_ok: object) -> None:
            self.statusBar().showMessage("Memory deleted", 3000)
            self.refresh_memory_dashboard()

        return self._bridge.submit(_delete, on_succeeded=_after, on_failed=self._show_error)

    def export_memory_items(self, export_format: str, destination_path: str) -> AsyncTaskHandle:
        """Export approved memories to JSON or Markdown at destination_path."""

        async def _export(_emit: ProgressEmitter) -> str:
            text = await self._bridge.application.memory_service.export_memories(
                export_format=export_format,
                include_pending=False,
            )
            Path(destination_path).write_text(text, encoding="utf-8")
            return destination_path

        def _after(saved: object) -> None:
            self.statusBar().showMessage(f"Exported memories to {saved}", 4000)

        return self._bridge.submit(_export, on_succeeded=_after, on_failed=self._show_error)

    def search_memory_dashboard(self, query: str) -> AsyncTaskHandle:
        """Search persisted messages and display matches in MemoryDashboardView."""

        async def _search(_emit: ProgressEmitter) -> tuple[ConversationSearchHit, ...]:
            return await self._bridge.application.conversation_engine.search_conversations(
                query,
                limit=30,
            )

        return self._bridge.submit(
            _search,
            on_succeeded=self._memory_dashboard.set_search_hits,
            on_failed=self._show_error,
        )

    def refresh_automation_dashboard(self) -> AsyncTaskHandle:
        """Refresh registered tools, policy previews, approved directories, and limits."""

        async def _snapshot(
            _emit: ProgressEmitter,
        ) -> tuple[tuple[tuple[ToolMetadata, str], ...], tuple[Path, ...], ExecutionLimits]:
            app = self._bridge.application
            tools = tuple(
                (meta, app.policy_engine.evaluate(meta, {}).decision.value)
                for meta in app.tool_registry.list_metadata()
            )
            return (
                tools,
                app.policy_engine.config.approved_directories,
                app.agent_engine.limits,
            )

        return self._bridge.submit(
            _snapshot,
            on_succeeded=lambda data: self._automation_dashboard.set_snapshot(
                tools=data[0],
                approved_directories=data[1],
                limits=data[2],
            ),
            on_failed=self._show_error,
        )

    def refresh_conversations(
        self,
        *,
        select_id: UUID | None = None,
    ) -> AsyncTaskHandle:
        """Reload persisted conversations into the sidebar and memory dashboard."""

        async def _list(_emit: ProgressEmitter) -> tuple[ConversationRecord, ...]:
            return await self._bridge.application.conversation_engine.list_conversations()

        def _apply(convs: object) -> None:
            if not isinstance(convs, tuple):
                return
            self._sidebar.set_conversations(
                convs,
                select_id=select_id or self._active_conversation_id,
            )
            self._update_studio_nav_badges(chats=len(convs))
            self._memory_dashboard.set_conversations(convs)

        return self._bridge.submit(
            _list,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def create_new_conversation(self) -> AsyncTaskHandle:
        """Create a fresh persisted conversation and open it."""

        async def _create(
            _emit: ProgressEmitter,
        ) -> tuple[ConversationRecord, tuple[ConversationRecord, ...]]:
            ai = getattr(self._bridge.application, "ai_manager", None)
            if ai is not None:
                self._apply_connectivity_route(ai)
            engine = self._bridge.application.conversation_engine
            created = await engine.create_conversation(session_id=self._active_session_id)
            all_convs = await engine.list_conversations()
            return created, all_convs

        return self._bridge.submit(
            _create,
            on_succeeded=self._on_conversation_created,
            on_failed=self._show_error,
        )

    def _on_conversation_created(self, payload: object) -> None:
        if not isinstance(payload, tuple):
            return
        created, all_convs = payload
        if not isinstance(created, ConversationRecord):
            return
        self._active_conversation_id = created.conversation_id
        self._sidebar.set_conversations(all_convs, select_id=created.conversation_id)
        self._memory_dashboard.set_conversations(all_convs)
        self._chat_workspace.set_conversation_title(created.title or "New Conversation")
        self._chat_workspace.set_messages(())
        self.statusBar().showMessage("Created new conversation", 3000)

    def load_conversation(self, conversation_id: UUID) -> AsyncTaskHandle:
        """Load one conversation's persisted history into ChatWorkspace."""

        async def _fetch(
            _emit: ProgressEmitter,
        ) -> tuple[ConversationRecord, tuple[ConversationMessage, ...]]:
            engine = self._bridge.application.conversation_engine
            conv = await engine.get_conversation(conversation_id)
            history = await engine.get_history(conversation_id)
            return conv, history

        return self._bridge.submit(
            _fetch,
            on_succeeded=self._on_conversation_loaded,
            on_failed=self._show_error,
        )

    def _on_conversation_loaded(self, payload: object) -> None:
        if not isinstance(payload, tuple):
            return
        conv, history = payload
        if not isinstance(conv, ConversationRecord):
            return
        self._active_conversation_id = conv.conversation_id
        self._chat_workspace.set_conversation_title(conv.title or "Untitled conversation")
        self._chat_workspace.set_messages(history)

    def _on_sidebar_conversation_renamed(self, conversation_id: object, new_title: str) -> None:
        if isinstance(conversation_id, UUID) and conversation_id == self._active_conversation_id:
            self._chat_workspace.set_conversation_title(new_title)
        self.statusBar().showMessage(f"Renamed conversation to '{new_title}'", 3000)

    def _on_sidebar_conversation_meta_changed(self, conversation_id: object) -> None:
        del conversation_id
        self.statusBar().showMessage("Updated conversation settings", 2500)

    def delete_conversation(self, conversation_id: UUID) -> AsyncTaskHandle:
        """Delete a persisted conversation and refresh the sidebar."""

        async def _delete(_emit: ProgressEmitter) -> tuple[ConversationRecord, ...]:
            engine = self._bridge.application.conversation_engine
            await engine.delete_conversation(conversation_id)
            return await engine.list_conversations()

        def _after_delete(convs: object) -> None:
            if not isinstance(convs, tuple):
                return
            if self._active_conversation_id == conversation_id:
                self._active_conversation_id = convs[0].conversation_id if convs else None
            self._sidebar.set_conversations(convs, select_id=self._active_conversation_id)
            self._memory_dashboard.set_conversations(convs)
            if self._active_conversation_id is not None:
                self.load_conversation(self._active_conversation_id)
            else:
                self._chat_workspace.set_conversation_title("New Conversation")
                self._chat_workspace.set_messages(())
            self.statusBar().showMessage("Deleted conversation", 3000)

        return self._bridge.submit(
            _delete,
            on_succeeded=_after_delete,
            on_failed=self._show_error,
        )

    def search_conversations(self, query: str) -> AsyncTaskHandle:
        """Filter the sidebar by conversations containing matching messages."""
        if not query.strip():
            return self.refresh_conversations()

        async def _search(_emit: ProgressEmitter) -> tuple[ConversationRecord, ...]:
            engine = self._bridge.application.conversation_engine
            hits = await engine.search_conversations(query)
            hit_ids = {hit.conversation_id for hit in hits}
            all_convs = await engine.list_conversations()
            return tuple(c for c in all_convs if c.conversation_id in hit_ids)

        return self._bridge.submit(
            _search,
            on_succeeded=self._sidebar.set_conversations,
            on_failed=self._show_error,
        )

    def _resolve_ai_manager(self) -> object | None:
        """Locate the active AIProviderManager attached to MainWindow or its controller."""
        for attr in ("_ai_manager", "ai_manager"):
            mgr = getattr(self, attr, None)
            if mgr is not None:
                return mgr
        for holder_attr in ("_controller", "_app", "_application", "_backend"):
            holder = getattr(self, holder_attr, None)
            if holder is None:
                continue
            for attr in ("ai_manager", "_ai_manager"):
                mgr = getattr(holder, attr, None)
                if mgr is not None:
                    return mgr
        return None

    @staticmethod
    def _pick_preferred_model(
        models: list[object],
        preferred_ids: tuple[str, ...],
    ) -> object | None:
        """Pick the first matching preferred model ID, or fall back to the first available."""
        if not models:
            return None
        by_lower = {str(getattr(m, "model_id", "")).lower(): m for m in models}
        for target in preferred_ids:
            t_low = target.strip().lower()
            if not t_low:
                continue
            if t_low in by_lower:
                return by_lower[t_low]
            for mid, model in by_lower.items():
                if mid.startswith(t_low):
                    return model
        return models[0]

    def _update_auto_mode_indicator(self, *, is_online: bool) -> None:
        """Update the Auto dropdown text to show Auto (Online) or Auto (Offline)."""
        combo = getattr(self, "_connectivity_mode_combo", None)
        if combo is None:
            return
        auto_idx = combo.findData("auto")
        if auto_idx >= 0:
            state = "Online" if is_online else "Offline"
            combo.setItemText(auto_idx, f"Auto ({state})")

    def _is_on_gui_thread(self) -> bool:
        """Return True when executing on this window's Qt GUI thread."""
        try:
            obj_thread = self.thread()
        except AttributeError, RuntimeError:
            return True
        if obj_thread is None:
            return True
        return QThread.currentThread() == obj_thread

    def _apply_status_message(self, message: str, timeout_ms: int = 0) -> None:
        """Write a status bar message strictly on the Qt GUI thread."""
        try:
            status_bar = self.statusBar()
            if status_bar is not None:
                status_bar.showMessage(message, timeout_ms)
        except RuntimeError:
            return

    def _show_status_message(self, message: str, timeout_ms: int = 0) -> None:
        """Thread-safe wrapper for QStatusBar.showMessage."""
        if self._is_on_gui_thread():
            self._apply_status_message(message, timeout_ms)
            return
        try:
            self._status_message_requested.emit(message, int(timeout_ms))
        except RuntimeError:
            return

    def _apply_mode_and_filter_models(
        self,
        models: list[object] | None = None,
        *,
        probed_online: bool | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Filter model bar to online-only or offline-only and auto-select default."""
        if not self._is_on_gui_thread():
            try:
                payload = tuple(models) if models is not None else None
                self._mode_filter_requested.emit(payload)
            except RuntimeError:
                return bool(getattr(self, "_last_probed_online", True))
            return bool(getattr(self, "_last_probed_online", True))

        import os

        from aura.ai.connectivity_router import ConnectivityMode, probe_internet

        if models is not None:
            self._all_models = list(models)
        all_models = list(getattr(self, "_all_models", []))
        if not all_models:
            return False

        local_providers = {"ollama", "fake", "local"}
        online_models = [
            m for m in all_models if getattr(m, "provider_id", "") not in local_providers
        ]
        offline_models = [m for m in all_models if getattr(m, "provider_id", "") in local_providers]

        mode_str = str(getattr(self, "_connectivity_mode", ConnectivityMode.AUTO.value))
        if mode_str == ConnectivityMode.ONLINE.value:
            is_online = True
        elif mode_str == ConnectivityMode.OFFLINE.value:
            is_online = False
        else:
            if not online_models:
                is_online = False
            elif probed_online is not None:
                is_online = bool(probed_online)
            else:
                last_online = getattr(self, "_last_probed_online", None)
                last_ts = getattr(self, "_last_probed_monotonic", None)
                if (
                    isinstance(last_online, bool)
                    and isinstance(last_ts, (int, float))
                    and (time.monotonic() - float(last_ts)) <= 15.0
                ):
                    is_online = last_online
                else:
                    base_url = os.environ.get(
                        "AURA_OPENAI_BASE_URL",
                        "https://api.groq.com/openai/v1",
                    )
                    is_online = probe_internet(base_url)

        self._update_auto_mode_indicator(is_online=is_online)

        visible_models = online_models if is_online else offline_models
        preferred_online = (
            os.environ.get("AURA_ONLINE_MODEL", "openai/gpt-oss-120b"),
            "openai/gpt-oss-120b",
            "llama-3.3-70b-versatile",
        )
        preferred_offline = (
            os.environ.get("AURA_OFFLINE_MODEL", ""),
            "gemma3:4b",
            "qwen3-vl:8b-instruct",
            "llama3.2:3b",
            "qwen2.5:3b",
            "gemma2:2b",
            "phi3:mini",
            "llama3.2:1b",
            "qwen2.5:7b",
            "llama3.1:8b",
        )
        preferred = preferred_online if is_online else preferred_offline
        route_key = "online" if is_online else "offline"
        user_models = getattr(self, "_user_selected_models", None)
        user_choice = user_models.get(route_key) if isinstance(user_models, dict) else None
        chosen = None
        if user_choice is not None:
            for candidate in visible_models:
                if (
                    getattr(candidate, "provider_id", None),
                    getattr(candidate, "model_id", None),
                ) == user_choice:
                    chosen = candidate
                    break
        if chosen is None:
            chosen = self._pick_preferred_model(visible_models, preferred)
        chosen_id = getattr(chosen, "model_id", None) if chosen is not None else None
        chosen_pid = getattr(chosen, "provider_id", None) if chosen is not None else None

        self._applying_mode_filter = True
        try:
            if hasattr(self, "_model_bar") and hasattr(self._model_bar, "set_models"):
                preferred_local = ("ollama", "gemma3:4b")
                user_map = getattr(self, "_user_selected_models", {})
                has_explicit = isinstance(user_map, dict) and bool(user_map.get(route_key))
                if (
                    not is_online
                    and not has_explicit
                    and not os.environ.get("AURA_OFFLINE_MODEL", "")
                ):
                    for candidate in visible_models:
                        if (
                            getattr(candidate, "provider_id", ""),
                            getattr(candidate, "model_id", ""),
                        ) == preferred_local:
                            chosen = candidate
                            chosen_pid = "ollama"
                            chosen_id = "gemma3:4b"
                            self._active_ollama_model = "gemma3:4b"
                            break
                self._model_bar.set_models(
                    visible_models,
                    selected=chosen,
                    error_message=error_message,
                )

            if chosen is not None and chosen_id and chosen_pid:
                chosen_key = (chosen_pid, chosen_id)
                if getattr(self, "_last_auto_selected_model", None) != chosen_key:
                    self._last_auto_selected_model = chosen_key
                    ai_manager = self._resolve_ai_manager()
                    if ai_manager is not None and hasattr(ai_manager, "select_model"):
                        ai_manager.select_model(chosen_pid, chosen_id)
                    bridge = getattr(self, "_bridge", None)
                    if bridge is not None and getattr(bridge, "is_running", True):
                        on_selected = getattr(self, "_on_model_selected", None)
                        if callable(on_selected):
                            on_selected(chosen_pid, chosen_id)
        finally:
            self._applying_mode_filter = False

        route_tag = "Online" if is_online else "Offline"
        mode_label = f"Auto ({route_tag})" if mode_str == "auto" else route_tag
        try:
            if chosen_id:
                self.statusBar().showMessage(f"{mode_label} | Model: {chosen_id}", 3500)
            else:
                self.statusBar().showMessage(
                    f"{mode_label} | No {route_tag.lower()} models available",
                    3500,
                )
        except RuntimeError:
            import logging

            logging.getLogger(__name__).debug(
                "Status bar unavailable during connectivity mode update."
            )
        return is_online

    def _on_send_requested(
        self,
        message_text: str,
        mode: str,
        _attached_paths: object,
    ) -> None:
        self._apply_mode_and_filter_models()
        app = getattr(getattr(self, "_bridge", None), "application", None)
        settings = getattr(app, "settings", None)
        auto_route = bool(getattr(settings, "ui_auto_route_actions", True))
        if should_route_to_agent(message_text, mode=mode, auto_route=auto_route):
            if mode != "agent":
                self.statusBar().showMessage("Auto-routed action command to Agent", 2500)
            self.send_agent_task(message_text)
        else:
            self.send_chat_message(message_text)

    def _apply_connectivity_route(
        self,
        ai_manager: object,
        *,
        mode: str = "auto",
    ) -> object | None:
        """Select preferred online model when connected or fast Ollama when offline."""
        import os

        from aura.ai.connectivity_router import resolve_online_offline_route

        list_models = getattr(ai_manager, "list_models", None)
        select_model = getattr(ai_manager, "select_model", None)
        if not callable(list_models) or not callable(select_model):
            return None

        models = list(list_models())
        if not models:
            return None

        online_models = [m for m in models if getattr(m, "provider_id", "") != "ollama"]
        offline_models = [m for m in models if getattr(m, "provider_id", "") == "ollama"]

        preferred_online = (
            os.environ.get("AURA_ONLINE_MODEL", "openai/gpt-oss-120b"),
            "openai/gpt-oss-120b",
            "llama-3.3-70b-versatile",
        )
        preferred_offline = (
            os.environ.get("AURA_OFFLINE_MODEL", ""),
            "gemma3:4b",
            "qwen3-vl:8b-instruct",
            "llama3.2:3b",
            "qwen2.5:3b",
            "gemma2:2b",
            "phi3:mini",
            "llama3.2:1b",
            "qwen2.5:7b",
            "llama3.1:8b",
        )
        user_models = getattr(self, "_user_selected_models", None)
        online_choice = None
        offline_choice = None
        if isinstance(user_models, dict):
            u_on = user_models.get("online")
            if u_on is not None:
                online_choice = next(
                    (
                        m
                        for m in online_models
                        if (getattr(m, "provider_id", None), getattr(m, "model_id", None)) == u_on
                    ),
                    None,
                )
            u_off = user_models.get("offline")
            if u_off is not None:
                offline_choice = next(
                    (
                        m
                        for m in offline_models
                        if (getattr(m, "provider_id", None), getattr(m, "model_id", None)) == u_off
                    ),
                    None,
                )
        if online_choice is None:
            online_choice = self._pick_preferred_model(online_models, preferred_online)
        if offline_choice is None:
            offline_choice = self._pick_preferred_model(offline_models, preferred_offline)
        if online_choice is None or offline_choice is None:
            self._apply_mode_and_filter_models(models)
            return None

        resolved_mode = getattr(self, "_connectivity_mode", mode)
        cached_online: bool | None = None
        last_online = getattr(self, "_last_probed_online", None)
        last_ts = getattr(self, "_last_probed_monotonic", None)
        if (
            isinstance(last_online, bool)
            and isinstance(last_ts, (int, float))
            and (time.monotonic() - float(last_ts)) <= 15.0
        ):
            cached_online = last_online
        decision = resolve_online_offline_route(
            mode=resolved_mode,
            online_provider_id=online_choice.provider_id,
            online_model_id=online_choice.model_id,
            offline_provider_id=offline_choice.provider_id,
            offline_model_id=offline_choice.model_id,
            online_reachable=cached_online,
        )
        select_model(decision.provider_id, decision.model_id)
        if hasattr(ai_manager, "_default_fallback_policy"):
            ai_manager._default_fallback_policy = decision.fallback_policy
        self._apply_mode_and_filter_models(models, probed_online=decision.is_online)
        self._last_routing_decision = decision
        return decision

    def _on_connectivity_mode_changed(self, mode_value: str) -> None:
        """Update active connectivity routing mode and filter models immediately."""
        from aura.ai.connectivity_router import ConnectivityMode

        try:
            mode = ConnectivityMode(mode_value)
        except ValueError:
            mode = ConnectivityMode.AUTO
        self._connectivity_mode = mode.value
        self._last_auto_selected_model = None
        if not self._apply_mode_and_filter_models():
            self.statusBar().showMessage(
                f"Connectivity mode: {mode.value.upper()}",
                3000,
            )

    def _start_connectivity_monitor(self) -> None:
        """Start a lightweight background timer to auto-switch Auto (Online/Offline)."""
        import os

        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if getattr(self, "_connectivity_timer", None) is not None:
            return
        from PySide6.QtCore import QTimer

        if not getattr(self, "_connectivity_signal_connected", False):
            self._connectivity_probed.connect(self._handle_connectivity_probe_result)
            self._connectivity_signal_connected = True
        timer = QTimer(self)
        timer.setInterval(8000)
        timer.timeout.connect(self._poll_connectivity_async)
        timer.start()
        self._connectivity_timer = timer

    def _poll_connectivity_async(self) -> None:
        """Probe internet in a background thread when Auto mode is active."""
        import os
        import threading

        if str(getattr(self, "_connectivity_mode", "auto")) != "auto":
            return
        if getattr(self, "_connectivity_probe_running", False):
            return
        self._connectivity_probe_running = True

        def _worker() -> None:
            from aura.ai.connectivity_router import probe_internet

            base_url = os.environ.get(
                "AURA_OPENAI_BASE_URL",
                "https://api.groq.com/openai/v1",
            )
            try:
                is_online = bool(probe_internet(probe_url=base_url, timeout_seconds=1.5))
            except Exception:
                is_online = False
            finally:
                self._connectivity_probe_running = False

            try:
                self._connectivity_probed.emit(is_online)
            except RuntimeError:
                import logging

                logging.getLogger(__name__).debug(
                    "MainWindow closed before connectivity signal emitted."
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_connectivity_probe_result(self, is_online: bool) -> None:
        """Apply mode switch immediately on the Qt main thread when state changes."""
        if str(getattr(self, "_connectivity_mode", "auto")) != "auto":
            return
        prev = getattr(self, "_last_probed_online", None)
        self._last_probed_monotonic = time.monotonic()
        if prev is is_online:
            return
        self._last_probed_online = is_online
        self._last_auto_selected_model = None

        all_models = list(getattr(self, "_all_models", []))
        local_providers = {"ollama", "fake", "local"}
        has_online = any(getattr(m, "provider_id", "") not in local_providers for m in all_models)
        if is_online and not has_online:
            self._update_auto_mode_indicator(is_online=True)
            self.refresh_models(refresh=True)
            return

        self._apply_mode_and_filter_models(probed_online=is_online)

    def _build_connectivity_mode_selector(self) -> object:
        """Create a QComboBox selector for AUTO, ONLINE, and OFFLINE routing modes."""
        from PySide6.QtWidgets import QComboBox

        from aura.ai.connectivity_router import ConnectivityMode

        try:
            combo = QComboBox(self)
        except RuntimeError:
            combo = QComboBox()
        combo.setObjectName("connectivityModeCombo")
        combo.setToolTip(
            "Select AI routing mode: auto (online with Ollama fallback), online, or offline"
        )
        for mode in (ConnectivityMode.AUTO, ConnectivityMode.ONLINE, ConnectivityMode.OFFLINE):
            combo.addItem(mode.value.capitalize(), mode.value)

        current = getattr(self, "_connectivity_mode", ConnectivityMode.AUTO.value)
        idx = combo.findData(current)
        if idx >= 0:
            combo.setCurrentIndex(idx)

        combo.currentIndexChanged.connect(
            lambda index: self._on_connectivity_mode_changed(str(combo.itemData(index) or "auto"))
        )
        self._connectivity_mode_combo = combo
        self._start_connectivity_monitor()
        return combo

    def _routing_mode_label(self) -> str:
        """Return a human-readable Online or Offline / Ollama label for status messages."""
        decision = getattr(self, "_last_routing_decision", None)
        if decision is None:
            return ""
        is_online = getattr(decision, "is_online", None)
        provider_id = str(getattr(decision, "provider_id", "") or "")
        if is_online is True:
            return " [Online]"
        if is_online is False:
            return f" [Offline / {provider_id or 'ollama'}]"
        return ""

    def send_chat_message(self, user_message: str) -> AsyncTaskHandle:
        """Stream one conversation turn asynchronously without blocking Qt."""
        self._chat_workspace.set_busy(True)
        self._chat_workspace.append_message("You", user_message)
        self._chat_workspace.begin_assistant_stream("AURA")
        self.statusBar().showMessage("Streaming response...")
        turn_started = time.perf_counter()

        target_conv_id = self._active_conversation_id
        voice_controls = getattr(self._chat_workspace, "voice_controls", None)
        tts_checker = getattr(voice_controls, "is_tts_enabled", None)
        is_spoken = (
            bool(tts_checker())
            if callable(tts_checker)
            else bool(getattr(voice_controls, "_tts_enabled", False))
        )
        chat_route = self._get_reflex_router().decide(user_message, is_online=False)
        chat_is_private = bool(chat_route.is_private)
        chat_prefs = getattr(self, "_preferences", None)
        self.capture_and_stage_active_window(
            enabled=bool(getattr(chat_prefs, "active_window_perception_enabled", False)),
            is_private=chat_is_private,
        )
        stream_backend = getattr(self, "_desktop_voice_backend", None)
        use_stream_tts = bool(
            is_spoken
            and stream_backend is not None
            and hasattr(stream_backend, "push_speech_delta")
        )
        stream_state = {"enqueued": 0}
        if use_stream_tts:
            stream_backend.begin_speech_stream()
        self._set_orb_state("thinking", detail=chat_route.model)

        async def _stream_turn(emit: ProgressEmitter) -> tuple[UUID, ConversationRecord]:
            import asyncio

            engine = self._bridge.application.conversation_engine
            conv_id = target_conv_id
            if conv_id is None:
                created = await engine.create_conversation(session_id=self._active_session_id)
                conv_id = created.conversation_id

            final_conv: ConversationRecord | None = None
            stream_iter = engine.stream_message(
                conv_id,
                user_message,
                spoken=is_spoken,
                is_private=chat_is_private,
            )
            try:
                async for event in stream_iter:
                    emit(event)
                    if event.is_final and event.turn_result is not None:
                        final_conv = event.turn_result.conversation
            finally:
                aclose = getattr(stream_iter, "aclose", None)
                if callable(aclose):
                    try:
                        async with asyncio.timeout(1.0):
                            await aclose()
                    except BaseException as close_exc:
                        if isinstance(close_exc, (KeyboardInterrupt, SystemExit)):
                            raise

            resolved = final_conv or await engine.get_conversation(conv_id)
            return conv_id, resolved

        def _on_chunk(event: object) -> None:
            if stream_state.get("cancelled"):
                return
            if isinstance(event, ConversationStreamEvent):
                if event.delta:
                    self._chat_workspace.append_stream_delta(event.delta)
                    if use_stream_tts and stream_backend is not None:
                        stream_state["enqueued"] += stream_backend.push_speech_delta(
                            event.delta,
                            is_private=chat_is_private,
                        )
                if event.is_final and event.turn_result is not None:
                    final_txt = event.turn_result.assistant_message.content
                    self._chat_workspace.finish_assistant_stream(final_txt)
                    if use_stream_tts and stream_backend is not None:
                        stream_state["enqueued"] += stream_backend.finish_speech_stream(
                            is_private=chat_is_private,
                        )
                    if stream_state["enqueued"] == 0:
                        self._chat_workspace.voice_controls.speak_if_enabled(final_txt)

        def _on_done(payload: object) -> None:
            if not isinstance(payload, tuple):
                return
            conv_id, conv = payload
            self._active_conversation_id = conv_id
            self._chat_workspace.set_conversation_title(conv.title or "Untitled conversation")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage(f"Response complete{self._routing_mode_label()}", 3000)
            self._chat_workspace.set_last_latency(time.perf_counter() - turn_started)
            is_talking = bool(
                stream_backend is not None and getattr(stream_backend, "is_speaking", False)
            )
            if not is_talking:
                self._set_orb_state("idle")
            self._update_studio_context_meter()
            self.conversation_updated.emit(conv)
            self.refresh_conversations(select_id=conv_id)

        def _on_cancelled() -> None:
            stream_state["cancelled"] = 1
            if stream_backend is not None:
                stream_backend.interrupt_speech()
            self._set_orb_state("idle")
            self._chat_workspace.abort_assistant_stream()
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage("Generation cancelled", 3000)

        def _on_failed(err: str) -> None:
            stream_state["cancelled"] = 1
            if stream_backend is not None:
                stream_backend.interrupt_speech()
            self._set_orb_state("idle")
            self._chat_workspace.abort_assistant_stream(f"[Error: {err}]")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self._show_error(err)

        handle = self._bridge.submit(
            _stream_turn,
            on_progress=_on_chunk,
            on_succeeded=_on_done,
            on_cancelled=_on_cancelled,
            on_failed=_on_failed,
        )
        self._active_task_handle = handle
        return handle

    def send_agent_task(self, user_request: str) -> AsyncTaskHandle:
        """Execute one policy-controlled AgentEngine run in the background."""
        self._chat_workspace.set_busy(True)
        self._chat_workspace.append_message("You (Agent)", user_request)
        if hasattr(self, "_studio_inspector"):
            self._studio_inspector.start_task(user_request)
        self.statusBar().showMessage("Planning agent task...")
        agent_started = time.perf_counter()
        agent_route = self._get_reflex_router().decide(user_request, is_online=False)
        agent_prefs = getattr(self, "_preferences", None)
        self.capture_and_stage_active_window(
            enabled=bool(getattr(agent_prefs, "active_window_perception_enabled", False)),
            is_private=bool(agent_route.is_private),
        )
        self._set_orb_state("acting", detail=agent_route.model)
        agent_vc = getattr(self._chat_workspace, "voice_controls", None)
        agent_tts_fn = getattr(agent_vc, "is_tts_enabled", None)
        agent_tts_on = bool(agent_tts_fn()) if callable(agent_tts_fn) else False
        agent_backend = getattr(self, "_desktop_voice_backend", None)
        if (
            agent_tts_on
            and agent_backend is not None
            and hasattr(agent_backend, "speak_acknowledgment")
        ):
            agent_backend.speak_acknowledgment(
                agent_route.acknowledgment,
                is_private=agent_route.is_private,
            )
        if hasattr(self, "bind_engine_signals") and hasattr(self, "agent_engine"):
            self.bind_engine_signals(self.agent_engine)

        conv_id = self._active_conversation_id

        async def _run_agent(emit: ProgressEmitter) -> AgentExecutionResult:
            ai = getattr(self._bridge.application, "ai_manager", None)
            if ai is not None:
                self._apply_connectivity_route(ai)
            agent = self._bridge.application.agent_engine

            def _on_progress(progress_event: AgentProgressEvent) -> None:
                emit(progress_event)

            return await agent.run(
                user_request,
                conversation_id=conv_id,
                session_id=self._active_session_id,
                approval_handler=self._approval_bridge,
                on_progress=_on_progress,
            )

        def _on_progress_event(event: object) -> None:
            self._record_agent_tool_card(event)
            if isinstance(event, AgentProgressEvent):
                status_low = event.status.value.lower()
                msg_low = event.message.lower()
                if "approval" in status_low or "approval" in msg_low:
                    self._set_orb_state("approval_needed", detail=event.message[:60])
                self.statusBar().showMessage(f"Agent [{event.status.value}]: {event.message}")
                self.agent_progress_received.emit(event)

        def _on_result(result: object) -> None:
            if not isinstance(result, AgentExecutionResult):
                return
            lines = [result.final_response]
            if result.sources:
                lines.append("\nSources:\n" + "\n".join(f"- {s}" for s in result.sources))
            if result.gaps:
                lines.append("\nGaps:\n" + "\n".join(f"- {g}" for g in result.gaps))
            report = "\n".join(lines)
            self._chat_workspace.append_message(
                f"AURA Agent ({result.status.value})",
                report,
            )
            self._chat_workspace.voice_controls.speak_if_enabled(result.final_response)
            elapsed_sec = (
                float(result.duration_ms) / 1000.0
                if getattr(result, "duration_ms", 0) > 0
                else (time.perf_counter() - agent_started)
            )
            self._chat_workspace.set_last_latency(elapsed_sec)
            self._set_orb_state("idle")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage(
                f"Agent finished ({result.status.value}, {result.tool_calls_used} tool calls)"
                f"{self._routing_mode_label()}",
                5000,
            )
            self.agent_run_finished.emit(result)
            self.notification_requested.emit(
                f"Agent task {result.status.value}",
                result.goal.objective,
            )

        def _on_cancelled() -> None:
            self._chat_workspace.append_message("AURA Agent", "[Task cancelled]")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage("Agent task cancelled", 3000)

        def _on_failed(err: str) -> None:
            self._chat_workspace.append_message("AURA Agent", f"[Error: {err}]")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self._show_error(err)

        handle = self._bridge.submit(
            _run_agent,
            on_progress=_on_progress_event,
            on_succeeded=_on_result,
            on_cancelled=_on_cancelled,
            on_failed=_on_failed,
        )
        self._active_task_handle = handle
        return handle

    def refresh_knowledge_dashboard(self) -> AsyncTaskHandle:
        """Reload PKM index stats and indexed documents."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[Any, tuple[Any, ...]]:
            ks = self._bridge.application.knowledge_service
            stats = await ks.get_stats()
            docs = await ks.list_documents(limit=100)
            return stats, docs

        def _apply(data: object) -> None:
            if not isinstance(data, tuple):
                return
            self._knowledge_dashboard.set_stats(data[0])
            self._knowledge_dashboard.set_documents(data[1])
            k_cnt = getattr(data[0], "document_count", len(data[1]))
            self._update_studio_nav_badges(knowledge_docs=int(k_cnt))

        return self._bridge.submit(_fetch, on_succeeded=_apply, on_failed=self._show_error)

    def _on_knowledge_index_directory(self, directory: str, recursive: bool) -> None:
        async def _idx(_emit: ProgressEmitter) -> Any:
            return await self._bridge.application.knowledge_service.index_directory(
                directory,
                recursive=recursive,
            )

        def _done(_rep: object) -> None:
            self.statusBar().showMessage(f"Indexed knowledge directory: {directory}", 4000)
            self.refresh_knowledge_dashboard()

        self._bridge.submit(_idx, on_succeeded=_done, on_failed=self._show_error)

    def _on_knowledge_search(self, query: str, mode: str) -> None:
        from aura.knowledge.retrieval import SearchMode

        async def _search(_emit: ProgressEmitter) -> Any:
            return await self._bridge.application.knowledge_service.search(
                query,
                mode=SearchMode(mode),
            )

        self._bridge.submit(
            _search,
            on_succeeded=self._knowledge_dashboard.set_search_hits,
            on_failed=self._show_error,
        )

    def _on_knowledge_ask(self, question: str, use_llm_synthesis: bool) -> None:
        async def _ask(_emit: ProgressEmitter) -> Any:
            return await self._bridge.application.knowledge_service.ask(
                question,
                use_llm_synthesis=use_llm_synthesis,
            )

        self._bridge.submit(
            _ask,
            on_succeeded=self._knowledge_dashboard.set_grounded_answer,
            on_failed=self._show_error,
        )

    def _on_knowledge_delete_document(self, document_id: str) -> None:
        async def _del(_emit: ProgressEmitter) -> Any:
            return await self._bridge.application.knowledge_service.delete_document(document_id)

        def _done(deleted: object) -> None:
            if deleted:
                self.statusBar().showMessage(f"Removed knowledge document: {document_id}", 4000)
            else:
                self.statusBar().showMessage(f"Knowledge document not found: {document_id}", 4000)
            self.refresh_knowledge_dashboard()

        self._bridge.submit(_del, on_succeeded=_done, on_failed=self._show_error)

    def _get_voice_service(self) -> Any:
        app = getattr(self._bridge, "application", None)
        return getattr(app, "voice_service", None)

    def _attach_voice_service_if_available(self) -> None:
        svc = self._get_voice_service()
        if svc is None:
            return
        if not self._chat_workspace.voice_controls.is_available:
            bridge = self._bridge
            on_err = self._show_error

            voice_controls = self._chat_workspace.voice_controls

            class _VoiceServiceBackendAdapter:
                def start_listening(self) -> None:
                    svc.push_to_talk_start()
                    voice_controls.apply_session_snapshot(svc.snapshot())

                def stop_listening(self) -> None:
                    if not bridge.is_running:
                        svc.interrupt()
                        voice_controls.apply_session_snapshot(svc.snapshot())
                        return

                    async def _stop_and_transcribe(_emit: ProgressEmitter) -> object:
                        return await svc.push_to_talk_stop_and_transcribe()

                    def _on_transcribed(res: object) -> None:
                        voice_controls.apply_session_snapshot(svc.snapshot())
                        txt = str(getattr(res, "text", "") or "").strip()
                        if txt:
                            voice_controls.deliver_transcript(txt)

                    bridge.submit(
                        _stop_and_transcribe,
                        on_succeeded=_on_transcribed,
                        on_failed=on_err,
                    )

                def speak(self, text: str) -> None:
                    if not bridge.is_running:
                        return

                    async def _speak(_emit: ProgressEmitter) -> None:
                        await svc.speak_response(text)

                    bridge.submit(_speak, on_failed=on_err)

            self._chat_workspace.voice_controls.set_backend(_VoiceServiceBackendAdapter())
        self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def _on_voice_ptt_pressed(self) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.push_to_talk_start()
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def _on_voice_ptt_released(self) -> None:
        svc = self._get_voice_service()
        if svc is None or not self._bridge.is_running:
            return

        async def _transcribe(_emit: ProgressEmitter) -> Any:
            return await svc.push_to_talk_stop_and_transcribe()

        def _on_done(res: object) -> None:
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())
            txt = str(getattr(res, "text", "") or "").strip()
            if txt:
                self._chat_workspace.voice_controls.deliver_transcript(txt)

        self._bridge.submit(_transcribe, on_succeeded=_on_done, on_failed=self._show_error)

    def _on_voice_interrupt(self) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.interrupt()
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())
        self.cancel_active_task()

    def _on_voice_microphone_selected(self, device_id: str) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.select_microphone(device_id)
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def _on_voice_selected(self, voice_name: str) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.set_voice(voice_name)
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def _on_voice_vad_toggled(self, enabled: bool) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.set_vad_enabled(enabled)
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def _on_voice_wake_word_toggled(self, enabled: bool) -> None:
        svc = self._get_voice_service()
        if svc is not None:
            svc.set_wake_word_enabled(enabled)
            self._chat_workspace.voice_controls.apply_session_snapshot(svc.snapshot())

    def cancel_active_task(self) -> bool:
        """Cancel the currently running chat stream or agent task."""
        if self._active_task_handle is not None and not self._active_task_handle.is_done:
            return self._active_task_handle.cancel()
        return False

    def _set_background_ui_timers_paused(self, paused: bool) -> None:
        """Pause visual telemetry and connectivity timers while hidden or minimized."""
        self._ui_timers_paused = bool(paused)
        tel_timer = getattr(self, "_studio_telemetry_timer", None)
        conn_timer = getattr(self, "_connectivity_timer", None)
        if paused:
            if tel_timer is not None and tel_timer.isActive():
                tel_timer.stop()
            if conn_timer is not None and conn_timer.isActive():
                conn_timer.stop()
            return

        app_obj = getattr(getattr(self, "_bridge", None), "application", None)
        env_name = getattr(getattr(app_obj, "settings", None), "environment", None)
        if tel_timer is not None and env_name != "testing" and not tel_timer.isActive():
            tel_timer.start()
        if (
            conn_timer is not None
            and str(getattr(self, "_connectivity_mode", "auto")) == "auto"
            and not conn_timer.isActive()
        ):
            conn_timer.start()

    def hideEvent(self, event: object) -> None:  # noqa: N802 - Qt override
        self._set_background_ui_timers_paused(True)
        super().hideEvent(event)  # type: ignore[arg-type]

    def showEvent(self, event: object) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)  # type: ignore[arg-type]
        if not self.isMinimized():
            self._set_background_ui_timers_paused(False)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._set_background_ui_timers_paused(self.isMinimized() or not self.isVisible())

    def closeEvent(self, event: QCloseEvent) -> None:
        """Minimize to tray when configured, otherwise shut down cleanly."""
        keep_in_tray = bool(
            not getattr(self, "_force_closing", False)
            and getattr(self, "_enable_tray", False)
            and getattr(getattr(self, "_preferences", None), "minimize_to_tray", False)
            and (
                (
                    getattr(self, "_tray", None) is not None
                    and getattr(self._tray, "is_available", False)
                )
                or getattr(self, "_system_tray", None) is not None
            )
        )
        if keep_in_tray:
            event.ignore()
            self.minimize_to_tray()
            return

        self.stop_health_polling()
        self.stop_web_watcher_polling()
        self.stop_telegram_polling()
        self.stop_vault_sync_polling()
        self.stop_mail_triage_polling()
        conn_timer = getattr(self, "_connectivity_timer", None)
        if conn_timer is not None:
            conn_timer.stop()
        tel_timer = getattr(self, "_studio_telemetry_timer", None)
        if tel_timer is not None:
            tel_timer.stop()
        self._section7_runner = None
        self._follow_up_tracker = None
        self._hybrid_router = None
        self._mcp_registry = None
        self._messaging_bridge = None
        self._notes_connector = None
        self._mail_client = None
        self._telegram_transport = None
        self._notes_vault_dir = None
        tray = getattr(self, "_system_tray", None)
        if tray is not None:
            tray.cleanup()
        voice_backend = getattr(self, "_desktop_voice_backend", None)
        if voice_backend is not None and hasattr(voice_backend, "shutdown_stream"):
            voice_backend.shutdown_stream()
        orb = getattr(self, "_companion_orb", None)
        if orb is not None:
            orb.hide()
            orb.close()

        if hasattr(self, "_active_task_handle"):
            self.cancel_active_task()
        workflow_controller = getattr(self, "_workflow_controller", None)
        if workflow_controller is not None:
            workflow_controller.cancel_active()
        approval_bridge = getattr(self, "_approval_bridge", None)
        if approval_bridge is not None:
            approval_bridge.close()
        if getattr(self, "_tray", None) is not None:
            self._tray.hide()
        self.quit_requested.emit()
        super().closeEvent(event)

    def _connect_workflow_signals(self) -> None:
        """Connect WorkflowView signals through WorkflowController."""
        self._workflow_controller.connect_signals()

    def refresh_workflow_runs(self) -> AsyncTaskHandle | None:
        """Refresh persisted workflow runs list via WorkflowController."""
        return self._workflow_controller.refresh_runs()

    def refresh_integrations_view(self) -> AsyncTaskHandle:
        """Reload Phase 13 external integrations via IntegrationsController."""
        return self._integrations_controller.refresh()

    def connect_integration(
        self,
        provider: str,
        account_label: str,
        access_token: str,
        scope_preset: str,
    ) -> AsyncTaskHandle:
        """Connect an external integration via IntegrationsController."""
        return self._integrations_controller.connect(
            provider, account_label, access_token, scope_preset
        )

    def disconnect_integration(self, provider: str) -> AsyncTaskHandle:
        """Revoke and disconnect an integration via IntegrationsController."""
        return self._integrations_controller.disconnect(provider)

    def refresh_vision_view(self) -> AsyncTaskHandle:
        """Reload Phase 14 multimodal state via VisionController."""
        return self._vision_controller.refresh()

    def analyze_multimodal_from_ui(
        self,
        task_kind: str,
        file_path: str,
        page_number: int,
        prompt: str,
        screenshot_authorized: bool,
    ) -> AsyncTaskHandle:
        """Run a multimodal analysis task via VisionController."""
        return self._vision_controller.analyze(
            task_kind, file_path, page_number, prompt, screenshot_authorized
        )

    def approve_multimodal_fix(self, action_id: str) -> AsyncTaskHandle:
        """Approve a proposed multimodal fix via VisionController."""
        return self._vision_controller.approve_fix(action_id)

    def refresh_proactive_view(self) -> AsyncTaskHandle:
        """Reload Phase 15 proactive dashboard state via ProactiveController."""
        return self._proactive_controller.refresh()

    def pause_proactive_scheduler(self) -> AsyncTaskHandle:
        """Pause the global proactive scheduler via ProactiveController."""
        return self._proactive_controller.pause_scheduler()

    def resume_proactive_scheduler(self) -> AsyncTaskHandle:
        """Resume the global proactive scheduler via ProactiveController."""
        return self._proactive_controller.resume_scheduler()

    def tick_proactive_scheduler(self) -> AsyncTaskHandle:
        """Run one due-task scheduler tick via ProactiveController."""
        return self._proactive_controller.tick_scheduler()

    def schedule_proactive_task_from_ui(self, payload: dict[str, Any]) -> AsyncTaskHandle:
        """Schedule a proactive task via ProactiveController."""
        return self._proactive_controller.schedule_task(payload)

    def manage_proactive_task_from_ui(self, task_id: str, operation: str) -> AsyncTaskHandle:
        """Manage a scheduled proactive task via ProactiveController."""
        return self._proactive_controller.manage_task(task_id, operation)

    def update_proactive_notification_from_ui(
        self,
        notification_id: str,
        operation: str,
        snooze_minutes: int = 15,
    ) -> AsyncTaskHandle:
        """Update a proactive notification via ProactiveController."""
        return self._proactive_controller.update_notification(
            notification_id, operation, snooze_minutes
        )

    def attach_section7_runner(self, runner: Any, tracker: Any | None = None) -> None:
        """Attach a Section 7 runner and optional follow-up tracker to MainWindow."""
        self._section7_runner = runner
        if tracker is not None:
            self._follow_up_tracker = tracker

    def ingest_follow_up_commitments(self, text: str, *, source: str = "chat") -> list[Any]:
        """Extract and persist follow-up commitments when a tracker is attached."""
        if self._follow_up_tracker is None:
            return []
        return list(self._follow_up_tracker.ingest_text(text, source=source))

    def collect_follow_up_nudges(self, *, lead_hours: int = 24) -> list[Any]:
        """Collect due follow-up nudges and surface them via status/notifications."""
        if self._follow_up_tracker is None:
            return []
        from datetime import timedelta

        nudges = list(
            self._follow_up_tracker.collect_due_nudges(lead_window=timedelta(hours=lead_hours))
        )
        for nudge in nudges:
            self._on_automation_status_message(nudge.message)
        return nudges

    async def dispatch_section7_event_async(
        self,
        event: dict[str, Any],
        *,
        context: dict[str, Any] | None = None,
        ingest_text: str | None = None,
        ingest_source: str = "chat",
    ) -> Any:
        """Dispatch an event through the attached ProactiveSection7Runner."""
        if self._section7_runner is None:
            return None
        report = await self._section7_runner.dispatch_event(
            event,
            context=context,
            ingest_text=ingest_text,
            ingest_source=ingest_source,
        )
        for nudge in report.nudges:
            self._on_automation_status_message(nudge.message)
        return report

    def attach_section8_ecosystem(
        self,
        *,
        router: Any = None,
        mcp_registry: Any = None,
        messaging_bridge: Any = None,
        notes_connector: Any = None,
        notes_vault_dir: Path | None = None,
        notes_vault_target: str = "obsidian",
        mail_client: Any = None,
        telegram_transport: Any = None,
    ) -> None:
        """Attach Section 8 router, MCP registry, bridges, and transports to MainWindow."""
        if router is not None:
            self._hybrid_router = router
        if mcp_registry is not None:
            self._mcp_registry = mcp_registry
        if messaging_bridge is not None:
            self._messaging_bridge = messaging_bridge
        if notes_connector is not None:
            self._notes_connector = notes_connector
        if notes_vault_dir is not None:
            self._notes_vault_dir = Path(notes_vault_dir)
            self._notes_vault_target = notes_vault_target
        if mail_client is not None:
            self._mail_client = mail_client
        self._notified_urgent_mail_ids.clear()
        if telegram_transport is not None:
            self._telegram_transport = telegram_transport
        self._refresh_section8_integrations_view()

    def sync_notes_vault(self, vault_dir: Path, *, target: str = "obsidian") -> list[Any]:
        """Synchronize a local Markdown/Obsidian directory via NotesKnowledgeSyncConnector."""
        if self._notes_connector is None:
            return []
        return list(self._notes_connector.sync_vault_directory(vault_dir, target=target))

    async def fetch_and_triage_unread_mail_async(
        self,
        *,
        limit: int = 10,
    ) -> dict[str, list[Any]]:
        """Fetch unread IMAP messages and triage them into urgent and normal lists."""
        if self._mail_client is None:
            return {"urgent": [], "normal": []}
        from aura.integrations.calendar_email import ProductivityMailCalendarBridge

        messages = await self._mail_client.fetch_unread_messages(limit=limit)
        return ProductivityMailCalendarBridge().triage_inbox(messages)

    async def poll_telegram_updates_async(self) -> list[Any]:
        """Poll Telegram Bot updates and route authorized messages through the bridge."""
        if self._telegram_transport is None or self._messaging_bridge is None:
            return []
        results = await self._telegram_transport.poll_once(self._messaging_bridge)
        return list(results)

    async def close_section8_transports_async(self) -> None:
        """Close active Section 8 external transports such as stdio MCP servers."""
        self.stop_telegram_polling()
        self.stop_vault_sync_polling()
        self.stop_mail_triage_polling()
        if self._mcp_registry is not None:
            await self._mcp_registry.close_all()

    @property
    def telegram_poll_timer(self) -> QTimer:
        """Return the QTimer driving periodic TelegramBotTransport polling."""
        return self._telegram_poll_timer

    @property
    def is_telegram_polling_active(self) -> bool:
        """Return True while periodic background Telegram polling is active."""
        timer = getattr(self, "_telegram_poll_timer", None)
        return bool(timer is not None and timer.isActive())

    @property
    def vault_sync_timer(self) -> QTimer:
        """Return the QTimer driving periodic Markdown/Obsidian vault sync."""
        return self._vault_sync_timer

    @property
    def is_vault_sync_polling_active(self) -> bool:
        """Return True while periodic background vault sync polling is active."""
        timer = getattr(self, "_vault_sync_timer", None)
        return bool(timer is not None and timer.isActive())

    @property
    def mail_triage_timer(self) -> QTimer:
        """Return the QTimer driving periodic IMAP unread mail triage."""
        return self._mail_triage_timer

    @property
    def is_mail_triage_polling_active(self) -> bool:
        """Return True while periodic background IMAP mail triage polling is active."""
        timer = getattr(self, "_mail_triage_timer", None)
        return bool(timer is not None and timer.isActive())

    def set_section8_alert_sink(
        self,
        sink: Callable[[str, str], None] | None,
    ) -> None:
        """Set optional custom notification sink (title, message) for Section 8 alerts."""
        self._section8_alert_sink = sink

    def set_notes_vault_directory(
        self,
        vault_dir: Path | None,
        *,
        target: str = "obsidian",
    ) -> None:
        """Configure target local Markdown/Obsidian directory for background vault sync."""
        self._notes_vault_dir = Path(vault_dir) if vault_dir is not None else None
        self._notes_vault_target = target

    def _notify_section8_tray(self, title: str, message: str) -> None:
        if self._section8_alert_sink is not None:
            self._section8_alert_sink(title, message)
        tray = getattr(self, "_system_tray", None)
        if tray is not None:
            tray.notify(title, message)

    def start_telegram_polling(self, interval_ms: int | None = None) -> None:
        """Start or restart periodic background TelegramBotTransport polling."""
        resolved = self._section8_poll_interval_ms if interval_ms is None else int(interval_ms)
        if resolved <= 0:
            raise ValueError("interval_ms must be positive when starting Telegram polling.")
        self._telegram_poll_timer.setInterval(resolved)
        self._telegram_poll_timer.start()

    def stop_telegram_polling(self) -> None:
        """Stop periodic Telegram polling and cancel any in-flight poll handle."""
        timer = getattr(self, "_telegram_poll_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        handle = getattr(self, "_telegram_poll_task_handle", None)
        if handle is not None and hasattr(handle, "is_done") and not handle.is_done:
            if hasattr(handle, "cancel"):
                handle.cancel()
        self._telegram_poll_task_handle = None
        self._telegram_poll_in_flight = False

    def trigger_telegram_poll_check(self) -> bool:
        """Schedule a non-blocking Telegram update poll; returns False if busy or unconfigured."""
        if self._force_closing or self._telegram_poll_in_flight:
            return False
        if self._telegram_transport is None or self._messaging_bridge is None:
            return False
        bridge = getattr(self, "_bridge", None)
        bridge_running = bool(
            getattr(bridge, "is_running", False) or getattr(bridge, "is_thread_alive", False)
        )
        if bridge is None or not bridge_running:
            return False

        self._telegram_poll_in_flight = True

        def _on_done(results: Any) -> None:
            if not isinstance(results, Sequence):
                return
            authorized = [r for r in results if getattr(r, "authorized", False)]
            if not authorized:
                return
            latest = str(getattr(authorized[-1], "response_text", "")).replace("\n", " ").strip()
            preview = latest[:120]
            summary = f"{len(authorized)} authorized Telegram command(s): {preview}"
            self._notify_section8_tray("AURA Telegram", summary)
            self._on_automation_status_message(summary)

        def _on_err(err_msg: str) -> None:
            logging.getLogger("aura.ui.main_window").warning(
                "Telegram background poll failed: %s",
                err_msg,
            )

        def _on_finished() -> None:
            self._telegram_poll_in_flight = False
            self._telegram_poll_task_handle = None

        coro = self.poll_telegram_updates_async()
        try:
            handle = bridge.submit(
                coro,
                on_succeeded=_on_done,
                on_failed=_on_err,
                on_finished=_on_finished,
            )
        except Exception as exc:
            coro.close()
            self._telegram_poll_in_flight = False
            logging.getLogger("aura.ui.main_window").warning(
                "Failed scheduling Telegram poll: %s",
                exc,
            )
            return False

        self._telegram_poll_task_handle = handle
        return True

    def _on_telegram_poll_tick(self) -> None:
        if self._force_closing or not self._is_bridge_available():
            return
        try:
            self.trigger_telegram_poll_check()
        except Exception as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Background telegram poll failed: %s", exc
            )

    def start_vault_sync_polling(
        self,
        interval_ms: int | None = None,
        *,
        vault_dir: Path | None = None,
        target: str = "obsidian",
    ) -> None:
        """Start or restart periodic background Markdown/Obsidian vault synchronization."""
        if vault_dir is not None:
            self.set_notes_vault_directory(vault_dir, target=target)
        resolved = self._section8_poll_interval_ms if interval_ms is None else int(interval_ms)
        if resolved <= 0:
            raise ValueError("interval_ms must be positive when starting vault sync polling.")
        self._vault_sync_timer.setInterval(resolved)
        self._vault_sync_timer.start()

    def stop_vault_sync_polling(self) -> None:
        """Stop periodic vault sync polling and cancel any in-flight sync handle."""
        timer = getattr(self, "_vault_sync_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        handle = getattr(self, "_vault_sync_task_handle", None)
        if handle is not None and hasattr(handle, "is_done") and not handle.is_done:
            if hasattr(handle, "cancel"):
                handle.cancel()
        self._vault_sync_task_handle = None
        self._vault_sync_in_flight = False

    async def _sync_notes_vault_async(
        self,
        vault_dir: Path,
        *,
        target: str = "obsidian",
    ) -> list[Any]:
        return await asyncio.to_thread(self.sync_notes_vault, vault_dir, target=target)

    def trigger_vault_sync_check(
        self,
        *,
        vault_dir: Path | None = None,
        target: str | None = None,
    ) -> bool:
        """Schedule a non-blocking Markdown vault sync; returns False if busy or unconfigured."""
        if self._force_closing or self._vault_sync_in_flight:
            return False
        resolved_dir = Path(vault_dir) if vault_dir is not None else self._notes_vault_dir
        if self._notes_connector is None or resolved_dir is None:
            return False
        bridge = getattr(self, "_bridge", None)
        bridge_running = bool(
            getattr(bridge, "is_running", False) or getattr(bridge, "is_thread_alive", False)
        )
        if bridge is None or not bridge_running:
            return False

        resolved_target = target if target is not None else self._notes_vault_target
        self._vault_sync_in_flight = True

        def _on_done(records: Any) -> None:
            if not isinstance(records, Sequence) or len(records) == 0:
                return
            summary = f"Synced {len(records)} note(s) with {resolved_dir.name}"
            self._notify_section8_tray("AURA Notes Sync", summary)
            self._on_automation_status_message(summary)

        def _on_err(err_msg: str) -> None:
            logging.getLogger("aura.ui.main_window").warning(
                "Background vault sync failed: %s",
                err_msg,
            )

        def _on_finished() -> None:
            self._vault_sync_in_flight = False
            self._vault_sync_task_handle = None

        coro = self._sync_notes_vault_async(resolved_dir, target=resolved_target)
        try:
            handle = bridge.submit(
                coro,
                on_succeeded=_on_done,
                on_failed=_on_err,
                on_finished=_on_finished,
            )
        except Exception as exc:
            coro.close()
            self._vault_sync_in_flight = False
            logging.getLogger("aura.ui.main_window").warning(
                "Failed scheduling background vault sync: %s",
                exc,
            )
            return False

        self._vault_sync_task_handle = handle
        return True

    def _on_vault_sync_tick(self) -> None:
        if self._force_closing or not self._is_bridge_available():
            return
        try:
            self.trigger_vault_sync_check()
        except Exception as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Background vault sync tick failed: %s", exc
            )

    def start_mail_triage_polling(
        self,
        interval_ms: int | None = None,
        *,
        limit: int | None = None,
    ) -> None:
        """Start or restart periodic background IMAP unread mail triage."""
        if limit is not None:
            self._mail_triage_fetch_limit = max(1, int(limit))
        resolved = self._section8_poll_interval_ms if interval_ms is None else int(interval_ms)
        if resolved <= 0:
            raise ValueError("interval_ms must be positive when starting mail triage polling.")
        self._mail_triage_timer.setInterval(resolved)
        self._mail_triage_timer.start()

    def stop_mail_triage_polling(self) -> None:
        """Stop periodic mail triage polling and cancel any in-flight triage handle."""
        timer = getattr(self, "_mail_triage_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        handle = getattr(self, "_mail_triage_task_handle", None)
        if handle is not None and hasattr(handle, "is_done") and not handle.is_done:
            if hasattr(handle, "cancel"):
                handle.cancel()
        self._mail_triage_task_handle = None
        self._mail_triage_in_flight = False

    def trigger_mail_triage_check(self, *, limit: int | None = None) -> bool:
        """Schedule a non-blocking IMAP mail triage poll; returns False if busy or unconfigured."""
        if self._force_closing or self._mail_triage_in_flight:
            return False
        if self._mail_client is None:
            return False
        bridge = getattr(self, "_bridge", None)
        bridge_running = bool(
            getattr(bridge, "is_running", False) or getattr(bridge, "is_thread_alive", False)
        )
        if bridge is None or not bridge_running:
            return False

        resolved_limit = max(
            1,
            int(limit) if limit is not None else self._mail_triage_fetch_limit,
        )
        self._mail_triage_in_flight = True

        def _on_done(triaged: Any) -> None:
            if not isinstance(triaged, dict):
                return
            urgent_items = triaged.get("urgent")
            if not isinstance(urgent_items, Sequence) or isinstance(urgent_items, (str, bytes)):
                return

            fresh_urgent: list[Any] = []
            for item in urgent_items:
                msg_id = str(getattr(item, "message_id", "")).strip()
                if msg_id and msg_id in self._notified_urgent_mail_ids:
                    continue
                if msg_id:
                    if len(self._notified_urgent_mail_ids) >= 500:
                        self._notified_urgent_mail_ids.clear()
                    self._notified_urgent_mail_ids.add(msg_id)
                fresh_urgent.append(item)

            if not fresh_urgent:
                return

            latest = fresh_urgent[-1]
            sender = " ".join(str(getattr(latest, "sender", "unknown")).split()) or "unknown"
            subject = (
                " ".join(str(getattr(latest, "subject", "(no subject)")).split()) or "(no subject)"
            )
            if len(fresh_urgent) == 1:
                summary = f"1 urgent email from {sender}: {subject}"[:180]
            else:
                summary = (f"{len(fresh_urgent)} urgent emails (latest from {sender}: {subject})")[
                    :180
                ]
            self._notify_section8_tray("AURA Urgent Mail", summary)
            self._on_automation_status_message(summary)

        def _on_err(err_msg: str) -> None:
            logging.getLogger("aura.ui.main_window").warning(
                "Mail triage background poll failed: %s",
                err_msg,
            )

        def _on_finished() -> None:
            self._mail_triage_in_flight = False
            self._mail_triage_task_handle = None

        coro = self.fetch_and_triage_unread_mail_async(limit=resolved_limit)
        try:
            handle = bridge.submit(
                coro,
                on_succeeded=_on_done,
                on_failed=_on_err,
                on_finished=_on_finished,
            )
        except Exception as exc:
            coro.close()
            self._mail_triage_in_flight = False
            logging.getLogger("aura.ui.main_window").warning(
                "Failed scheduling background mail triage: %s",
                exc,
            )
            return False

        self._mail_triage_task_handle = handle
        return True

    def _on_mail_triage_tick(self) -> None:
        if self._force_closing or not self._is_bridge_available():
            return
        try:
            self.trigger_mail_triage_check()
        except Exception as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Background mail triage tick failed: %s", exc
            )

    def _refresh_section8_integrations_view(self) -> None:
        """Push current Section 8 router, MCP, and bridge state to IntegrationsView."""
        self._integrations_view.set_section8_state(
            router=self._hybrid_router,
            mcp_registry=self._mcp_registry,
            messaging_bridge=self._messaging_bridge,
        )

    def _on_section8_router_cloud_toggled(self, enabled: bool) -> None:
        """Update HybridModelRouter cloud escalation setting from IntegrationsView."""
        if self._hybrid_router is not None:
            self._hybrid_router.cloud_enabled = bool(enabled)
        self._refresh_section8_integrations_view()

    def _on_section8_allow_sender_requested(self, platform: str, sender_id: str) -> None:
        """Authorize a remote messaging sender from IntegrationsView controls."""
        sender = sender_id.strip()
        if self._messaging_bridge is None or not sender:
            return
        from aura.integrations.messaging_bridge import MessagingPlatform

        try:
            plat = MessagingPlatform(platform.strip().lower())
        except ValueError:
            return
        self._messaging_bridge.allow_sender(plat, sender)
        self._refresh_section8_integrations_view()

    def route_model_prompt(
        self,
        prompt: str,
        *,
        is_online: bool = True,
        require_local_only: bool = False,
        force_cloud: bool = False,
        context: dict[str, Any] | None = None,
    ) -> Any:
        """Evaluate local vs. cloud routing for a prompt via HybridModelRouter."""
        if self._hybrid_router is None:
            return None
        return self._hybrid_router.decide(
            prompt,
            is_online=is_online,
            require_local_only=require_local_only,
            force_cloud=force_cloud,
            context=context,
        )

    def discover_mcp_tools(self, server_name: str | None = None) -> list[Any]:
        """Discover MCP tools across attached servers."""
        if self._mcp_registry is None:
            return []
        return list(self._mcp_registry.discover_tools(server_name))

    async def handle_remote_bot_message_async(self, message: Any) -> Any:
        """Dispatch an incoming bot message through RemoteMessagingBridge."""
        if self._messaging_bridge is None:
            return None
        result = await self._messaging_bridge.handle_message(message)
        if result.authorized:
            self._on_automation_status_message(result.response_text)
        return result

    def _setup_command_palette_shortcut(self) -> None:
        self._command_palette_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self._command_palette_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._command_palette_shortcut.activated.connect(self.open_command_palette)
        self._canvas_toggle_shortcut = QShortcut(QKeySequence("Ctrl+Shift+E"), self)
        self._canvas_toggle_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._canvas_toggle_shortcut.activated.connect(self.toggle_canvas_pane)
        self._quick_ask_shortcut = QShortcut(QKeySequence("Alt+Space"), self)
        self._quick_ask_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._quick_ask_shortcut.activated.connect(self.toggle_quick_ask_overlay)

    def _collect_command_palette_entries(self) -> list[CommandEntry]:
        entries: list[CommandEntry] = [
            CommandEntry(
                entry_id="action:new_chat",
                title="New Conversation",
                category="Action",
                subtitle="Start a fresh chat thread",
                keywords="create chat new thread",
                callback=lambda: (self.select_page("chat"), self.create_new_conversation()),
            ),
            CommandEntry(
                entry_id="action:toggle_theme",
                title="Toggle Light / Dark Theme",
                category="Action",
                subtitle="Switch desktop appearance",
                keywords="dark light theme appearance color",
                callback=self._on_toggle_theme,
            ),
            CommandEntry(
                entry_id="action:refresh_models",
                title="Refresh AI Models",
                category="Action",
                subtitle="Reload available local and online providers",
                keywords="models ollama provider reload",
                callback=lambda: self.refresh_models(refresh=True),
            ),
            CommandEntry(
                entry_id="action:quick_ask",
                title="Open Quick-Ask Overlay (Alt+Space)",
                category="Action",
                subtitle="Launch the floating quick-ask prompt bar",
                keywords="quick ask overlay alt space spotlight floating prompt",
                callback=self.open_quick_ask_overlay,
            ),
            CommandEntry(
                entry_id="action:minimize_to_tray",
                title="Minimize AURA to System Tray",
                category="Action",
                subtitle="Hide main window to the Windows system tray",
                keywords="system tray minimize hide background",
                callback=self.minimize_to_tray,
            ),
            CommandEntry(
                entry_id="action:edit_last_message",
                title="Edit & Branch Last Message",
                category="Action",
                subtitle="Edit the latest prompt in-place and fork a new branch",
                keywords="edit branch fork message prompt history",
                callback=self.edit_last_user_message,
            ),
            CommandEntry(
                entry_id="action:cycle_branch",
                title="Switch Conversation Branch",
                category="Action",
                subtitle="Switch between alternate branches on the active conversation",
                keywords="branch switch alternate fork history 1/2",
                callback=self.switch_active_conversation_branch,
            ),
            CommandEntry(
                entry_id="action:toggle_canvas",
                title="Toggle Canvas Split-Pane Editor",
                category="Action",
                subtitle="Open or hide the side-by-side Markdown/code editor (Ctrl+Shift+E)",
                keywords="canvas split pane editor markdown code preview draft",
                callback=self.toggle_canvas_pane,
            ),
            CommandEntry(
                entry_id="action:prompt_templates",
                title="Prompt Templates & Slash Commands",
                category="Action",
                subtitle="Browse, insert, or create /summarize, /code, /plan prompts",
                keywords="slash command prompt template library summarize code plan research",
                callback=lambda: (
                    self.select_page("chat"),
                    self._chat_workspace.open_prompt_template_library(),
                ),
            ),
            CommandEntry(
                entry_id="action:focus_search",
                title="Search Conversations",
                category="Action",
                subtitle="Jump to sidebar message search",
                keywords="find search filter messages",
                callback=self._focus_sidebar_search,
            ),
            CommandEntry(
                entry_id="action:cancel_task",
                title="Cancel Active Generation / Task",
                category="Action",
                subtitle="Stop currently running response or agent run",
                keywords="stop abort cancel stream",
                callback=self.cancel_active_task,
            ),
        ]

        # Dynamically list registered workspace pages
        nav_list = getattr(self, "_nav_list", None)
        page_keys = getattr(self, "_page_keys", None)
        if nav_list is not None and isinstance(page_keys, (list, tuple)):
            for idx, page_key in enumerate(page_keys):
                item = nav_list.item(idx) if idx < nav_list.count() else None
                label = item.text() if item is not None else str(page_key).title()
                entries.append(
                    CommandEntry(
                        entry_id=f"page:{page_key}",
                        title=f"Go to {label}",
                        category="Page",
                        subtitle=f"Open {label} workspace",
                        keywords=f"navigate open view {page_key} {label}",
                        callback=lambda key=str(page_key): self.select_page(key),
                    )
                )
        else:
            pages = getattr(self, "_pages", {})
            if isinstance(pages, dict):
                for page_key in pages:
                    label = str(page_key).replace("_", " ").title()
                    entries.append(
                        CommandEntry(
                            entry_id=f"page:{page_key}",
                            title=f"Go to {label}",
                            category="Page",
                            subtitle=f"Open {label} workspace",
                            keywords=f"navigate open view {page_key} {label}",
                            callback=lambda key=str(page_key): self.select_page(key),
                        )
                    )

        # List projects from sidebar
        projects = getattr(self._sidebar, "_projects", [])
        if isinstance(projects, list) and projects:
            entries.append(
                CommandEntry(
                    entry_id="project:__all__",
                    title="Filter: All Projects",
                    category="Project",
                    subtitle="Show conversations across every project",
                    keywords="project filter reset all",
                    callback=lambda: self._select_sidebar_project(""),
                )
            )
            for proj in projects:
                entries.append(
                    CommandEntry(
                        entry_id=f"project:{proj}",
                        title=f"Filter Project: {proj}",
                        category="Project",
                        subtitle="Scope sidebar to this project",
                        keywords=f"project folder {proj}",
                        callback=lambda name=str(proj): self._select_sidebar_project(name),
                    )
                )

        # List conversations from sidebar
        ordered_ids = getattr(self._sidebar, "_ordered_ids", [])
        conversations = getattr(self._sidebar, "_conversations", {})
        meta_by_id = getattr(self._sidebar, "_meta_by_id", {})
        if isinstance(ordered_ids, list) and isinstance(conversations, dict):
            for cid in ordered_ids:
                conv = conversations.get(cid)
                if conv is None:
                    continue
                title = (getattr(conv, "title", None) or "Untitled conversation").strip()
                meta = meta_by_id.get(cid) if isinstance(meta_by_id, dict) else None
                project_name = getattr(meta, "project", "") if meta is not None else ""
                subtitle = f"Project: {project_name}" if project_name else "Open conversation"
                entries.append(
                    CommandEntry(
                        entry_id=f"conv:{cid}",
                        title=title,
                        category="Chat",
                        subtitle=subtitle,
                        keywords=f"chat conversation thread {title} {project_name}",
                        callback=lambda target=cid: (
                            self.select_page("chat"),
                            self.load_conversation(target),
                        ),
                    )
                )

        return entries

    def _focus_sidebar_search(self) -> None:
        self.select_page("chat")
        search_input = getattr(self._sidebar, "_search_input", None)
        if search_input is not None:
            search_input.setFocus()
            search_input.selectAll()

    def _select_sidebar_project(self, project_name: str) -> None:
        self.select_page("chat")
        if hasattr(self._sidebar, "select_project"):
            self._sidebar.select_project(project_name)

    def build_command_palette(self) -> CommandPaletteDialog:
        """Build a populated Command Palette dialog without blocking on exec()."""
        return CommandPaletteDialog(
            self._collect_command_palette_entries(),
            parent=self,
            is_dark=self._is_dark_theme_active(),
        )

    def open_command_palette(self) -> int:
        """Open the Ctrl+K Command Palette modal dialog."""
        dialog = self.build_command_palette()
        return dialog.exec()

    def _record_agent_tool_card(self, event: object) -> None:
        tool_name = getattr(event, "tool_name", None)
        if not tool_name:
            return
        status = str(getattr(event, "status", None) or getattr(event, "stage", "RUNNING"))
        inputs = getattr(event, "arguments", None) or getattr(event, "inputs", None)
        output = getattr(event, "output", None) or getattr(event, "message", None)
        latency_ms = getattr(event, "latency_ms", None) or getattr(event, "duration_ms", None)
        permission_tier = str(getattr(event, "permission_tier", "[Auto]"))
        self._chat_workspace.add_tool_card(
            str(tool_name),
            inputs=inputs,
            output=output,
            latency_ms=float(latency_ms) if isinstance(latency_ms, (int, float)) else None,
            status=status,
            permission_tier=permission_tier,
        )

    def _on_run_code_in_sandbox_requested(self, language: str, code: str) -> None:
        reply = QMessageBox.question(
            self,
            "[Ask First] Run Code in Sandbox",
            f"Run this {language} snippet through Agent (Tools) mode?\n\n"
            "Review the code carefully before approving execution.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.confirm_and_run_in_sandbox(language, code, approved=True)

    def confirm_and_run_in_sandbox(
        self,
        language: str,
        code: str,
        *,
        approved: bool = False,
    ) -> bool:
        """Execute a code snippet via Agent mode only when explicitly approved."""
        if not approved:
            return False
        self.select_page("chat")
        self._chat_workspace.set_mode("agent")
        prompt = (
            f"Run this {language} snippet in a sandboxed environment and report the output:\n"
            f"```{language}\n{code}\n```"
        )
        self._chat_workspace.set_input_text(prompt)
        return True

    def _is_dark_theme_active(self) -> bool:
        tm = getattr(self, "_theme_manager", None)
        if tm is not None:
            for attr in ("is_dark", "dark_mode"):
                val = getattr(tm, attr, None)
                if isinstance(val, bool):
                    return val
            for attr in ("current_theme", "theme", "mode", "_current_theme", "_theme"):
                val = getattr(tm, attr, None)
                if val is not None:
                    label = str(getattr(val, "value", val)).lower()
                    if "dark" in label:
                        return True
                    if "light" in label:
                        return False
        return False

    def _sync_theme_to_widgets(self) -> None:
        """Apply unified Dark/Light QSS and restyle custom widgets in sync."""
        is_dark = self._is_dark_theme_active()
        qss = build_unified_qss(is_dark)
        self.setStyleSheet(qss)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qss)
        for attr in (
            "_sidebar",
            "_chat_workspace",
            "_quick_ask_overlay",
            "_studio_brand_header",
            "_studio_primary_nav",
            "_studio_title_bar",
            "_studio_top_bar",
            "_studio_sidebar_footer",
            "_studio_inspector",
        ):
            widget = getattr(self, attr, None)
            if widget is not None and hasattr(widget, "apply_theme"):
                widget.apply_theme(is_dark)

    def _init_prompt_templates(self) -> None:
        data_dir = None
        bridge = getattr(self, "_bridge", None)
        app = getattr(bridge, "_application", None) or getattr(bridge, "application", None)
        settings = getattr(app, "settings", None)
        if settings is not None:
            data_dir = getattr(settings, "data_dir", None)
        storage_path = Path(data_dir) / "prompt_templates.json" if data_dir else None
        self._chat_workspace.set_prompt_template_store(PromptTemplateStore(storage_path))

    def toggle_canvas_pane(self) -> bool:
        """Focus Chat workspace and toggle the side-by-side Canvas editor."""
        self.select_page("chat")
        return self._chat_workspace.toggle_canvas()

    def _init_conversation_branches(self) -> None:
        data_dir = None
        bridge = getattr(self, "_bridge", None)
        app = getattr(bridge, "_application", None) or getattr(bridge, "application", None)
        settings = getattr(app, "settings", None)
        if settings is not None:
            data_dir = getattr(settings, "data_dir", None)
        storage_path = Path(data_dir) / "conversation_branches.json" if data_dir else None
        self._chat_workspace.set_branch_store(ConversationBranchStore(storage_path))
        self._chat_workspace.branch_rerun_requested.connect(self._on_branch_rerun_requested)

    def _on_branch_rerun_requested(
        self,
        prompt: str,
        mode: str,
        attached_paths: object,
    ) -> None:
        self._chat_workspace.send_requested.emit(prompt, mode, attached_paths)

    def edit_last_user_message(self) -> bool:
        """Focus Chat workspace and open inline edit on the latest user message."""
        self.select_page("chat")
        return self._chat_workspace.begin_edit_last_user_message()

    def switch_active_conversation_branch(self) -> bool:
        """Focus Chat workspace and cycle branches on the active conversation."""
        self.select_page("chat")
        return self._chat_workspace.cycle_active_branch(1)

    def _init_system_tray_and_quick_ask(self) -> None:
        is_dark = self._is_dark_theme_active()
        self._quick_ask_overlay = QuickAskOverlay(is_dark=is_dark, parent=self)
        self._quick_ask_overlay.prompt_submitted.connect(self._on_quick_ask_submitted)
        self._quick_ask_overlay.open_main_requested.connect(self.restore_from_tray)

        enable_hotkey = True
        bridge = getattr(self, "_bridge", None)
        app = getattr(bridge, "_application", None) or getattr(bridge, "application", None)
        settings = getattr(app, "settings", None)
        if settings is not None and getattr(settings, "environment", "") == "testing":
            enable_hotkey = False

        self._system_tray = AuraSystemTrayController(
            self,
            enable_global_hotkey=enable_hotkey,
        )
        self._system_tray.show_window_requested.connect(self.restore_from_tray)
        self._multimodal_coordinator = MultimodalUiCoordinator(
            on_prompt_ready=self._on_multimodal_prompt_ready,
            on_state_changed=self._on_multimodal_state_changed,
        )
        self._system_tray.quick_ask_requested.connect(self.toggle_quick_ask_overlay)
        self._system_tray.voice_listen_requested.connect(self.trigger_voice_listening)
        self._system_tray.ask_screen_requested.connect(self._on_tray_ask_about_screen)
        self._automation_coordinator = AutomationUiCoordinator(
            alert_cooldown_seconds=self._health_alert_cooldown_seconds,
            on_alert_notify=self._on_health_alert_notify,
            on_status_message=self._on_automation_status_message,
        )
        self._system_tray.health_check_requested.connect(self._on_tray_health_check)
        self._system_tray.clipboard_transform_requested.connect(self._on_tray_clipboard_transform)
        self._health_poll_timer = QTimer(self)
        self._health_poll_timer.setSingleShot(False)
        self._health_poll_timer.timeout.connect(self._on_health_poll_tick)
        if self._health_poll_interval_ms > 0:
            self._health_poll_timer.setInterval(self._health_poll_interval_ms)
            if self._enable_health_polling:
                self._health_poll_timer.start()
        self._system_tray.web_watcher_check_requested.connect(self._on_tray_web_watcher_check)
        self._system_tray.web_watcher_toggle_requested.connect(self._on_tray_web_watcher_toggle)
        self._web_watcher_poll_timer = QTimer(self)
        self._web_watcher_poll_timer.setSingleShot(False)
        self._web_watcher_poll_timer.timeout.connect(self._on_web_watcher_poll_tick)
        if self._web_watcher_poll_interval_ms > 0:
            self._web_watcher_poll_timer.setInterval(self._web_watcher_poll_interval_ms)
            if self._enable_health_polling:
                self._web_watcher_poll_timer.start()
        self._telegram_poll_timer = QTimer(self)
        self._telegram_poll_timer.setSingleShot(False)
        self._telegram_poll_timer.timeout.connect(self._on_telegram_poll_tick)
        self._vault_sync_timer = QTimer(self)
        self._vault_sync_timer.setSingleShot(False)
        self._vault_sync_timer.timeout.connect(self._on_vault_sync_tick)
        self._mail_triage_timer = QTimer(self)
        self._mail_triage_timer.setSingleShot(False)
        self._mail_triage_timer.timeout.connect(self._on_mail_triage_tick)
        self._system_tray.toggle_theme_requested.connect(self._on_toggle_theme)
        self._system_tray.quit_requested.connect(self.force_quit)

    @property
    def quick_ask_overlay(self) -> QuickAskOverlay:
        """Return the floating Alt+Space Quick-Ask overlay widget."""
        return self._quick_ask_overlay

    @property
    def system_tray(self) -> AuraSystemTrayController:
        """Return the system tray controller."""
        return self._system_tray

    def open_quick_ask_overlay(self) -> None:
        """Display and focus the floating Quick-Ask overlay."""
        self._quick_ask_overlay.apply_theme(self._is_dark_theme_active())
        self._quick_ask_overlay.show_overlay()

    def toggle_quick_ask_overlay(self) -> bool:
        """Toggle visibility of the floating Quick-Ask overlay."""
        if not self._quick_ask_overlay.isHidden():
            self._quick_ask_overlay.hide()
            return False
        self.open_quick_ask_overlay()
        return True

    def minimize_to_tray(self) -> bool:
        """Hide the main window into the system tray."""
        self.hide()
        self._system_tray.notify(
            "AURA AI",
            "Running in the system tray. Press Alt+Space for Quick Ask.",
        )
        return True

    def _on_quick_ask_submitted(self, prompt: str, mode: str) -> None:
        self.restore_from_tray()
        self.select_page("chat")
        self._chat_workspace.set_mode(mode)
        self._chat_workspace.send_requested.emit(prompt, mode, ())

    @property
    def multimodal_coordinator(self) -> MultimodalUiCoordinator:
        """Return the Section 4 full-duplex voice and screen vision coordinator."""
        return self._multimodal_coordinator

    def trigger_voice_listening(self, *, wake_word: bool = False) -> MultimodalUiState:
        """Start hands-free full-duplex voice listening from tray or UI action."""
        state = self._multimodal_coordinator.toggle_voice_listening(wake_word=wake_word)
        self._system_tray.notify("AURA Voice", f"Voice mode: {state.voice_state.value}")
        return state

    def stage_perception_snapshot(
        self,
        *,
        source: str = "active_window",
        content: str,
        window_title: str = "",
        process_name: str = "",
        is_private: bool = False,
    ) -> bool:
        """Stage a redacted, bounded snapshot for the next non-private turn only."""
        try:
            from aura.multimodal.voice_vision import redact_sensitive_text
            from aura.prompting.perception import build_perception_snapshot

            app = getattr(getattr(self, "_bridge", None), "application", None)
            buf = getattr(app, "perception_buffer", None)
            if buf is None:
                engine = getattr(app, "conversation_engine", None)
                buf = getattr(engine, "perception_buffer", None)
            if buf is None:
                return False
            snap = build_perception_snapshot(
                source=source,  # type: ignore[arg-type]
                content=content,
                window_title=window_title,
                process_name=process_name,
                is_private=is_private,
                redactor=redact_sensitive_text,
            )
            return bool(buf.stage(snap))
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("Skipped perception snapshot stage: %s", exc)
            return False

    def capture_and_stage_active_window(
        self,
        *,
        enabled: bool = False,
        exclude_self: bool = True,
        is_private: bool = False,
    ) -> bool:
        """Opt-in helper that stages a bounded, redacted active-window snapshot."""
        if not enabled or is_private:
            return False
        try:
            import os

            from aura.agent.window_focus import get_active_window_info

            info = get_active_window_info(
                exclude_pid=os.getpid() if exclude_self else None,
            )
            if not info:
                return False
            title = str(info.get("title") or "").strip()
            proc = str(info.get("process_name") or "").strip()
            if not title:
                return False
            content = f"Active window: {title}" + (f" ({proc})" if proc else "")
            return self.stage_perception_snapshot(
                source="active_window",
                content=content,
                window_title=title,
                process_name=proc,
                is_private=False,
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug(
                "Skipped active-window perception capture: %s",
                exc,
            )
            return False

    def trigger_ask_about_screen(
        self,
        question: str = "Explain what is on my screen and highlight key issues.",
        *,
        mode: CaptureMode = CaptureMode.FULL_SCREEN,
        region: RegionBox | None = None,
        window_title: str | None = None,
        process_name: str = "aura.exe",
        ocr_text: str = "",
        image_path: str | None = None,
    ) -> ScreenContextSnapshot:
        """Capture screen/region context via ScreenVisionCopilot and dispatch prompt."""
        resolved_title = (
            window_title if window_title is not None else (self.windowTitle() or "Desktop")
        )
        return self._multimodal_coordinator.ask_about_screen(
            question,
            mode=mode,
            region=region,
            window_title=resolved_title,
            process_name=process_name,
            ocr_text=ocr_text,
            image_path=image_path,
        )

    def _on_tray_ask_about_screen(self) -> None:
        self.trigger_ask_about_screen()

    def _on_multimodal_state_changed(self, state: MultimodalUiState) -> None:
        self._show_status_message(f"Voice: {state.voice_state.value}", 3000)

    def _on_multimodal_prompt_ready(self, prompt: str) -> None:
        cleaned = prompt.strip()
        if not cleaned:
            return
        mode = self._quick_ask_overlay.current_mode
        self.restore_from_tray()
        self.select_page("chat")
        self._chat_workspace.set_mode(mode)
        self._chat_workspace.send_requested.emit(cleaned, mode, ())

    @property
    def automation_coordinator(self) -> AutomationUiCoordinator:
        """Return the Section 5 system health and clipboard UI coordinator."""
        return self._automation_coordinator

    @property
    def health_poll_timer(self) -> QTimer:
        """Return the background QTimer driving periodic SystemHealthGuard checks."""
        return self._health_poll_timer

    @property
    def is_health_polling_active(self) -> bool:
        """Return True while periodic background health polling is active."""
        timer = getattr(self, "_health_poll_timer", None)
        return bool(timer is not None and timer.isActive())

    @property
    def health_poll_interval_ms(self) -> int:
        """Return the configured background health polling interval in milliseconds."""
        return self._health_poll_interval_ms

    def start_health_polling(self, interval_ms: int | None = None) -> None:
        """Start or restart periodic background SystemHealthGuard checks."""
        if interval_ms is not None:
            if interval_ms <= 0:
                raise ValueError("interval_ms must be positive when starting health polling.")
            self._health_poll_interval_ms = int(interval_ms)
        if self._health_poll_interval_ms <= 0:
            raise ValueError("Configure a positive health_poll_interval_ms before starting.")
        self._health_poll_timer.setInterval(self._health_poll_interval_ms)
        self._health_poll_timer.start()

    def stop_health_polling(self) -> None:
        """Stop periodic background SystemHealthGuard checks safely."""
        timer = getattr(self, "_health_poll_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()

    def set_health_poll_interval(self, interval_ms: int) -> None:
        """Update health polling interval; 0 disables and stops the timer."""
        if interval_ms < 0:
            raise ValueError("interval_ms must be non-negative.")
        self._health_poll_interval_ms = int(interval_ms)
        if self._health_poll_interval_ms == 0:
            self.stop_health_polling()
            return
        was_active = self._health_poll_timer.isActive()
        self._health_poll_timer.setInterval(self._health_poll_interval_ms)
        if was_active:
            self._health_poll_timer.start()

    def set_health_alert_cooldown(self, cooldown_seconds: float) -> None:
        """Update duplicate-alert cooldown throttling duration in seconds."""
        self._automation_coordinator.set_alert_cooldown(cooldown_seconds)
        self._health_alert_cooldown_seconds = float(cooldown_seconds)

    def run_system_health_check(
        self,
        snapshot: SystemMetricsSnapshot | None = None,
        *,
        temp_dirs: Sequence[Path] = (),
        notify_on_healthy: bool = False,
        bypass_cooldown: bool = False,
    ) -> HealthReport:
        """Run SystemHealthGuard check and surface alerts via tray and status bar."""
        return self._automation_coordinator.run_health_check(
            snapshot,
            temp_dirs=temp_dirs,
            notify_on_healthy=notify_on_healthy,
            bypass_cooldown=bypass_cooldown,
        )

    def trigger_clipboard_transform(
        self,
        mode: ClipboardTransformMode | str,
        *,
        text: str | None = None,
        entry_id: str | None = None,
        target_language: str = "English",
        write_to_clipboard: bool = True,
    ) -> str:
        """Transform clipboard text via ClipboardHistoryManager and sync Qt clipboard."""
        resolved_mode = (
            mode if isinstance(mode, ClipboardTransformMode) else ClipboardTransformMode(mode)
        )
        source_text = text
        if source_text is None and entry_id is None:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                sys_text = clipboard.text()
                if sys_text.strip():
                    source_text = sys_text
        result = self._automation_coordinator.quick_transform_clipboard(
            resolved_mode,
            text=source_text,
            entry_id=entry_id,
            target_language=target_language,
        )
        if write_to_clipboard:
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(result)
        return result

    def _on_tray_health_check(self) -> None:
        self.run_system_health_check(notify_on_healthy=True, bypass_cooldown=True)

    def _on_health_poll_tick(self) -> None:
        if self._force_closing:
            return
        try:
            self.run_system_health_check(notify_on_healthy=False, bypass_cooldown=False)
        except Exception as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Background health poll failed: %s",
                exc,
            )

    def _on_tray_clipboard_transform(self, mode_value: str) -> None:
        try:
            transformed = self.trigger_clipboard_transform(mode_value)
        except (ValueError, json.JSONDecodeError) as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Clipboard transform %s failed: %s",
                mode_value,
                exc,
            )
            self._on_automation_status_message(f"Clipboard transform skipped: {exc}")
            return
        preview = transformed.replace("\n", " ").strip()[:80]
        self._system_tray.notify(
            "AURA Clipboard",
            f"Applied {mode_value}: {preview}",
        )

    def _on_health_alert_notify(
        self,
        title: str,
        message: str,
        critical: bool,
    ) -> None:
        self._system_tray.notify_health_alert(title, message, critical=critical)

    def _on_automation_status_message(self, message: str) -> None:
        self._show_status_message(message, 4000)

    @property
    def web_watcher_poll_timer(self) -> QTimer:
        """Return the QTimer driving periodic WebPageWatcherService due checks."""
        return self._web_watcher_poll_timer

    @property
    def is_web_watcher_polling_active(self) -> bool:
        """Return True while periodic background web watcher polling is active."""
        timer = getattr(self, "_web_watcher_poll_timer", None)
        return bool(timer is not None and timer.isActive())

    @property
    def web_watcher_poll_interval_ms(self) -> int:
        """Return configured background web watcher poll interval in milliseconds."""
        return self._web_watcher_poll_interval_ms

    @property
    def is_web_watcher_paused(self) -> bool:
        """Return whether watcher polling and alerts are currently paused."""
        return bool(self._web_watcher_paused)

    def set_web_watcher_alert_sink(
        self,
        sink: Callable[[str, str, bool], None] | None,
    ) -> None:
        """Set optional custom alert sink (title, message, critical) for testing/hooks."""
        self._web_watcher_alert_sink = sink

    def start_web_watcher_polling(self, interval_ms: int | None = None) -> None:
        """Start or restart periodic background WebPageWatcherService due checks."""
        if interval_ms is not None:
            if interval_ms <= 0:
                raise ValueError("interval_ms must be positive when starting web watcher polling.")
            self._web_watcher_poll_interval_ms = int(interval_ms)
        if self._web_watcher_poll_interval_ms <= 0:
            raise ValueError("Configure a positive web_watcher_poll_interval_ms before starting.")
        self._web_watcher_paused = False
        self._system_tray.set_web_watcher_paused(False)
        self._web_watcher_poll_timer.setInterval(self._web_watcher_poll_interval_ms)
        self._web_watcher_poll_timer.start()

    def stop_web_watcher_polling(self) -> None:
        """Stop periodic web watcher polling and cancel any in-flight poll handle."""
        timer = getattr(self, "_web_watcher_poll_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        handle = getattr(self, "_web_watcher_task_handle", None)
        if handle is not None and hasattr(handle, "is_done") and not handle.is_done:
            if hasattr(handle, "cancel"):
                handle.cancel()
        self._web_watcher_task_handle = None
        self._web_watcher_in_flight = False

    def set_web_watcher_poll_interval(self, interval_ms: int) -> None:
        """Update web watcher poll interval; 0 stops timer polling."""
        if interval_ms < 0:
            raise ValueError("interval_ms must be non-negative.")
        self._web_watcher_poll_interval_ms = int(interval_ms)
        if self._web_watcher_poll_interval_ms == 0:
            self.stop_web_watcher_polling()
            return
        was_active = self._web_watcher_poll_timer.isActive()
        self._web_watcher_poll_timer.setInterval(self._web_watcher_poll_interval_ms)
        if was_active:
            self._web_watcher_poll_timer.start()

    def set_web_watcher_paused(self, paused: bool) -> None:
        """Pause or resume web watcher polling and cooldown-gated tray alerts."""
        self._web_watcher_paused = bool(paused)
        self._system_tray.set_web_watcher_paused(self._web_watcher_paused)
        if self._web_watcher_paused:
            timer = getattr(self, "_web_watcher_poll_timer", None)
            if timer is not None and timer.isActive():
                timer.stop()
        elif self._web_watcher_poll_interval_ms > 0:
            self._web_watcher_poll_timer.setInterval(self._web_watcher_poll_interval_ms)
            self._web_watcher_poll_timer.start()

    def _resolve_web_watcher_service(self) -> Any | None:
        bridge = getattr(self, "_bridge", None)
        if bridge is None:
            return None
        app = getattr(bridge, "application", None) or getattr(bridge, "_application", None)
        if app is None:
            return None
        svc = getattr(app, "web_page_watcher", None)
        if svc is not None and callable(getattr(svc, "check_due_watches", None)):
            return svc
        services = getattr(app, "services", None) or getattr(app, "_services", None)
        resolver = getattr(services, "resolve", None)
        if callable(resolver):
            try:
                resolved = resolver(WebPageWatcherService)
            except Exception:
                resolved = None
            if resolved is not None and callable(getattr(resolved, "check_due_watches", None)):
                return resolved
        return None

    def dispatch_web_watch_results(
        self,
        results: Sequence[WatchCheckResult],
    ) -> list[WatchCheckResult]:
        """Process WatchCheckResult items: emit alerts only when should_alert is True."""
        if getattr(self, "_force_closing", False):
            return []
        self._web_watcher_last_results = tuple(results)
        alerted: list[WatchCheckResult] = []
        changed_count = 0
        suppressed_count = 0

        for item in results:
            if item.changed:
                changed_count += 1
            if item.alert_suppressed_by_cooldown:
                suppressed_count += 1
            if not item.should_alert:
                continue
            alerted.append(item)
            first_line = (item.change_summary or "Content changed").splitlines()[0]
            title = f"AURA Watch: {item.name}"
            msg = f"{first_line}"[:240]
            if self._web_watcher_alert_sink is not None:
                self._web_watcher_alert_sink(title, msg, False)
            else:
                self._system_tray.notify_web_watch_alert(title, msg, critical=False)

        if changed_count > 0:
            status_msg = (
                f"Web watcher: {len(alerted)} alert(s) emitted across "
                f"{changed_count} changed watch(es)"
            )
            if suppressed_count > 0:
                status_msg += f" ({suppressed_count} throttled by cooldown)"
            self._on_automation_status_message(status_msg)
        return alerted

    def trigger_web_watcher_check(
        self,
        *,
        force_all: bool = False,
        watcher_service: WebPageWatcherService | None = None,
    ) -> bool:
        """Schedule a non-blocking web watch poll; returns False if busy or unavailable."""
        if self._force_closing or self._web_watcher_paused:
            return False
        if self._web_watcher_in_flight:
            return False

        service = watcher_service or self._resolve_web_watcher_service()
        bridge = getattr(self, "_bridge", None)
        bridge_running = bool(
            getattr(bridge, "is_running", False) or getattr(bridge, "is_thread_alive", False)
        )
        if service is None or bridge is None or not bridge_running:
            return False

        self._web_watcher_in_flight = True

        def _on_done(results: Any) -> None:
            if self._force_closing or self._web_watcher_paused:
                return
            if isinstance(results, Sequence):
                self.dispatch_web_watch_results(list(results))

        def _on_err(err_msg: str) -> None:
            logging.getLogger("aura.ui.main_window").warning(
                "Web watcher poll failed: %s",
                err_msg,
            )

        def _on_finished() -> None:
            self._web_watcher_in_flight = False
            self._web_watcher_task_handle = None

        async def _check_watches(_emit: ProgressEmitter) -> Any:
            return await service.check_due_watches(force_all=force_all)

        try:
            handle = bridge.submit(
                _check_watches,
                on_succeeded=_on_done,
                on_failed=_on_err,
                on_finished=_on_finished,
            )
        except Exception as exc:
            self._web_watcher_in_flight = False
            logging.getLogger("aura.ui.main_window").warning(
                "Failed scheduling web watcher poll: %s",
                exc,
            )
            return False

        self._web_watcher_task_handle = handle
        return True

    def _on_web_watcher_poll_tick(self) -> None:
        if self._force_closing or self._web_watcher_paused or not self._is_bridge_available():
            return
        try:
            self.trigger_web_watcher_check(force_all=False)
        except Exception as exc:
            logging.getLogger("aura.ui.main_window").warning(
                "Background web watcher poll failed: %s", exc
            )

    def _on_tray_web_watcher_check(self) -> None:
        if self._web_watcher_paused:
            self.set_web_watcher_paused(False)
        scheduled = self.trigger_web_watcher_check(force_all=True)
        if not scheduled and self._resolve_web_watcher_service() is None:
            self._on_automation_status_message("Web watcher service unavailable.")

    def _on_tray_web_watcher_toggle(self) -> None:
        self.set_web_watcher_paused(not self._web_watcher_paused)
        state_label = "paused" if self._web_watcher_paused else "resumed"
        self._on_automation_status_message(f"Web watcher {state_label}.")


_AGENT_ACTION_VERB_RE = re.compile(
    r"^\s*(?:please\s+)?(?:can you\s+|could you\s+|go ahead and\s+)?"
    r"(?:open|launch|start|close|quit|exit|focus|switch(?:\s+to)?|activate|minimize|maximize|"
    r"snap|click|double[- ]?click|press|type|enter|scroll|navigate|go\s+to|browse|search|"
    r"play|pause|resume|mute|unmute|set\s+volume|turn\s+(?:up|down)\s+volume|"
    r"take\s+(?:a\s+)?screenshot|capture\s+screen|inspect|run\s+macro|organize|rename)\b",
    re.IGNORECASE,
)
_AGENT_MULTI_STEP_RE = re.compile(
    r"\b(?:and\s+then|then\s+(?:click|type|open|search|play|press|close|switch)|"
    r"search\s+for\s+.+\s+and\s+(?:open|click|play))\b",
    re.IGNORECASE,
)
_AGENT_QUESTION_PREFIX_RE = re.compile(
    r"^\s*(?:what|why|how|who|when|where|which|explain|define|compare|summarize|tell\s+me\s+about)\b",
    re.IGNORECASE,
)


def should_route_to_agent(
    message_text: str,
    *,
    mode: str = "chat",
    auto_route: bool = True,
) -> bool:
    """Return True when a Chat/Voice message should dispatch to AgentEngine."""
    cleaned = (message_text or "").strip()
    if not cleaned:
        return False
    if mode == "agent":
        return True
    if not auto_route:
        return False
    if _AGENT_QUESTION_PREFIX_RE.match(cleaned) and not _AGENT_MULTI_STEP_RE.search(cleaned):
        return False
    return bool(_AGENT_ACTION_VERB_RE.match(cleaned) or _AGENT_MULTI_STEP_RE.search(cleaned))

    def _on_external_extension_revoked(self, source_id: str) -> None:
        """Update status bar and active tool indicators after an extension is revoked."""
        status_bar = getattr(self, "statusBar", None)
        if callable(status_bar):
            bar = status_bar()
            if bar is not None:
                bar.showMessage(f"Extension revoked: {source_id}", 5000)

        badge = getattr(self, "_active_tools_label", None) or getattr(
            self, "active_tools_label", None
        )
        if badge is not None and hasattr(badge, "setText"):
            current = badge.text() if hasattr(badge, "text") else ""
            if source_id in current:
                badge.setText(current.replace(source_id, "").strip(" ,|"))

        refresh_fn = getattr(self, "refresh_active_tool_indicators", None) or getattr(
            self, "_refresh_status_indicators", None
        )
        if callable(refresh_fn):
            refresh_fn()
