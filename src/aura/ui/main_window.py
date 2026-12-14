"""Primary PySide6 MainWindow coordinating navigation, chat, dashboards, and tray."""

from pathlib import Path
from typing import Any
from uuid import UUID

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from aura.agent.audit import AuditRecord
from aura.agent.engine import AgentExecutionResult, AgentProgressEvent
from aura.agent.policy import ApprovalRequest, ExecutionLimits
from aura.conversation.contracts import (
    ConversationMessage,
    ConversationRecord,
    ConversationSearchHit,
)
from aura.conversation.engine import ConversationStreamEvent
from aura.core.config import Settings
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
from aura.ui.tray import SystemTrayController, create_default_aura_icon
from aura.ui.widgets.approval_dialog import ApprovalDialog
from aura.ui.widgets.automation_dashboard import AutomationDashboardView
from aura.ui.widgets.chat_workspace import ChatWorkspace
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


class MainWindow(QMainWindow):
    _connectivity_probed = Signal(bool)
    login_authenticated = Signal(str)
    """Non-blocking desktop GUI window wired to AURA via AsyncBackendBridge."""

    agent_progress_received = Signal(object)
    agent_run_finished = Signal(object)
    conversation_updated = Signal(object)
    notification_requested = Signal(str, str)
    quit_requested = Signal()

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        *,
        theme_manager: ThemeManager | None = None,
        approval_bridge: DesktopApprovalBridge | None = None,
        enable_tray: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._theme_manager = theme_manager or ThemeManager(ThemeMode.DARK, parent=self)
        self._approval_bridge = approval_bridge or DesktopApprovalBridge(parent=self)
        self._preferences = DesktopPreferences(
            theme_mode=self._theme_manager.mode,
            minimize_to_tray=enable_tray,
        )
        self._preferences_path: Path | None = None
        self._enable_tray = enable_tray
        self._force_closing = False

        self._active_conversation_id: UUID | None = None
        self._active_session_id: UUID | None = None
        self._active_task_handle: AsyncTaskHandle | None = None
        self._active_approval_dialog: ApprovalDialog | None = None
        self._page_widgets: dict[str, QWidget] = {}
        self._page_keys: list[str] = []

        self.setWindowTitle("AURA AI — Autonomous Utility and Reasoning Assistant")
        self.setWindowIcon(create_default_aura_icon())
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(1160, max(760, avail.width() - 60))
            target_h = min(760, max(540, avail.height() - 60))
            self.resize(target_w, target_h)
            self.move(
                avail.x() + max(0, (avail.width() - target_w) // 2),
                avail.y() + max(0, (avail.height() - target_h) // 2),
            )
        else:
            self.resize(1160, 760)

        self._tray = SystemTrayController(parent=self)
        self._build_ui()
        self._workflow_controller = WorkflowController(
            self._bridge,
            self._workflow_view,
            self._approval_bridge,
            on_error=self._show_error,
            on_status=self.statusBar().showMessage,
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
            on_status=self.statusBar().showMessage,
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

    def _build_ui(self) -> None:
        central = QWidget()
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self._model_bar = ModelSelectorBar()
        root_layout.addWidget(self._model_bar)
        self._connectivity_mode = getattr(self, "_connectivity_mode", "auto")
        root_layout.addWidget(self._build_connectivity_mode_selector())

        self._notification_banner = NotificationBanner()
        self._notification_manager = NotificationManager(
            self._notification_banner,
            enabled=self._preferences.notifications_enabled,
            parent=self,
        )
        root_layout.addWidget(self._notification_banner)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        root_layout.addWidget(divider)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self._nav_list = QListWidget()
        self._nav_list.setFixedWidth(168)
        self._pages = QStackedWidget()

        self._sidebar = ConversationSidebar()
        self._chat_workspace = ChatWorkspace()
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

        chat_splitter = QSplitter(Qt.Orientation.Horizontal)
        chat_splitter.addWidget(self._sidebar)
        chat_splitter.addWidget(self._chat_workspace)
        chat_splitter.setStretchFactor(0, 0)
        chat_splitter.setStretchFactor(1, 1)
        chat_splitter.setSizes([270, 780])

        page_map: dict[str, QWidget] = {
            "chat": chat_splitter,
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
        body.addWidget(self._nav_list)
        body.addWidget(self._pages, 1)
        root_layout.addLayout(body, 1)

        self.setCentralWidget(central)
        status_bar = QStatusBar()
        status_bar.showMessage("Ready")
        self.setStatusBar(status_bar)

    def _connect_signals(self) -> None:
        self._nav_list.currentRowChanged.connect(self._on_nav_changed)
        self._model_bar.model_selected.connect(self._on_model_selected)
        self._model_bar.refresh_requested.connect(lambda: self.refresh_models(refresh=True))
        self._model_bar.theme_toggle_requested.connect(self._on_toggle_theme)

        self._sidebar.new_conversation_requested.connect(self.create_new_conversation)
        self._sidebar.conversation_selected.connect(self.load_conversation)
        self._sidebar.delete_conversation_requested.connect(self.delete_conversation)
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

        self.agent_progress_received.connect(self._task_progress_view.update_progress)
        self.agent_run_finished.connect(self._task_progress_view.set_result)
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

    def _on_toggle_theme(self) -> None:
        new_mode = self._theme_manager.toggle(target=self)
        self._model_bar.set_theme_label(new_mode.value)
        self._settings_page.sync_theme_mode(new_mode)
        self._preferences = DesktopPreferences(
            theme_mode=new_mode,
            default_workspace_mode=self._preferences.default_workspace_mode,
            notifications_enabled=self._preferences.notifications_enabled,
            minimize_to_tray=self._preferences.minimize_to_tray,
        )
        self._persist_preferences(self._preferences)
        self.statusBar().showMessage(f"Switched to {new_mode.value} theme", 3000)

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
        self._settings_page.set_preferences(prefs)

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
        if isinstance(item, NotificationItem):
            self._tray.show_message(item.title, item.message)

    def _on_approval_requested(self, request: object) -> None:
        if not isinstance(request, ApprovalRequest):
            return
        dialog = ApprovalDialog(request, parent=self)
        self._active_approval_dialog = dialog

        def _on_decision(req_id: object, approved: bool, note: str) -> None:
            if isinstance(req_id, UUID):
                self._approval_bridge.resolve(req_id, approved=approved, note=note)
            if self._active_approval_dialog is dialog:
                self._active_approval_dialog = None
            status_word = "Approved" if approved else "Denied"
            self.statusBar().showMessage(
                f"{status_word} tool '{request.tool_name}'",
                4000,
            )

        dialog.decision_made.connect(_on_decision)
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

        def _on_login_requested(email: str, password: str, remember: bool) -> None:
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

            QTimer.singleShot(0, lambda: self.refresh_models(refresh=True))
        first_id = conversations[0].conversation_id if conversations else None
        self._sidebar.set_conversations(conversations, select_id=first_id)
        self._memory_dashboard.set_conversations(conversations)
        self._tool_history_view.set_records(audits)
        self._automation_dashboard.set_snapshot(
            tools=tools,
            approved_directories=approved_dirs,
            limits=limits,
        )
        self._settings_page.set_runtime_settings(settings)
        self._proactive_view.set_default_timezone(settings.proactive_default_timezone)
        self._knowledge_dashboard.set_llm_synthesis_enabled(settings.knowledge_enable_llm_synthesis)
        self._knowledge_dashboard.set_privacy_posture(
            allow_cloud_sensitive_data=settings.agent_allow_cloud_sensitive_data
        )
        if len(extra_knowledge) >= 2:
            self._knowledge_dashboard.set_stats(extra_knowledge[0])
            self._knowledge_dashboard.set_documents(extra_knowledge[1])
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
        self.statusBar().showMessage("Ready")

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
            self._apply_mode_and_filter_models(result.models)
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

        async def _select(_emit: ProgressEmitter) -> str:
            self._bridge.application.ai_manager.select_model(provider_id, model_id)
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

    def _apply_mode_and_filter_models(
        self,
        models: list[object] | None = None,
    ) -> bool:
        """Filter model bar to online-only or offline-only and auto-select default."""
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
            base_url = os.environ.get(
                "AURA_OPENAI_BASE_URL",
                "https://api.groq.com/openai/v1",
            )
            is_online = bool(online_models) and probe_internet(base_url)

        self._update_auto_mode_indicator(is_online=is_online)

        visible_models = online_models if is_online else offline_models
        preferred_online = (
            os.environ.get("AURA_ONLINE_MODEL", "openai/gpt-oss-120b"),
            "openai/gpt-oss-120b",
            "llama-3.3-70b-versatile",
        )
        preferred_offline = (
            os.environ.get("AURA_OFFLINE_MODEL", ""),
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
                self._model_bar.set_models(visible_models, selected=chosen)

            if chosen is not None and chosen_id and chosen_pid:
                chosen_key = (chosen_pid, chosen_id)
                if getattr(self, "_last_auto_selected_model", None) != chosen_key:
                    self._last_auto_selected_model = chosen_key
                    ai_manager = self._resolve_ai_manager()
                    if ai_manager is not None and hasattr(ai_manager, "select_model"):
                        ai_manager.select_model(chosen_pid, chosen_id)
                    if getattr(self, "_bridge", None) is not None:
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
        if mode == "agent":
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
        decision = resolve_online_offline_route(
            mode=resolved_mode,
            online_provider_id=online_choice.provider_id,
            online_model_id=online_choice.model_id,
            offline_provider_id=offline_choice.provider_id,
            offline_model_id=offline_choice.model_id,
        )
        select_model(decision.provider_id, decision.model_id)
        if hasattr(ai_manager, "_default_fallback_policy"):
            ai_manager._default_fallback_policy = decision.fallback_policy
        self._apply_mode_and_filter_models(models)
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

        self._connectivity_probed.connect(self._handle_connectivity_probe_result)
        timer = QTimer(self)
        timer.setInterval(2000)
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
            _ = base_url
            try:
                is_online = bool(probe_internet(timeout_seconds=1.5))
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

        self._apply_mode_and_filter_models()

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

        target_conv_id = self._active_conversation_id

        async def _stream_turn(emit: ProgressEmitter) -> tuple[UUID, ConversationRecord]:
            engine = self._bridge.application.conversation_engine
            conv_id = target_conv_id
            if conv_id is None:
                created = await engine.create_conversation(session_id=self._active_session_id)
                conv_id = created.conversation_id

            final_conv: ConversationRecord | None = None
            async for event in engine.stream_message(conv_id, user_message):
                emit(event)
                if event.is_final and event.turn_result is not None:
                    final_conv = event.turn_result.conversation

            resolved = final_conv or await engine.get_conversation(conv_id)
            return conv_id, resolved

        def _on_chunk(event: object) -> None:
            if isinstance(event, ConversationStreamEvent):
                if event.delta:
                    self._chat_workspace.append_stream_delta(event.delta)
                if event.is_final and event.turn_result is not None:
                    self._chat_workspace.finish_assistant_stream(
                        event.turn_result.assistant_message.content
                    )
                    self._chat_workspace.voice_controls.speak_if_enabled(
                        event.turn_result.assistant_message.content
                    )

        def _on_done(payload: object) -> None:
            if not isinstance(payload, tuple):
                return
            conv_id, conv = payload
            self._active_conversation_id = conv_id
            self._chat_workspace.set_conversation_title(conv.title or "Untitled conversation")
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage(f"Response complete{self._routing_mode_label()}", 3000)
            self.conversation_updated.emit(conv)
            self.refresh_conversations(select_id=conv_id)

        def _on_cancelled() -> None:
            self._chat_workspace.abort_assistant_stream()
            self._chat_workspace.set_busy(False)
            self._active_task_handle = None
            self.statusBar().showMessage("Generation cancelled", 3000)

        def _on_failed(err: str) -> None:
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
        self.statusBar().showMessage("Planning agent task...")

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
            if isinstance(event, AgentProgressEvent):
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

        def _done(_res: object) -> None:
            self.statusBar().showMessage(f"Removed knowledge document: {document_id}", 4000)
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

    def closeEvent(self, event: QCloseEvent) -> None:
        """Shut down cleanly whenever the main window is closed."""

        self.cancel_active_task()
        self._workflow_controller.cancel_active()
        self._approval_bridge.close()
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
