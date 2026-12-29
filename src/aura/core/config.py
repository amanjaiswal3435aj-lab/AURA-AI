"""Validated application settings for AURA AI."""

import json
import logging
import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from aura.agent.engine import AgentEngineConfig
from aura.agent.policy import (
    DEFAULT_PROTECTED_PROCESSES,
    ExecutionLimits,
    PolicyConfig,
)
from aura.ai.providers.ollama.config import OllamaProviderConfig
from aura.ai.resilience import RetryPolicy
from aura.browser.contracts import BrowserConfig
from aura.conversation.context import ContextWindowConfig
from aura.conversation.engine import ConversationEngineConfig
from aura.knowledge.contracts import KnowledgeConfig
from aura.storage.database import DatabaseConfig

DEFAULT_ROUTER_LOCAL_MODEL = "gemma3:4b"
DEFAULT_OFFLINE_MODEL = "gemma3:4b"
DEFAULT_UI_PRESET_MODELS = ("gemma3:4b", "qwen2.5-coder:7b", "qwen3-vl:8b-instruct")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_LOGGER = logging.getLogger("aura.core.config")


def default_data_dir() -> Path:
    """Return a per-user data directory outside the source repository."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "AURA AI"
    return Path.home() / ".local" / "share" / "AURA AI"


def _default_environment() -> Literal["development", "testing", "production"]:
    """Default to production in frozen builds and development in source checkouts."""
    return "production" if getattr(sys, "frozen", False) else "development"


def _default_env_file() -> Path:
    """Resolve .env from per-user data_dir in frozen builds, or repo root in dev."""
    if getattr(sys, "frozen", False):
        return default_data_dir() / ".env"
    return PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    """Validated configuration loaded from AURA_* environment variables and .env."""

    model_config = SettingsConfigDict(
        env_prefix="AURA_",
        env_file=_default_env_file(),
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        validate_default=True,
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        env_file = kwargs.get("_env_file", self.model_config.get("env_file"))
        encoding = (
            kwargs.get("_env_file_encoding")
            or self.model_config.get("env_file_encoding")
            or "utf-8"
        )
        if isinstance(env_file, (str, os.PathLike)):
            env_path = Path(env_file)
            if env_path.is_file():
                try:
                    raw = env_path.read_bytes()
                    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                        decoded = raw.decode("utf-16")
                        if "\x00" in decoded:
                            raise UnicodeError("Corrupt or binary NUL bytes detected in .env file.")
                        if (
                            "_env_file_encoding" not in kwargs
                            or kwargs["_env_file_encoding"] is None
                        ):
                            kwargs["_env_file_encoding"] = "utf-16"
                    else:
                        decoded = raw.decode(encoding)
                        if "\x00" in decoded:
                            raise UnicodeError("Binary NUL bytes detected in .env file.")
                except (OSError, UnicodeError) as exc:
                    _LOGGER.warning(
                        "Ignoring unreadable or corrupt .env file '%s': %s",
                        env_path,
                        exc,
                    )
                    kwargs["_env_file"] = None
        super().__init__(*args, **kwargs)

    app_name: str = Field(default="AURA AI", min_length=1, max_length=80)
    environment: Literal["development", "testing", "production"] = Field(
        default_factory=_default_environment,
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    data_dir: Path = Field(default_factory=default_data_dir)
    database_filename: str = Field(default="aura.db", min_length=1, max_length=120)

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_connect_timeout_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    ollama_read_timeout_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    ollama_num_ctx: int | None = Field(default=None, ge=256, le=131072)
    event_bus_shutdown_timeout_seconds: float = Field(default=5.0, gt=0.0, le=300.0)
    task_manager_shutdown_timeout_seconds: float = Field(default=10.0, gt=0.0, le=300.0)
    ai_default_model: str | None = Field(default=None, max_length=200)
    ai_retry_max_attempts: int = Field(default=1, ge=1, le=5)

    conversation_max_context_tokens: int = Field(default=4096, ge=256, le=200000)
    conversation_reserve_output_tokens: int = Field(default=512, ge=64, le=65536)
    agent_allowed_applications: Annotated[frozenset[str], NoDecode] = frozenset()
    agent_protected_processes: Annotated[frozenset[str], NoDecode] = DEFAULT_PROTECTED_PROCESSES
    agent_allow_desktop_input: bool = False
    agent_autonomous_execution: bool = False
    agent_allow_unrestricted_applications: bool = False
    agent_allow_clipboard_read: bool = False
    agent_allow_cloud_sensitive_data: bool = False
    conversation_auto_summarize: bool = True
    conversation_clarify_on_ambiguity: bool = True

    agent_approved_directories: Annotated[tuple[Path, ...], NoDecode] = ()
    agent_max_steps_per_task: int = Field(default=10, ge=1, le=50)
    agent_max_tool_calls_per_task: int = Field(default=12, ge=1, le=100)
    agent_max_retries_per_tool_call: int = Field(default=2, ge=0, le=5)
    agent_use_llm_planner: bool = False
    agent_use_llm_synthesis: bool = True
    agent_fast_synthesis_for_direct_tools: bool = True
    agent_use_react_loop: bool = False
    agent_react_max_history_steps: int = Field(default=6, ge=1, le=20)
    agent_react_max_tool_catalog: int = Field(default=12, ge=4, le=60)
    agent_react_max_observation_chars: int = Field(default=1200, ge=200, le=8000)
    agent_react_auto_finish_single_tool: bool = True

    browser_allowed_domains: Annotated[frozenset[str], NoDecode] = frozenset()
    browser_blocked_domains: Annotated[frozenset[str], NoDecode] = frozenset()
    browser_allow_http: bool = False
    browser_allow_unrestricted_domains: bool = False
    browser_headless: bool = True
    browser_max_tabs: int = Field(default=8, ge=1, le=32)
    browser_navigation_timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)
    browser_action_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    browser_max_download_bytes: int = Field(
        default=25 * 1024 * 1024,
        ge=1024,
        le=500 * 1024 * 1024,
    )
    browser_allow_form_submission: bool = False
    browser_allow_file_transfer: bool = False

    knowledge_max_file_bytes: int = Field(
        default=20 * 1024 * 1024,
        ge=1024,
        le=200 * 1024 * 1024,
    )
    knowledge_max_files_per_index: int = Field(default=500, ge=1, le=10000)
    knowledge_chunk_max_chars: int = Field(default=1200, ge=200, le=8000)
    knowledge_chunk_overlap_chars: int = Field(default=180, ge=0, le=1000)
    knowledge_embedding_dimensions: int = Field(default=256, ge=32, le=4096)
    knowledge_embedding_model: str | None = Field(default=None, max_length=200)
    knowledge_vision_model: str | None = Field(default=None, max_length=200)
    knowledge_enable_image_vision: bool = False
    knowledge_enable_llm_synthesis: bool = True
    memory_working_ttl_hours: int = Field(default=24, ge=1, le=168)
    memory_conversation_ttl_days: int | None = Field(default=90, ge=1, le=3650)
    memory_episodic_ttl_days: int | None = Field(default=180, ge=1, le=3650)
    memory_semantic_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    memory_preference_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    memory_procedural_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    memory_project_ttl_days: int | None = Field(default=365, ge=1, le=3650)
    memory_pending_review_ttl_days: int = Field(default=30, ge=1, le=365)
    memory_min_auto_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    memory_duplicate_similarity_threshold: float = Field(default=0.82, ge=0.5, le=1.0)
    memory_default_retrieval_limit: int = Field(default=8, ge=1, le=100)
    memory_max_export_items: int = Field(default=5000, ge=1, le=50000)
    memory_enable_auto_expiration: bool = True
    workflow_max_steps_per_workflow: int = Field(default=30, ge=1, le=100)
    workflow_max_retries_per_step: int = Field(default=3, ge=0, le=5)
    workflow_require_plan_approval_for_writes: bool = True
    workflow_large_change_step_threshold: int = Field(default=2, ge=1, le=50)
    workflow_max_checkpoints_per_run: int = Field(default=100, ge=5, le=1000)
    integrations_http_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)
    integrations_max_audit_entries: int = Field(default=500, ge=20, le=10000)
    multimodal_max_image_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    multimodal_allow_cloud_vision: bool = False
    multimodal_allow_cloud_for_screenshots: bool = False
    multimodal_require_screenshot_authorization: bool = True
    multimodal_require_approval_for_fix_actions: bool = True
    multimodal_max_audit_entries: int = Field(default=500, ge=20, le=10000)
    proactive_enabled: bool = True
    proactive_start_background_loop: bool = False
    proactive_poll_interval_seconds: float = Field(default=1.0, ge=0.05, le=3600.0)
    health_poll_interval_seconds: float = Field(default=60.0, ge=0.0, le=3600.0)
    health_alert_cooldown_seconds: float = Field(default=300.0, ge=0.0, le=86400.0)
    web_watcher_poll_interval_seconds: float = Field(default=60.0, ge=0.0, le=86400.0)
    proactive_max_concurrent_runs: int = Field(default=3, ge=1, le=20)
    proactive_default_timezone: str = Field(default="UTC", min_length=1, max_length=64)
    proactive_max_notifications_retained: int = Field(default=500, ge=10, le=10000)
    proactive_require_explicit_user_configuration: bool = True
    proactive_require_approval_for_write_scopes: bool = True
    proactive_quiet_hours_start: str | None = None
    proactive_quiet_hours_end: str | None = None

    router_local_model: str = Field(
        default=DEFAULT_ROUTER_LOCAL_MODEL,
        min_length=1,
        max_length=200,
    )
    offline_fallback_model: str = Field(default=DEFAULT_OFFLINE_MODEL, min_length=1, max_length=200)
    ui_preset_models: Annotated[tuple[str, ...], NoDecode] = Field(default=DEFAULT_UI_PRESET_MODELS)
    ui_auto_route_actions: bool = True

    @property
    def effective_local_model(self) -> str:
        return self.ai_default_model or self.router_local_model

    router_cloud_model: str = Field(default="gpt-4o", min_length=1, max_length=200)
    router_cloud_enabled: bool = True
    router_complexity_char_threshold: int = Field(default=240, ge=40, le=10000)
    notes_vault_dir: Path | None = None
    notes_vault_target: str = Field(default="obsidian", min_length=1, max_length=64)
    notes_vault_poll_interval_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)
    mcp_stdio_servers_json: str = ""
    mail_imap_host: str | None = None
    mail_smtp_host: str | None = None
    mail_username: str | None = None
    mail_password: SecretStr | None = None
    mail_imap_port: int = Field(default=993, ge=1, le=65535)
    mail_smtp_port: int = Field(default=465, ge=1, le=65535)
    mail_use_ssl: bool = True
    mail_poll_interval_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)
    mail_triage_fetch_limit: int = Field(default=10, ge=1, le=100)
    telegram_bot_token: SecretStr | None = None
    telegram_api_base: str = "https://api.telegram.org"
    telegram_allowed_senders: Annotated[frozenset[str], NoDecode] = frozenset()
    discord_allowed_senders: Annotated[frozenset[str], NoDecode] = frozenset()
    whatsapp_allowed_senders: Annotated[frozenset[str], NoDecode] = frozenset()
    telegram_poll_interval_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)

    @field_validator("data_dir")
    @classmethod
    def normalize_data_dir(cls, value: Path) -> Path:
        """Expand user notation and normalize the data directory to an absolute path."""
        return value.expanduser().resolve()

    @field_validator("database_filename")
    @classmethod
    def validate_database_filename(cls, value: str) -> str:
        """Require a safe plain Windows filename inside data_dir."""
        cleaned = value.strip()

        if not cleaned or cleaned in {".", ".."}:
            raise ValueError("database_filename must be a valid filename.")

        if any(ord(character) < 32 for character in cleaned):
            raise ValueError("database_filename contains control characters.")

        if any(character in '<>:"/\\|?*' for character in cleaned):
            raise ValueError("database_filename contains invalid Windows characters.")

        if cleaned.endswith("."):
            raise ValueError("database_filename must not end with a period.")

        if Path(cleaned).name != cleaned:
            raise ValueError("database_filename must not contain directory separators.")

        device_name = cleaned.split(".", maxsplit=1)[0].rstrip(" .").upper()

        reserved_names = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}

        reserved_names.update(f"COM{digit}" for digit in "123456789")
        reserved_names.update(f"LPT{digit}" for digit in "123456789")
        reserved_names.update(f"COM{digit}" for digit in "¹²³")
        reserved_names.update(f"LPT{digit}" for digit in "¹²³")

        if device_name in reserved_names:
            raise ValueError("database_filename uses a reserved Windows device name.")

        return cleaned

    @field_validator("ai_default_model")
    @classmethod
    def normalize_default_model(cls, value: str | None) -> str | None:
        """Strip whitespace and reject blank model names when configured."""
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("ai_default_model must not be empty.")
        return stripped

    @field_validator("ui_preset_models", mode="before")
    @classmethod
    def parse_ui_preset_models(cls, value: Any) -> tuple[str, ...]:
        """Accept comma/semicolon-separated env strings, JSON arrays, or sequences."""
        if value is None or value == "":
            return DEFAULT_UI_PRESET_MODELS
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return DEFAULT_UI_PRESET_MODELS
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("ui_preset_models JSON must be a list.")
                items = tuple(str(item).strip() for item in parsed if str(item).strip())
            else:
                normalized = stripped.replace(",", ";")
                items = tuple(part.strip() for part in normalized.split(";") if part.strip())
            if not items:
                raise ValueError("ui_preset_models must contain at least one model.")
            return items
        if isinstance(value, (list, tuple, set, frozenset)):
            items = tuple(str(item).strip() for item in value if str(item).strip())
            if not items:
                raise ValueError("ui_preset_models must contain at least one model.")
            return items
        raise ValueError("ui_preset_models must be a sequence of model names or delimited string.")

    @field_validator("agent_approved_directories", mode="before")
    @classmethod
    def parse_approved_directories(cls, value: Any) -> tuple[Path, ...]:
        """Accept semicolon-separated env strings, JSON arrays, or Path sequences."""
        if value is None or value == "":
            return ()
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("agent_approved_directories JSON must be a list.")
                items = [str(item).strip() for item in parsed if str(item).strip()]
            else:
                items = [part.strip() for part in stripped.split(";") if part.strip()]
            return tuple(Path(item).expanduser().resolve() for item in items)
        if isinstance(value, (list, tuple, set)):
            return tuple(Path(item).expanduser().resolve() for item in value if str(item).strip())
        raise ValueError("agent_approved_directories must be a sequence of paths or string.")

    @field_validator(
        "agent_allowed_applications",
        "agent_protected_processes",
        "browser_allowed_domains",
        "browser_blocked_domains",
        "telegram_allowed_senders",
        "discord_allowed_senders",
        "whatsapp_allowed_senders",
        mode="before",
    )
    @classmethod
    def parse_process_name_set(cls, value: Any) -> frozenset[str]:
        """Accept semicolon/comma-separated strings, JSON lists, or iterables."""
        if value is None or value == "":
            return frozenset()
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return frozenset()
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("Process list JSON must be a list.")
                items = [str(item).strip() for item in parsed if str(item).strip()]
            else:
                normalized = stripped.replace(",", ";")
                items = [part.strip() for part in normalized.split(";") if part.strip()]
            return frozenset(items)
        if isinstance(value, (list, tuple, set, frozenset)):
            return frozenset(str(item).strip() for item in value if str(item).strip())
        raise ValueError("Process set must be a sequence of names or delimited string.")

    @model_validator(mode="after")
    def validate_runtime_settings(self) -> Settings:
        """Validate derived AI, storage, conversation, and agent settings eagerly."""
        ollama_config = self.to_ollama_config()
        self.ollama_base_url = ollama_config.base_url
        self.to_retry_policy()
        self.to_database_config()
        self.to_conversation_engine_config()
        self.to_browser_config()
        self.to_knowledge_config()
        self.to_policy_config()
        self.to_execution_limits()
        self.to_agent_engine_config()
        return self

    def to_ollama_config(self) -> OllamaProviderConfig:
        """Build validated local-only Ollama provider configuration."""
        return OllamaProviderConfig(
            base_url=self.ollama_base_url,
            connect_timeout_seconds=self.ollama_connect_timeout_seconds,
            read_timeout_seconds=self.ollama_read_timeout_seconds,
            num_ctx=self.ollama_num_ctx,
        )

    def to_retry_policy(self) -> RetryPolicy:
        """Build validated default retry policy for AI provider execution."""
        return RetryPolicy(max_attempts=self.ai_retry_max_attempts)

    def to_database_config(self) -> DatabaseConfig:
        """Build validated local SQLite database configuration under data_dir."""
        return DatabaseConfig(db_path=self.data_dir / self.database_filename)

    def to_conversation_engine_config(self) -> ConversationEngineConfig:
        """Build validated ConversationEngine configuration."""
        available = self.conversation_max_context_tokens - self.conversation_reserve_output_tokens
        summary_cap = min(512, max(32, available // 4))
        context_window = ContextWindowConfig(
            max_context_tokens=self.conversation_max_context_tokens,
            reserve_output_tokens=self.conversation_reserve_output_tokens,
            max_summary_tokens=summary_cap,
        )
        return ConversationEngineConfig(
            context_window=context_window,
            auto_summarize=self.conversation_auto_summarize,
            clarify_on_ambiguity=self.conversation_clarify_on_ambiguity,
        )

    def to_knowledge_config(self) -> KnowledgeConfig:
        """Build validated Phase 9 Personal Knowledge Management configuration."""
        return KnowledgeConfig(
            max_file_bytes=self.knowledge_max_file_bytes,
            max_files_per_index=self.knowledge_max_files_per_index,
            chunk_max_chars=self.knowledge_chunk_max_chars,
            chunk_overlap_chars=self.knowledge_chunk_overlap_chars,
            embedding_dimensions=self.knowledge_embedding_dimensions,
            embedding_model=self.knowledge_embedding_model,
            vision_model=self.knowledge_vision_model,
            ollama_base_url=self.ollama_base_url,
            enable_image_vision=self.knowledge_enable_image_vision,
            enable_llm_synthesis=self.knowledge_enable_llm_synthesis,
            ollama_num_ctx=self.ollama_num_ctx,
            vision_timeout_seconds=self.ollama_read_timeout_seconds,
        )

    def to_memory_config(self) -> Any:
        from aura.memory.contracts import MemoryConfig, MemoryRetentionPolicy

        return MemoryConfig(
            retention=MemoryRetentionPolicy(
                working_ttl_hours=self.memory_working_ttl_hours,
                conversation_ttl_days=self.memory_conversation_ttl_days,
                episodic_ttl_days=self.memory_episodic_ttl_days,
                semantic_ttl_days=self.memory_semantic_ttl_days,
                preference_ttl_days=self.memory_preference_ttl_days,
                procedural_ttl_days=self.memory_procedural_ttl_days,
                project_ttl_days=self.memory_project_ttl_days,
                pending_review_ttl_days=self.memory_pending_review_ttl_days,
                min_auto_confidence=self.memory_min_auto_confidence,
                duplicate_similarity_threshold=self.memory_duplicate_similarity_threshold,
            ),
            default_retrieval_limit=self.memory_default_retrieval_limit,
            max_export_items=self.memory_max_export_items,
            enable_auto_expiration=self.memory_enable_auto_expiration,
        )

    def to_browser_config(self) -> BrowserConfig:
        """Build validated isolated browser session configuration."""
        return BrowserConfig(
            allowed_domains=self.browser_allowed_domains,
            blocked_domains=self.browser_blocked_domains,
            allow_http=self.browser_allow_http,
            allow_unrestricted_domains=self.browser_allow_unrestricted_domains,
            headless=self.browser_headless,
            max_tabs=self.browser_max_tabs,
            navigation_timeout_seconds=self.browser_navigation_timeout_seconds,
            action_timeout_seconds=self.browser_action_timeout_seconds,
            max_download_bytes=self.browser_max_download_bytes,
            allow_form_submission=self.browser_allow_form_submission,
            allow_file_transfer=self.browser_allow_file_transfer,
        )

    def to_policy_config(self) -> PolicyConfig:
        """Build deterministic PolicyConfig with directory, process, and privacy boundaries."""
        return PolicyConfig(
            approved_directories=self.agent_approved_directories,
            allowed_applications=self.agent_allowed_applications,
            protected_processes=(self.agent_protected_processes | DEFAULT_PROTECTED_PROCESSES),
            allow_desktop_input=self.agent_allow_desktop_input,
            allow_clipboard_read=self.agent_allow_clipboard_read,
            allow_cloud_sensitive_data=self.agent_allow_cloud_sensitive_data,
            browser_allowed_domains=self.browser_allowed_domains,
            browser_blocked_domains=self.browser_blocked_domains,
            browser_allow_http=self.browser_allow_http,
            allow_browser_form_submission=self.browser_allow_form_submission,
            allow_browser_file_transfer=self.browser_allow_file_transfer,
            autonomous_execution=self.agent_autonomous_execution,
            allow_unrestricted_applications=self.agent_allow_unrestricted_applications,
            allow_unrestricted_browser_domains=self.browser_allow_unrestricted_domains,
        )

    def to_execution_limits(self) -> ExecutionLimits:
        """Build bounded ExecutionLimits for agent task orchestration."""
        return ExecutionLimits(
            max_steps_per_task=self.agent_max_steps_per_task,
            max_tool_calls_per_task=self.agent_max_tool_calls_per_task,
            max_retries_per_tool_call=self.agent_max_retries_per_tool_call,
        )

    def to_agent_engine_config(self) -> AgentEngineConfig:
        """Build validated AgentEngine configuration."""
        return AgentEngineConfig(
            use_llm_planner=self.agent_use_llm_planner,
            use_llm_synthesis=self.agent_use_llm_synthesis,
            fast_synthesis_for_direct_tools=self.agent_fast_synthesis_for_direct_tools,
            use_react_loop=self.agent_use_react_loop,
            react_max_history_steps=self.agent_react_max_history_steps,
            react_max_tool_catalog=self.agent_react_max_tool_catalog,
            react_max_observation_chars=self.agent_react_max_observation_chars,
            react_auto_finish_single_tool=self.agent_react_auto_finish_single_tool,
        )

    def to_workflow_config(self) -> Any:
        """Build bounded WorkflowConfig for Phase 12 agentic workflows."""
        from aura.workflows import WorkflowConfig

        return WorkflowConfig(
            max_steps_per_workflow=self.workflow_max_steps_per_workflow,
            max_retries_per_step=self.workflow_max_retries_per_step,
            require_plan_approval_for_writes=(self.workflow_require_plan_approval_for_writes),
            large_change_step_threshold=self.workflow_large_change_step_threshold,
            max_checkpoints_per_run=self.workflow_max_checkpoints_per_run,
        )

    def to_integration_config(self) -> Any:
        """Build bounded IntegrationConfig for Phase 13 external integrations."""
        from aura.integrations import IntegrationConfig

        return IntegrationConfig(
            vault_dir=self.data_dir / "integrations",
            http_timeout_seconds=self.integrations_http_timeout_seconds,
            max_audit_entries=self.integrations_max_audit_entries,
        )

    def to_multimodal_config(self) -> Any:
        """Build bounded MultimodalConfig for Phase 14 multimodal intelligence."""
        from aura.multimodal import MultimodalConfig

        return MultimodalConfig(
            max_image_bytes=self.multimodal_max_image_bytes,
            allow_cloud_vision=self.multimodal_allow_cloud_vision,
            allow_cloud_for_screenshots=self.multimodal_allow_cloud_for_screenshots,
            require_screenshot_authorization=self.multimodal_require_screenshot_authorization,
            require_approval_for_fix_actions=self.multimodal_require_approval_for_fix_actions,
            max_audit_entries=self.multimodal_max_audit_entries,
        )

    def to_proactive_config(self) -> Any:
        """Build bounded ProactiveConfig for Phase 15 proactive assistant."""
        from aura.proactive import ProactiveConfig

        return ProactiveConfig(
            enabled=self.proactive_enabled,
            start_background_loop=self.proactive_start_background_loop,
            poll_interval_seconds=self.proactive_poll_interval_seconds,
            max_concurrent_runs=self.proactive_max_concurrent_runs,
            default_timezone=self.proactive_default_timezone,
            max_notifications_retained=self.proactive_max_notifications_retained,
            require_explicit_user_configuration=(
                self.proactive_require_explicit_user_configuration
            ),
            require_approval_for_write_scopes=(self.proactive_require_approval_for_write_scopes),
            quiet_hours_start=self.proactive_quiet_hours_start,
            quiet_hours_end=self.proactive_quiet_hours_end,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached application settings instance."""
    return Settings()
