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
        self._active_workflow_handle: AsyncTaskHandle | None = None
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
        self._tray.hide()
        self.quit_requested.emit()
        self.close()

    def _show_error(self, message: str) -> None:
        self.statusBar().showMessage(f"Error: {message}", 6000)
        self.notification_requested.emit("Error", message)

    def _launch_from_automation(self, task_prompt: str) -> None:
        self.select_page("tasks")
        self.send_agent_task(task_prompt)

    def initialize_state(self) -> AsyncTaskHandle:
        """Load initial session, models, conversations, audit logs, and tool snapshot."""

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
        self._model_bar.set_models(models, selected=selected_model)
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
            self._model_bar.set_models(
                result.models,
                selected=selected,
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

    def _on_model_selected(self, provider_id: str, model_id: str) -> None:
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

    def _on_send_requested(
        self,
        message_text: str,
        mode: str,
        _attached_paths: object,
    ) -> None:
        if mode == "agent":
            self.send_agent_task(message_text)
        else:
            self.send_chat_message(message_text)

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
            self.statusBar().showMessage("Response complete", 3000)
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
                f"Agent finished ({result.status.value}, {result.tool_calls_used} tool calls)",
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

            class _VoiceServiceBackendAdapter:
                def start_listening(self) -> None:
                    svc.push_to_talk_start()

                def stop_listening(self) -> None:
                    svc.interrupt()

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
        """Minimize to system tray when enabled, or shut down cleanly on force close."""
        if (
            not self._force_closing
            and self._enable_tray
            and self._preferences.minimize_to_tray
            and self._tray.is_available
        ):
            event.ignore()
            self.hide()
            self._notification_manager.notify(
                "AURA AI Minimized",
                "Still running in the system tray.",
            )
            return

        self.cancel_active_task()
        if self._active_workflow_handle is not None and not self._active_workflow_handle.is_done:
            self._active_workflow_handle.cancel()
        self._approval_bridge.close()
        self._tray.hide()
        super().closeEvent(event)

    def _connect_workflow_signals(self) -> None:
        """Connect WorkflowView signals to thread-safe async workflow handlers."""
        self._workflow_view.plan_requested.connect(self._on_workflow_plan_requested)
        self._workflow_view.approve_and_run_requested.connect(
            self._on_workflow_approve_and_run_requested
        )
        self._workflow_view.cancel_run_requested.connect(self._on_workflow_cancel_run_requested)
        self._workflow_view.resume_run_requested.connect(self._on_workflow_resume_run_requested)
        self._workflow_view.refresh_runs_requested.connect(self.refresh_workflow_runs)

    def _on_workflow_plan_requested(self, prompt: str, template_name: str) -> None:
        """Plan a workflow from prompt/template and display its permission preview."""
        app = self._bridge.application
        engine = app.workflow_engine
        cleaned = prompt.strip()
        if template_name == "python_project_scaffold":
            project_name = cleaned or "expense_tracker"
            request_text = (
                f"Create a Python {project_name} project, configure it, implement the initial "
                "application, test it, and prepare documentation."
            )
        elif template_name == "workspace_audit":
            request_text = f"Audit workspace and inspect files: {cleaned or 'project files'}"
        else:
            if not cleaned:
                self._workflow_view._summary_label.setText(
                    "Enter a workflow prompt or select a template."
                )
                return
            request_text = cleaned

        roots = getattr(app._settings, "agent_approved_directories", ())
        root_dir = Path(roots[0]).as_posix() if roots else None
        try:
            definition = engine.plan_from_request(request_text, root_dir=root_dir)
            preview = engine.preview_workflow(definition)
        except Exception as exc:
            self._show_error(f"Workflow planning failed: {exc}")
            return
        self._workflow_view.set_plan_preview(definition, preview)

    def _on_workflow_approve_and_run_requested(self, definition: object) -> None:
        """Execute an explicitly approved workflow via AsyncBackendBridge."""
        if not self._bridge.is_running:
            self._show_error("Backend is not running; cannot execute workflow.")
            return
        self._workflow_view._cancel_button.setEnabled(True)
        self._workflow_view._run_status_label.setText("Status: starting...")

        async def _run(emit: ProgressEmitter) -> tuple[object, object, object]:
            engine = self._bridge.application.workflow_engine

            async def _on_progress(ev: object) -> None:
                emit(ev)

            result = await engine.execute_workflow(
                definition,  # type: ignore[arg-type]
                plan_approved=True,
                approval_handler=self._approval_bridge,
                progress_callback=_on_progress,
            )
            ckpt = await engine.get_latest_checkpoint(result.run_id)
            runs = await engine.list_runs(limit=15)
            return result, ckpt, runs

        def _on_progress_ui(ev: object) -> None:
            self._workflow_view.update_progress(ev)  # type: ignore[arg-type]

        def _on_done(payload: object) -> None:
            self._active_workflow_handle = None
            if not isinstance(payload, tuple) or len(payload) != 3:
                self._show_error("Unexpected workflow execution result payload.")
                return
            result, ckpt, runs = payload
            self._workflow_view.set_result(result)  # type: ignore[arg-type]
            self._workflow_view.set_checkpoint(ckpt)  # type: ignore[arg-type]
            self._workflow_view.set_runs(runs)  # type: ignore[arg-type]
            self.statusBar().showMessage("Workflow execution finished.", 4000)

        def _on_failed(err: str) -> None:
            self._active_workflow_handle = None
            self._workflow_view._cancel_button.setEnabled(False)
            self._show_error(f"Workflow execution failed: {err}")

        self._active_workflow_handle = self._bridge.submit(
            _run,
            on_progress=_on_progress_ui,
            on_succeeded=_on_done,
            on_failed=_on_failed,
        )

    def _on_workflow_cancel_run_requested(self, run_id: str) -> None:
        """Signal cooperative cancellation on the backend loop for an active workflow run."""
        self._workflow_view._cancel_button.setEnabled(False)
        self._workflow_view._run_status_label.setText("Status: cancelling...")
        loop = self._bridge.loop
        engine = self._bridge.application.workflow_engine
        if loop is not None and self._bridge.is_running:
            loop.call_soon_threadsafe(engine.cancel_run, run_id)

    def _on_workflow_resume_run_requested(self, run_id: str) -> None:
        """Resume a workflow run from its latest checkpoint via AsyncBackendBridge."""
        if not self._bridge.is_running:
            self._show_error("Backend is not running; cannot resume workflow.")
            return
        self._workflow_view._cancel_button.setEnabled(True)
        self._workflow_view._run_status_label.setText("Status: resuming...")

        async def _resume(emit: ProgressEmitter) -> tuple[object, object, object]:
            engine = self._bridge.application.workflow_engine

            async def _on_progress(ev: object) -> None:
                emit(ev)

            result = await engine.resume_workflow(
                run_id,
                approval_handler=self._approval_bridge,
                progress_callback=_on_progress,
            )
            ckpt = await engine.get_latest_checkpoint(result.run_id)
            runs = await engine.list_runs(limit=15)
            return result, ckpt, runs

        def _on_progress_ui(ev: object) -> None:
            self._workflow_view.update_progress(ev)  # type: ignore[arg-type]

        def _on_done(payload: object) -> None:
            self._active_workflow_handle = None
            if not isinstance(payload, tuple) or len(payload) != 3:
                self._show_error("Unexpected workflow resume result payload.")
                return
            result, ckpt, runs = payload
            self._workflow_view.set_result(result)  # type: ignore[arg-type]
            self._workflow_view.set_checkpoint(ckpt)  # type: ignore[arg-type]
            self._workflow_view.set_runs(runs)  # type: ignore[arg-type]
            self.statusBar().showMessage("Workflow resume finished.", 4000)

        def _on_failed(err: str) -> None:
            self._active_workflow_handle = None
            self._workflow_view._cancel_button.setEnabled(False)
            self._show_error(f"Workflow resume failed: {err}")

        self._active_workflow_handle = self._bridge.submit(
            _resume,
            on_progress=_on_progress_ui,
            on_succeeded=_on_done,
            on_failed=_on_failed,
        )

    def refresh_workflow_runs(self) -> AsyncTaskHandle | None:
        """Refresh persisted workflow runs list cleanly via AsyncBackendBridge."""
        if not self._bridge.is_running:
            return None

        async def _fetch(_emit: ProgressEmitter) -> object:
            engine = self._bridge.application.workflow_engine
            if not engine.is_started:
                return ()
            return await engine.list_runs(limit=15)

        def _apply(payload: object) -> None:
            self._workflow_view.set_runs(payload)  # type: ignore[arg-type]

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=lambda err: self._show_error(f"Workflow history refresh failed: {err}"),
        )

    def refresh_integrations_view(self) -> AsyncTaskHandle:
        """Reload Phase 13 external integration connections, policies, and audits."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            mgr = self._bridge.application.integration_manager
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            connections, policies, audits = payload
            self._integrations_view.set_snapshot(connections, policies, audits)

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def connect_integration(
        self,
        provider: str,
        account_label: str,
        access_token: str,
        scope_preset: str,
    ) -> AsyncTaskHandle:
        """Connect an external integration using least-privilege preset scopes."""

        async def _connect(_emit: ProgressEmitter) -> tuple[object, object, object]:
            from aura.integrations import IntegrationProviderId

            mgr = self._bridge.application.integration_manager
            pid = IntegrationProviderId(provider)
            policy = mgr.get_policy(pid)
            if scope_preset == "all_supported":
                scopes = (
                    policy.read_scopes
                    + policy.draft_scopes
                    + policy.create_scopes
                    + policy.send_scopes
                )
            elif scope_preset == "read_and_draft":
                scopes = policy.read_scopes + policy.draft_scopes
            else:
                scopes = policy.read_scopes
            mgr.connect(pid, account_label, access_token, scopes)
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            connections, policies, audits = payload
            self._integrations_view.set_snapshot(connections, policies, audits)

        return self._bridge.submit(
            _connect,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def disconnect_integration(self, provider: str) -> AsyncTaskHandle:
        """Revoke active OAuth token and disconnect the chosen integration."""

        async def _disconnect(_emit: ProgressEmitter) -> tuple[object, object, object]:
            from aura.integrations import IntegrationProviderId

            mgr = self._bridge.application.integration_manager
            pid = IntegrationProviderId(provider)
            mgr.disconnect_and_revoke(pid)
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            connections, policies, audits = payload
            self._integrations_view.set_snapshot(connections, policies, audits)

        return self._bridge.submit(
            _disconnect,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def refresh_vision_view(self) -> AsyncTaskHandle:
        """Reload Phase 14 multimodal providers, pending fixes, and redacted audits."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            eng = self._bridge.application.multimodal_engine
            return eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            providers, fixes, audits = payload
            self._vision_view.set_snapshot(providers, fixes, audits)

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def analyze_multimodal_from_ui(
        self,
        task_kind: str,
        file_path: str,
        page_number: int,
        prompt: str,
        screenshot_authorized: bool,
    ) -> AsyncTaskHandle:
        """Run a privacy-aware multimodal task from VisionView via AsyncBackendBridge."""

        async def _run(_emit: ProgressEmitter) -> tuple[object, object, object, object]:
            from aura.multimodal import (
                ImageSourceKind,
                VisualTaskKind,
                analyze_pdf_page_file,
                load_approved_image_file,
            )

            app = self._bridge.application
            eng = app.multimodal_engine
            roots = app._settings.agent_approved_directories
            kind = VisualTaskKind(task_kind)

            if kind is VisualTaskKind.PDF_PAGE_ANALYSIS:
                res = await analyze_pdf_page_file(
                    eng,
                    file_path,
                    page_number,
                    prompt=prompt,
                    approved_directories=roots,
                )
            elif kind in (
                VisualTaskKind.SCREENSHOT_UNDERSTANDING,
                VisualTaskKind.UI_UNDERSTANDING,
            ):
                raw_bytes = None
                if file_path:
                    _, raw_bytes = load_approved_image_file(
                        file_path,
                        approved_directories=roots,
                        config=eng.config,
                        source_kind=ImageSourceKind.SCREENSHOT,
                    )
                res = await eng.analyze_screenshot(
                    prompt=prompt,
                    authorized=screenshot_authorized,
                    screenshot_bytes=raw_bytes,
                    task_kind=kind,
                )
            elif kind is VisualTaskKind.VOICE_IMAGE_WORKFLOW:
                _, raw_bytes = load_approved_image_file(
                    file_path,
                    approved_directories=roots,
                    config=eng.config,
                    source_kind=ImageSourceKind.SCREENSHOT,
                )
                res = await eng.run_voice_image_workflow(
                    voice_transcript=prompt,
                    image_bytes=raw_bytes,
                    source_kind=ImageSourceKind.SCREENSHOT,
                    authorized=screenshot_authorized,
                )
            else:
                res = await eng.analyze_image_file(
                    file_path,
                    prompt=prompt,
                    task_kind=kind,
                )
            return res, eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 4:
                return
            res, providers, fixes, audits = payload
            self._vision_view.set_analysis_result(res)
            self._vision_view.set_snapshot(providers, fixes, audits)

        return self._bridge.submit(
            _run,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def approve_multimodal_fix(self, action_id: str) -> AsyncTaskHandle:
        """Approve a selected proposed multimodal fix action explicitly from the UI."""

        async def _approve(_emit: ProgressEmitter) -> tuple[object, object, object]:
            eng = self._bridge.application.multimodal_engine

            async def _confirm(fix: object) -> dict[str, object]:
                return {"approved": True, "action_id": getattr(fix, "action_id", action_id)}

            await eng.execute_proposed_fix(action_id, approved=True, executor=_confirm)
            return eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            providers, fixes, audits = payload
            self._vision_view.set_snapshot(providers, fixes, audits)

        return self._bridge.submit(
            _approve,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def refresh_proactive_view(self) -> AsyncTaskHandle:
        """Reload Phase 15 scheduler snapshot, scheduled tasks, and notifications."""

        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            svc = self._bridge.application.proactive_service
            snap = await svc.get_status_snapshot()
            tasks = await svc.list_tasks(limit=200)
            notifs = await svc.notifications.list_notifications(limit=100)
            return snap, tasks, notifs

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            snap, tasks, notifs = payload
            self._proactive_view.set_snapshot(snap, tasks, notifs)

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def pause_proactive_scheduler(self) -> AsyncTaskHandle:
        """Pause the global proactive scheduler and refresh the dashboard."""

        async def _pause(_emit: ProgressEmitter) -> tuple[object, object, object]:
            svc = self._bridge.application.proactive_service
            svc.pause_scheduler()
            return (
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            self._proactive_view.set_snapshot(payload[0], payload[1], payload[2])
            self.statusBar().showMessage("Proactive scheduler paused", 3000)

        return self._bridge.submit(_pause, on_succeeded=_apply, on_failed=self._show_error)

    def resume_proactive_scheduler(self) -> AsyncTaskHandle:
        """Resume the global proactive scheduler and refresh the dashboard."""

        async def _resume(_emit: ProgressEmitter) -> tuple[object, object, object]:
            svc = self._bridge.application.proactive_service
            svc.resume_scheduler()
            return (
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 3:
                return
            self._proactive_view.set_snapshot(payload[0], payload[1], payload[2])
            self.statusBar().showMessage("Proactive scheduler resumed", 3000)

        return self._bridge.submit(
            _resume,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def tick_proactive_scheduler(self) -> AsyncTaskHandle:
        """Run one immediate due-task tick and refresh the proactive dashboard."""

        async def _tick(_emit: ProgressEmitter) -> tuple[int, object, object, object]:
            svc = self._bridge.application.proactive_service
            runs = await svc.tick()
            return (
                len(runs),
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 4:
                return
            run_count, snap, tasks, notifs = payload
            self._proactive_view.set_snapshot(snap, tasks, notifs)
            self.statusBar().showMessage(f"Executed {run_count} due proactive task(s)", 3000)

        return self._bridge.submit(_tick, on_succeeded=_apply, on_failed=self._show_error)

    def schedule_proactive_task_from_ui(self, payload: dict[str, Any]) -> AsyncTaskHandle:
        """Create a user-configured scheduled task from ProactiveDashboardView."""

        async def _schedule(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            from datetime import UTC, datetime, timedelta

            from aura.proactive import ProactiveTaskKind, ScheduleKind, ScheduleSpec

            svc = self._bridge.application.proactive_service
            now = datetime.now(UTC)
            title = str(payload.get("title") or "").strip()
            task_kind = ProactiveTaskKind(str(payload["task_kind"]))
            sched_kind = ScheduleKind(str(payload["schedule_kind"]))
            raw_val = str(payload.get("schedule_value") or "").strip()
            tz_name = str(payload.get("timezone") or "UTC").strip() or "UTC"

            if sched_kind is ScheduleKind.ONCE:
                mins = float(raw_val or "15")
                spec = ScheduleSpec(
                    kind=ScheduleKind.ONCE,
                    timezone=tz_name,
                    run_at=now + timedelta(minutes=max(0.0, mins)),
                )
            elif sched_kind is ScheduleKind.INTERVAL:
                mins = float(raw_val or "30")
                spec = ScheduleSpec(
                    kind=ScheduleKind.INTERVAL,
                    timezone=tz_name,
                    interval_seconds=max(10, int(mins * 60)),
                )
            else:
                spec = ScheduleSpec(
                    kind=ScheduleKind.DAILY,
                    timezone=tz_name,
                    time_of_day=raw_val or "09:00",
                )

            rec = await svc.schedule_task(
                title=title,
                task_kind=task_kind,
                schedule=spec,
                payload={"message": title},
                user_configured=True,
                now=now,
            )
            return (
                rec.title,
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(result: object) -> None:
            if not isinstance(result, tuple) or len(result) != 4:
                return
            title, snap, tasks, notifs = result
            self._proactive_view.set_snapshot(snap, tasks, notifs)
            self.statusBar().showMessage(f"Scheduled proactive task: {title}", 3000)

        return self._bridge.submit(
            _schedule,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def manage_proactive_task_from_ui(self, task_id: str, operation: str) -> AsyncTaskHandle:
        """Pause, resume, approve, or cancel a scheduled task from the UI."""

        async def _manage(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            svc = self._bridge.application.proactive_service
            if operation == "pause_task":
                rec = await svc.pause_task(task_id)
            elif operation == "resume_task":
                rec = await svc.resume_task(task_id)
            elif operation == "approve_task":
                rec = await svc.approve_task(task_id)
            elif operation == "cancel_task":
                rec = await svc.cancel_task(task_id)
            else:
                raise ValueError(f"Unsupported proactive task operation: '{operation}'.")
            return (
                rec.status.value,
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(result: object) -> None:
            if not isinstance(result, tuple) or len(result) != 4:
                return
            new_status, snap, tasks, notifs = result
            self._proactive_view.set_snapshot(snap, tasks, notifs)
            self.statusBar().showMessage(f"Task updated: {new_status}", 3000)

        return self._bridge.submit(
            _manage,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )

    def update_proactive_notification_from_ui(
        self,
        notification_id: str,
        operation: str,
        snooze_minutes: int = 15,
    ) -> AsyncTaskHandle:
        """Read, acknowledge, dismiss, or snooze a proactive notification."""

        async def _update(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            from aura.proactive import NotificationStatus

            svc = self._bridge.application.proactive_service
            if operation == "snooze":
                rec = await svc.notifications.snooze(notification_id, minutes=snooze_minutes)
            else:
                status_map = {
                    "read": NotificationStatus.READ,
                    "acknowledge": NotificationStatus.ACKNOWLEDGED,
                    "dismiss": NotificationStatus.DISMISSED,
                }
                rec = await svc.notifications.mark_status(notification_id, status_map[operation])
            return (
                rec.status.value,
                await svc.get_status_snapshot(),
                await svc.list_tasks(limit=200),
                await svc.notifications.list_notifications(limit=100),
            )

        def _apply(result: object) -> None:
            if not isinstance(result, tuple) or len(result) != 4:
                return
            new_status, snap, tasks, notifs = result
            self._proactive_view.set_snapshot(snap, tasks, notifs)
            self.statusBar().showMessage(f"Notification marked {new_status}", 3000)

        return self._bridge.submit(
            _update,
            on_succeeded=_apply,
            on_failed=self._show_error,
        )
