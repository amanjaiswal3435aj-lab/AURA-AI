"""Application bootstrap and runtime coordination for AURA AI."""

import asyncio
import logging
import sys
import traceback
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from aura.agent.audit import AuditRepository
from aura.agent.engine import AgentEngine
from aura.agent.executor import ToolExecutor
from aura.agent.policy import PolicyEngine
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.manager import AIProviderManager
from aura.ai.providers.ollama import OllamaProvider
from aura.browser.deep_research import DeepWebResearchEngine
from aura.browser.page_watcher import WebPageWatcherService
from aura.browser.persistent_workflows import (
    PersistentBrowserWorkflowEngine,
    PersistentProfileStore,
)
from aura.browser.session_manager import BrowserSessionManager
from aura.conversation.engine import ConversationEngine
from aura.core.config import Settings, get_settings
from aura.core.event_bus import EventBus
from aura.core.lifecycle import (
    LifecycleComponent,
    LifecycleManager,
    LifecycleState,
)
from aura.core.logging import configure_logging
from aura.core.service_registry import ServiceRegistry
from aura.core.session_manager import SessionManager
from aura.core.state import StateManager
from aura.core.task_manager import TaskManager
from aura.integrations.service import ExternalIntegrationManager
from aura.knowledge.service import KnowledgeService
from aura.memory.service import MemoryService
from aura.memory.tools import create_memory_tools
from aura.multimodal.engine import MultimodalEngine
from aura.proactive.service import ProactiveService
from aura.skills import SkillRegistry, register_builtin_skills
from aura.storage.database import DatabaseManager
from aura.storage.repositories import ConversationRepository
from aura.tools.browser_automation import create_browser_tools
from aura.tools.communication import create_communication_tools
from aura.tools.desktop_macros import create_desktop_macro_tools
from aura.tools.desktop_ops import create_desktop_ops_tools
from aura.tools.dev_ops import create_dev_ops_tools
from aura.tools.dev_ops_ext import create_dev_ops_ext_tools
from aura.tools.document_ops import create_document_ops_tools
from aura.tools.file_management import create_file_management_tools
from aura.tools.file_ops_extended import create_extended_file_ops_tools
from aura.tools.filesystem import ReadTextFileTool, SearchFilesTool
from aura.tools.integrations import create_integration_tools
from aura.tools.knowledge_management import create_knowledge_tools
from aura.tools.media_performance import create_media_performance_tools
from aura.tools.multimodal import create_multimodal_tools
from aura.tools.os_controls import create_os_control_tools
from aura.tools.os_controls_extended import create_extended_os_control_tools
from aura.tools.privacy_security import create_privacy_security_tools
from aura.tools.proactive import create_proactive_tools
from aura.tools.productivity import create_productivity_tools
from aura.tools.registry import ToolRegistry
from aura.tools.section5_automation_tools import create_section5_automation_tools
from aura.tools.section6_browser_tools import create_section6_browser_tools
from aura.tools.self_healing import (
    create_self_healing_pass1_tools,
    create_self_healing_pass2_tools,
)
from aura.tools.study_academic import create_study_academic_tools
from aura.tools.system_info import create_system_info_tools
from aura.tools.vault_ops import create_vault_ops_tools
from aura.tools.web_research import create_web_research_tools
from aura.tools.windows_apps import create_windows_app_tools
from aura.tools.workspace_ops import create_workspace_ops_tools
from aura.voice.edge_tts_provider import EdgeTtsOnlineProvider
from aura.voice.engine import VoiceService
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.providers import (
    FasterWhisperSttAdapter,
    LocalTtsAdapter,
    SoundDeviceCaptureAdapter,
)
from aura.voice.router import resolve_voice_mode
from aura.voice.supertonic_tts_provider import SupertonicOfflineTtsProvider
from aura.workflows.contracts import WorkflowDefinition
from aura.workflows.engine import WorkflowEngine

T = TypeVar("T")


def _report_failure(
    logger: logging.Logger | None,
    message: str,
) -> None:
    """Report an application failure, including logging initialization failures."""
    target_logger = logger if logger is not None else logging.getLogger()

    try:
        target_logger.exception(message)
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _report_startup_failure(logger: logging.Logger | None) -> None:
    """Report application startup failures."""
    _report_failure(logger, "AURA startup failed")


def _report_shutdown_failure(logger: logging.Logger | None) -> None:
    """Report application shutdown failures."""
    _report_failure(logger, "AURA shutdown failed")


class Application:
    """Coordinate configuration, services, and application component lifecycle."""

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
    ) -> None:
        self._settings = settings
        self._logger = logger

        self._lifecycle = LifecycleManager()
        self._services = ServiceRegistry()

        self._component_service_keys: set[type[object]] = set()
        self._registered_component_ids: set[int] = set()

        # Core application dependencies are available by default.
        self._services.register_instance(Settings, settings)
        self._services.register_instance(logging.Logger, logger)

        # The Event Bus is the first core lifecycle component.
        self._event_bus = EventBus(
            shutdown_timeout_seconds=self._settings.event_bus_shutdown_timeout_seconds,
        )
        self._services.register_instance(EventBus, self._event_bus)
        self._component_service_keys.add(EventBus)

        self._lifecycle.register(self._event_bus)
        self._registered_component_ids.add(id(self._event_bus))

        # State Manager depends on the Event Bus.
        self._state_manager = StateManager(self._event_bus)
        self._services.register_instance(StateManager, self._state_manager)
        self._component_service_keys.add(StateManager)

        self._lifecycle.register(self._state_manager)
        self._registered_component_ids.add(id(self._state_manager))

        # Session Manager depends on the shared Event Bus.
        self._session_manager = SessionManager(self._event_bus)
        self._services.register_instance(SessionManager, self._session_manager)
        self._component_service_keys.add(SessionManager)

        self._lifecycle.register(self._session_manager)
        self._registered_component_ids.add(id(self._session_manager))

        # Local SQLite database starts before ConversationEngine, AgentEngine, and TaskManager.
        self._database_manager = DatabaseManager(settings.to_database_config())
        self._services.register_instance(DatabaseManager, self._database_manager)
        self._component_service_keys.add(DatabaseManager)

        self._lifecycle.register(self._database_manager)
        self._registered_component_ids.add(id(self._database_manager))

        self._conversation_repository = ConversationRepository(self._database_manager)
        self._services.register_instance(
            ConversationRepository,
            self._conversation_repository,
        )

        self._audit_repository = AuditRepository(self._database_manager)
        self._services.register_instance(AuditRepository, self._audit_repository)

        # AI Provider Manager stays strictly lazy until a request is issued.
        # --- MANAGED_OLLAMA_START ---
        from aura.ai.providers.ollama_process import ManagedOllamaProcess

        self._managed_ollama = ManagedOllamaProcess(
            base_url=getattr(settings.to_ollama_config(), "base_url", "http://127.0.0.1:11434"),
            enabled=ManagedOllamaProcess.should_auto_manage(
                environment=getattr(settings, "environment", None),
            ),
        )
        # --- MANAGED_OLLAMA_END ---
        self._ai_manager = AIProviderManager(
            default_retry_policy=settings.to_retry_policy(),
        )
        ollama_provider = OllamaProvider(settings.to_ollama_config())
        self._ai_manager.register_provider(ollama_provider)
        from aura.ai.connectivity_router import (
            build_online_provider_from_env,
            get_online_api_key,
        )

        if get_online_api_key():
            self._ai_manager.register_provider(build_online_provider_from_env())
        if settings.ai_default_model is not None:
            self._ai_manager.register_model(
                ModelMetadata(
                    provider_id=ollama_provider.provider_id,
                    model_id=settings.ai_default_model,
                    display_name=settings.ai_default_model,
                    capabilities=ProviderCapabilities(
                        text_generation=True,
                        streaming=True,
                        structured_output=True,
                    ),
                )
            )
            self._ai_manager.set_default_model(
                ollama_provider.provider_id,
                settings.ai_default_model,
            )
            self._ai_manager.select_default_model()

        self._services.register_instance(AIProviderManager, self._ai_manager)
        self._component_service_keys.add(AIProviderManager)

        self._lifecycle.register(self._ai_manager)
        self._registered_component_ids.add(id(self._ai_manager))

        # Conversation Engine depends on ConversationRepository and AIProviderManager.
        self._conversation_engine = ConversationEngine(
            repository=self._conversation_repository,
            ai_manager=self._ai_manager,
            config=settings.to_conversation_engine_config(),
        )
        self._services.register_instance(
            ConversationEngine,
            self._conversation_engine,
        )
        self._component_service_keys.add(ConversationEngine)

        self._lifecycle.register(self._conversation_engine)
        self._registered_component_ids.add(id(self._conversation_engine))

        # Isolated Browser Session Manager stays lazy until an authorized web tool runs.
        self._browser_manager = BrowserSessionManager(settings.to_browser_config())
        self._services.register_instance(BrowserSessionManager, self._browser_manager)
        browser_cfg = settings.to_browser_config()
        self._deep_research_engine = DeepWebResearchEngine(browser_cfg)
        self._services.register_instance(DeepWebResearchEngine, self._deep_research_engine)
        self._persistent_profile_store = PersistentProfileStore(
            settings.data_dir / "browser_profiles"
        )
        self._persistent_workflow_engine = PersistentBrowserWorkflowEngine(
            browser_cfg,
            self._persistent_profile_store,
            allowed_export_roots=settings.agent_approved_directories,
        )
        self._services.register_instance(
            PersistentBrowserWorkflowEngine,
            self._persistent_workflow_engine,
        )
        self._web_page_watcher = WebPageWatcherService(
            browser_cfg,
            settings.data_dir / "web_watchers.db",
        )
        self._services.register_instance(WebPageWatcherService, self._web_page_watcher)
        self._component_service_keys.add(BrowserSessionManager)

        self._lifecycle.register(self._browser_manager)
        self._registered_component_ids.add(id(self._browser_manager))

        # Personal Knowledge Management service backed by local SQLite + FTS5.
        self._knowledge_service = KnowledgeService(
            self._database_manager,
            settings.to_knowledge_config(),
            approved_directories=settings.agent_approved_directories,
            ai_manager=self._ai_manager,
            allow_cloud_sensitive_data=settings.agent_allow_cloud_sensitive_data,
        )
        self._services.register_instance(KnowledgeService, self._knowledge_service)
        self._component_service_keys.add(KnowledgeService)

        self._lifecycle.register(self._knowledge_service)
        self._registered_component_ids.add(id(self._knowledge_service))

        # Phase 10B Controlled Memory Service backed by local SQLite + FTS5.
        self._memory_service = MemoryService(
            self._database_manager,
            settings.to_memory_config(),
        )
        self._services.register_instance(MemoryService, self._memory_service)
        self._component_service_keys.add(MemoryService)
        self._lifecycle.register(self._memory_service)
        self._registered_component_ids.add(id(self._memory_service))

        # Phase 11 Voice Assistant (push-to-talk default; wake-word and VAD off by default).
        self._voice_service = VoiceService(
            capture_provider=SoundDeviceCaptureAdapter(),
            stt_provider=FasterWhisperSttAdapter(),
            tts_provider=HybridTtsProvider(
                offline_provider=SupertonicOfflineTtsProvider(
                    fallback_provider=LocalTtsAdapter(),
                ),
                online_provider=EdgeTtsOnlineProvider(),
                mode=resolve_voice_mode(),
            ),
        )
        self._services.register_instance(VoiceService, self._voice_service)
        self._component_service_keys.add(VoiceService)
        self._lifecycle.register(self._voice_service)
        self._registered_component_ids.add(id(self._voice_service))

        # Controlled Agent Architecture: ToolRegistry, PolicyEngine, ToolExecutor, AgentEngine.
        policy_config = settings.to_policy_config()
        self._tool_registry = ToolRegistry()
        self._tool_registry.register(SearchFilesTool(settings.agent_approved_directories))
        self._tool_registry.register(ReadTextFileTool(settings.agent_approved_directories))
        for tool in create_system_info_tools():
            self._tool_registry.register(tool)
        for tool in create_os_control_tools():
            self._tool_registry.register(tool)
        for tool in create_extended_os_control_tools(
            protected_processes=policy_config.protected_processes,
        ):
            self._tool_registry.register(tool)
        for tool in create_workspace_ops_tools(
            approved_directories=settings.agent_approved_directories,
            layouts_file=settings.data_dir / "window_layouts.json",
            protected_processes=policy_config.protected_processes,
        ):
            self._tool_registry.register(tool)
        for tool in create_desktop_macro_tools(
            protected_processes=policy_config.protected_processes,
        ):
            self._tool_registry.register(tool)
        for tool in create_dev_ops_tools(
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)
        for tool in create_dev_ops_ext_tools(
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)
        for tool in create_web_research_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_study_academic_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_productivity_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_communication_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_media_performance_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_privacy_security_tools(
            approved_directories=settings.agent_approved_directories,
            data_dir=settings.data_dir,
        ):
            self._tool_registry.register(tool)
        for tool in create_extended_file_ops_tools(
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)
        for tool in create_document_ops_tools(
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)
        for tool in create_vault_ops_tools(
            approved_directories=settings.agent_approved_directories,
            vault_directory=settings.data_dir / "vault",
        ):
            self._tool_registry.register(tool)
        for tool in create_self_healing_pass1_tools(
            approved_directories=settings.agent_approved_directories,
            default_log_dir=settings.data_dir / "logs",
        ):
            self._tool_registry.register(tool)
        for tool in create_self_healing_pass2_tools(
            approved_directories=settings.agent_approved_directories,
            protected_processes=policy_config.protected_processes,
        ):
            self._tool_registry.register(tool)
        for tool in create_file_management_tools(settings.agent_approved_directories):
            self._tool_registry.register(tool)
        for tool in create_windows_app_tools(
            allowed_applications=policy_config.allowed_applications,
            protected_processes=policy_config.protected_processes,
            allow_unrestricted_applications=(
                policy_config.allow_unrestricted_applications
            ),
        ):
            self._tool_registry.register(tool)
        for tool in create_desktop_ops_tools(settings.agent_approved_directories):
            self._tool_registry.register(tool)
        for tool in create_browser_tools(
            self._browser_manager,
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)
        for tool in create_section6_browser_tools(
            browser_cfg,
            approved_directories=settings.agent_approved_directories,
            profiles_root=settings.data_dir / "browser_profiles",
            watcher_db_path=settings.data_dir / "web_watchers.db",
            research_engine=self._deep_research_engine,
            workflow_engine=self._persistent_workflow_engine,
            watcher_service=self._web_page_watcher,
        ):
            self._tool_registry.register(tool)
        for tool in create_knowledge_tools(self._knowledge_service):
            self._tool_registry.register(tool)
        for tool in create_memory_tools(self._memory_service):
            self._tool_registry.register(tool)
        for tool in create_section5_automation_tools(
            settings.agent_approved_directories,
            chart_output_dir=settings.data_dir / "sandbox_charts",
        ):
            self._tool_registry.register(tool)
        self._services.register_instance(ToolRegistry, self._tool_registry)

        self._skill_registry = SkillRegistry(self._tool_registry)
        register_builtin_skills(self._skill_registry, self._tool_registry)
        self._services.register_instance(SkillRegistry, self._skill_registry)

        self._policy_engine = PolicyEngine(policy_config)
        self._services.register_instance(PolicyEngine, self._policy_engine)

        # Managed Prompt Engineering & Context Management subsystem (offline-first).
        from aura.prompting import (
            ContextBuilder,
            EpisodicStore,
            MemoryRetriever,
            PromptOptimizer,
            PromptVersionManager,
            SystemPromptManager,
            UserProfileManager,
        )

        self._prompt_version_manager = PromptVersionManager(
            store_path=settings.data_dir / "prompt_versions.json",
        )
        self._system_prompt_manager = SystemPromptManager(
            version_manager=self._prompt_version_manager,
        )
        self._user_profile_manager = UserProfileManager(
            db_path=settings.data_dir / "user_profiles.db",
            seed_defaults=True,
        )
        self._memory_retriever = MemoryRetriever(
            memory_service=self._memory_service,
        )
        self._episodic_store = EpisodicStore(
            db_path=settings.data_dir / "episodic_memory.db",
        )
        self._prompt_context_builder = ContextBuilder(
            prompt_manager=self._system_prompt_manager,
            profile_manager=self._user_profile_manager,
            memory_retriever=self._memory_retriever,
            tool_registry=self._tool_registry,
            policy_engine=self._policy_engine,
            episodic_store=self._episodic_store,
        )
        from aura.prompting.perception import TurnScopedPerceptionBuffer

        self._perception_buffer = TurnScopedPerceptionBuffer()
        self._prompt_optimizer = PromptOptimizer()
        self._conversation_engine.configure_prompting(
            context_builder=self._prompt_context_builder,
            optimizer=self._prompt_optimizer,
            perception_buffer=self._perception_buffer,
        )
        self._services.register_instance(SystemPromptManager, self._system_prompt_manager)
        self._services.register_instance(UserProfileManager, self._user_profile_manager)
        self._services.register_instance(ContextBuilder, self._prompt_context_builder)
        self._services.register_instance(PromptOptimizer, self._prompt_optimizer)

        execution_limits = settings.to_execution_limits()
        self._tool_executor = ToolExecutor(
            registry=self._tool_registry,
            policy_engine=self._policy_engine,
            audit_repository=self._audit_repository,
            limits=execution_limits,
        )
        self._services.register_instance(ToolExecutor, self._tool_executor)

        # Phase 12B Controlled Workflow Engine (20th service) with DAG & checkpoints.
        self._workflow_engine = WorkflowEngine(
            db=self._database_manager,
            tool_registry=self._tool_registry,
            policy_engine=self._policy_engine,
            tool_executor=self._tool_executor,
            config=settings.to_workflow_config(),
            approved_directories=settings.agent_approved_directories,
        )
        self._services.register_instance(WorkflowEngine, self._workflow_engine)
        self._component_service_keys.add(WorkflowEngine)
        self._lifecycle.register(self._workflow_engine)
        self._registered_component_ids.add(id(self._workflow_engine))

        # Phase 13B External Application Integrations (21st service).
        self._integration_manager = ExternalIntegrationManager(
            config=settings.to_integration_config(),
            db=self._database_manager,
        )
        self._services.register_instance(
            ExternalIntegrationManager,
            self._integration_manager,
        )
        self._component_service_keys.add(ExternalIntegrationManager)
        self._lifecycle.register(self._integration_manager)
        self._registered_component_ids.add(id(self._integration_manager))
        for tool in create_integration_tools(self._integration_manager):
            self._tool_registry.register(tool)

        # Phase 14B Multimodal Intelligence (22nd service).
        self._multimodal_engine = MultimodalEngine(
            config=settings.to_multimodal_config(),
            approved_directories=settings.agent_approved_directories,
        )
        self._services.register_instance(MultimodalEngine, self._multimodal_engine)
        self._component_service_keys.add(MultimodalEngine)
        self._lifecycle.register(self._multimodal_engine)
        self._registered_component_ids.add(id(self._multimodal_engine))
        for tool in create_multimodal_tools(
            self._multimodal_engine,
            approved_directories=settings.agent_approved_directories,
        ):
            self._tool_registry.register(tool)

        # Phase 15B Proactive Personal Assistant (23rd service).
        self._proactive_service = ProactiveService(
            db=self._database_manager,
            config=settings.to_proactive_config(),
            event_bus=self._event_bus,
            approved_directories=settings.agent_approved_directories,
            workflow_trigger=self._trigger_scheduled_workflow,
        )
        self._services.register_instance(ProactiveService, self._proactive_service)
        self._component_service_keys.add(ProactiveService)
        self._lifecycle.register(self._proactive_service)
        self._registered_component_ids.add(id(self._proactive_service))
        for tool in create_proactive_tools(self._proactive_service):
            self._tool_registry.register(tool)

        self._agent_engine = AgentEngine(
            executor=self._tool_executor,
            ai_manager=self._ai_manager,
            limits=execution_limits,
            config=settings.to_agent_engine_config(),
        )
        self._services.register_instance(AgentEngine, self._agent_engine)
        self._component_service_keys.add(AgentEngine)

        self._lifecycle.register(self._agent_engine)
        self._registered_component_ids.add(id(self._agent_engine))

        # Task Manager starts last among core components and stops first,
        # preserving database, provider, conversation, and agent services during draining.
        self._task_manager = TaskManager(
            self._event_bus,
            self._session_manager,
            shutdown_timeout_seconds=(self._settings.task_manager_shutdown_timeout_seconds),
        )
        self._services.register_instance(TaskManager, self._task_manager)
        self._component_service_keys.add(TaskManager)

        self._lifecycle.register(self._task_manager)
        self._registered_component_ids.add(id(self._task_manager))

    @property
    def settings(self) -> Settings:
        """Return the immutable application settings."""
        return self._settings

    @property
    def state(self) -> LifecycleState:
        """Return the current application lifecycle state."""
        return self._lifecycle.state

    @property
    def event_bus(self) -> EventBus:
        """Return the application's shared Event Bus."""
        return self._event_bus

    @property
    def state_manager(self) -> StateManager:
        """Return the application's shared State Manager."""
        return self._state_manager

    @property
    def session_manager(self) -> SessionManager:
        """Return the application's shared Session Manager."""
        return self._session_manager

    @property
    def system_prompt_manager(self):
        """Return the managed SystemPromptManager."""
        return self._system_prompt_manager

    @property
    def user_profile_manager(self):
        """Return the persistent UserProfileManager."""
        return self._user_profile_manager

    @property
    def prompt_context_builder(self):
        """Return the managed ContextBuilder."""
        return self._prompt_context_builder

    @property
    def perception_buffer(self):
        """Return the turn-scoped perception snapshot buffer."""
        return self._perception_buffer

    @property
    def prompt_optimizer(self):
        """Return the managed PromptOptimizer."""
        return self._prompt_optimizer

    @property
    def database_manager(self) -> DatabaseManager:
        """Return the application's local SQLite Database Manager."""
        return self._database_manager

    @property
    def conversation_repository(self) -> ConversationRepository:
        """Return the application's Conversation Repository."""
        return self._conversation_repository

    @property
    def audit_repository(self) -> AuditRepository:
        """Return the application's Audit Repository."""
        return self._audit_repository

    @property
    def ai_manager(self) -> AIProviderManager:
        """Return the application's shared AI Provider Manager."""
        return self._ai_manager

    @property
    def conversation_engine(self) -> ConversationEngine:
        """Return the application's shared Conversation Engine."""
        return self._conversation_engine

    @property
    def browser_manager(self) -> BrowserSessionManager:
        """Return the application's isolated Browser Session Manager."""
        return self._browser_manager

    @property
    def knowledge_service(self) -> KnowledgeService:
        """Return the application's local Personal Knowledge Management service."""
        return self._knowledge_service

    @property
    def memory_service(self) -> MemoryService:
        """Return the application's Phase 10 controlled memory service."""
        return self._memory_service

    @property
    def workflow_engine(self) -> WorkflowEngine:
        """Return the application's Phase 12 agentic workflow engine."""
        return self._workflow_engine

    @property
    def integration_manager(self) -> ExternalIntegrationManager:
        """Return the application's Phase 13 external integration manager."""
        return self._integration_manager

    @property
    def multimodal_engine(self) -> MultimodalEngine:
        """Return the application's Phase 14 multimodal intelligence engine."""
        return self._multimodal_engine

    @property
    def proactive_service(self) -> ProactiveService:
        """Return the application's Phase 15 proactive assistant service."""
        return self._proactive_service

    async def _trigger_scheduled_workflow(
        self,
        workflow_id: str,
        parameters: dict[str, Any],
        approved: bool,
    ) -> dict[str, Any]:
        """Bridge scheduled proactive tasks to WorkflowEngine."""
        if "definition" in parameters:
            definition = WorkflowDefinition.model_validate(parameters["definition"])
        elif "request_text" in parameters:
            definition = self._workflow_engine.plan_from_request(
                str(parameters["request_text"]),
                root_dir=str(parameters.get("root_dir", ".")),
            )
        else:
            raise ValueError(
                f"Scheduled workflow '{workflow_id}' requires "
                "parameters['definition'] or parameters['request_text']."
            )
        result = await self._workflow_engine.execute_workflow(
            definition,
            plan_approved=approved,
            parameters=parameters,
        )
        return {
            "run_id": result.run_id,
            "workflow_id": result.workflow_id,
            "workflow_name": result.workflow_name,
            "status": result.status.value,
            "completed_steps": list(result.completed_steps),
            "incomplete_steps": list(result.incomplete_steps),
            "summary_text": result.summary_text,
        }

    @property
    def voice_service(self) -> VoiceService:
        """Return the application's Phase 11 Voice Assistant service."""
        return self._voice_service

    @property
    def tool_registry(self) -> ToolRegistry:
        """Return the application's Tool Registry."""
        return self._tool_registry

    @property
    def skill_registry(self) -> SkillRegistry:
        """Return the application's Phase 16 Skill Registry."""
        return self._skill_registry

    @property
    def policy_engine(self) -> PolicyEngine:
        """Return the application's deterministic Policy Engine."""
        return self._policy_engine

    @property
    def tool_executor(self) -> ToolExecutor:
        """Return the application's controlled Tool Executor."""
        return self._tool_executor

    @property
    def agent_engine(self) -> AgentEngine:
        """Return the application's shared Agent Engine."""
        return self._agent_engine

    @property
    def task_manager(self) -> TaskManager:
        """Return the application's shared Task Manager."""
        return self._task_manager

    @property
    def registered_service_keys(self) -> tuple[type[object], ...]:
        """Return registered service keys."""
        return self._services.registered_keys

    @property
    def resolved_service_keys(self) -> tuple[type[object], ...]:
        """Return service keys whose instances have been constructed."""
        return self._services.resolved_keys

    def register_component(self, component: LifecycleComponent) -> None:
        """Register an existing lifecycle component."""
        self._lifecycle.register(component)
        self._registered_component_ids.add(id(component))

    def register_service_instance(
        self,
        key: type[T],
        instance: T,
    ) -> None:
        """Register an existing service instance."""
        self._services.register_instance(key, instance)

    def register_service_factory(
        self,
        key: type[T],
        factory: Callable[..., T],
        *,
        dependencies: tuple[type[object], ...] = (),
    ) -> None:
        """Register a service factory and its dependencies."""
        self._services.register_factory(
            key,
            factory,
            dependencies=dependencies,
        )

    def register_component_factory(
        self,
        key: type[LifecycleComponent],
        factory: Callable[..., LifecycleComponent],
        *,
        dependencies: tuple[type[object], ...] = (),
    ) -> None:
        """Register a factory-created service that participates in lifecycle."""
        self._services.register_factory(
            key,
            factory,
            dependencies=dependencies,
        )

        self._component_service_keys.add(key)

    def resolve_service(self, key: type[T]) -> T:
        """Resolve a registered application service."""
        return self._services.resolve(key)

    async def start(self) -> None:
        """Resolve services and initialize registered application components."""
        # --- MANAGED_OLLAMA_START ---
        if getattr(self, "_managed_ollama", None) is not None:
            self._managed_ollama.start_in_background()
        # --- MANAGED_OLLAMA_END ---
        self._logger.info("Starting %s", self._settings.app_name)
        self._logger.info("Environment: %s", self._settings.environment)
        self._logger.info("Data directory: %s", self._settings.data_dir)

        # Validate the complete dependency graph before constructing services.
        resolved_services = self._services.resolve_all()

        # Register factory-created lifecycle components in dependency order.
        for key, service in resolved_services.items():
            if key not in self._component_service_keys:
                continue

            if id(service) in self._registered_component_ids:
                continue

            self._lifecycle.register(service)
            self._registered_component_ids.add(id(service))

        self._logger.info(
            "Resolved %d application services.",
            len(resolved_services),
        )

        await self._lifecycle.start()

        self._logger.info(
            "Application lifecycle entered %s state.",
            self.state.value.upper(),
        )

    async def shutdown(self) -> None:
        """Shut down the application and release component resources."""
        try:
            await self._lifecycle.shutdown()
        finally:
            # --- MANAGED_OLLAMA_START ---
            if getattr(self, "_managed_ollama", None) is not None:
                await asyncio.to_thread(self._managed_ollama.stop_if_owned)
            # --- MANAGED_OLLAMA_END ---
            episodic = getattr(self, "_episodic_store", None)
            if episodic is not None:
                try:
                    episodic.close()
                except Exception as exc:
                    self._logger.debug("EpisodicStore close skipped: %s", exc)

        self._logger.info(
            "Application lifecycle entered %s state.",
            self.state.value.upper(),
        )


async def _run_application(
    application: Application,
    logger: logging.Logger,
) -> int:
    """Execute one application lifecycle and report its outcome."""
    try:
        await application.start()

    except Exception:
        _report_startup_failure(logger)

        # Retry cleanup operations that failed during startup rollback.
        try:
            await application.shutdown()
        except Exception:
            _report_shutdown_failure(logger)

        return 1

    try:
        await application.shutdown()

    except Exception:
        _report_shutdown_failure(logger)
        return 1

    logger.info("Application lifecycle completed.")

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Initialize and execute AURA in headless or PySide6 desktop GUI mode."""
    args = tuple(argv) if argv is not None else ()
    if "--gui" in args:
        from aura.ui.runner import run_desktop_app

        return run_desktop_app()

    logger: logging.Logger | None = None

    try:
        settings = get_settings()
        logger = configure_logging(settings)

        application = Application(settings, logger)

        return asyncio.run(_run_application(application, logger))

    except Exception:
        _report_startup_failure(logger)
        return 1


