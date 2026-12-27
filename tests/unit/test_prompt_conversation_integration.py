"""Integration tests for Milestone 7: ConversationEngine and Application prompt wiring."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    MessageRole,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    TokenUsage,
)
from aura.ai.manager import AIProviderManager
from aura.ai.provider import AIProvider
from aura.conversation.engine import ConversationEngine
from aura.core.application import Application
from aura.core.config import Settings
from aura.prompting import (
    ContextBuilder,
    MemoryRetriever,
    PromptOptimizer,
    RequestDomain,
    UserProfileManager,
)
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.storage.repositories import ConversationRepository


class _RecordingFakeProvider:
    def __init__(self, provider_id: str = "ollama") -> None:
        self._provider_id = provider_id
        self._initialized = False
        self.requests: list[GenerationRequest] = []

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(text_generation=True, streaming=True, structured_output=True)

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    async def initialize(self) -> None:
        self._initialized = True

    async def unload(self, model_id: str | None = None) -> None:
        _ = model_id
        return None

    async def close(self) -> None:
        self._initialized = False

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return (
            ModelMetadata(
                provider_id=self._provider_id,
                model_id="gemma3:4b",
                display_name="gemma3:4b",
                capabilities=self.capabilities,
            ),
            ModelMetadata(
                provider_id=self._provider_id,
                model_id="qwen2.5-coder:7b",
                display_name="qwen2.5-coder:7b",
                capabilities=self.capabilities,
            ),
        )

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.requests.append(request)
        return GenerationResponse(
            provider_id=self._provider_id,
            model_id=request.model_id,
            content=f"Handled by {request.model_id}",
            finish_reason="stop",
            usage=TokenUsage(input_tokens=40, output_tokens=10, total_tokens=50),
        )

    async def generate_structured(
        self,
        request: StructuredGenerationRequest[Any],
    ) -> StructuredGenerationResponse[Any]:
        raise NotImplementedError(f"Structured generation not used for {request.model_id}")

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        return self._stream_impl(request)

    async def _stream_impl(
        self,
        request: GenerationRequest,
    ) -> AsyncIterator[StreamingChunk]:
        self.requests.append(request)
        yield StreamingChunk(
            provider_id=self._provider_id,
            model_id=request.model_id,
            index=0,
            delta="Streamed ",
            is_final=False,
        )
        yield StreamingChunk(
            provider_id=self._provider_id,
            model_id=request.model_id,
            index=1,
            delta=f"by {request.model_id}",
            is_final=True,
            finish_reason="stop",
            usage=TokenUsage(input_tokens=40, output_tokens=10, total_tokens=50),
        )


@pytest.mark.asyncio
async def test_conversation_engine_injects_isolated_context_across_models_and_sessions(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "aura.db"))
    await db.start()
    try:
        repo = ConversationRepository(db)
        provider = _RecordingFakeProvider()
        assert isinstance(provider, AIProvider)

        ai_manager = AIProviderManager()
        ai_manager.register_provider(provider)
        for meta in await provider.list_models():
            ai_manager.register_model(meta)
        ai_manager.select_model("ollama", "gemma3:4b")

        profile_mgr = UserProfileManager(db_path=tmp_path / "profiles.db", seed_defaults=True)
        ctx_builder = ContextBuilder(
            profile_manager=profile_mgr,
            memory_retriever=MemoryRetriever(),
        )
        engine = ConversationEngine(
            repository=repo,
            ai_manager=ai_manager,
            prompt_context_builder=ctx_builder,
            prompt_optimizer=PromptOptimizer(),
        )

        # Session 1: AURA AI query on gemma3:4b
        conv1 = await engine.create_conversation(title="AURA Dev")
        res1 = await engine.send_message(
            conv1.conversation_id,
            "Explain PolicyEngine in AURA AI.",
        )
        assert res1.model_id == "gemma3:4b"
        assert engine.last_context_diagnostics is not None
        assert engine.last_context_diagnostics.domain == RequestDomain.PROJECT_AURA
        assert engine.last_context_diagnostics.active_project_id == "aura_ai"
        sent1 = "\n".join(m.content for m in provider.requests[-1].messages)
        assert "## 1. IDENTITY" in sent1
        assert 'project_id="aura_ai"' in sent1
        assert "Aman" in sent1

        # Session 2: Switch to qwen2.5-coder:7b with a general DSA query (streaming path)
        conv2 = await engine.create_conversation(title="DSA Practice")
        events = []
        async for evt in engine.stream_message(
            conv2.conversation_id,
            "Explain binary search edge cases in Python.",
            model_id="qwen2.5-coder:7b",
        ):
            events.append(evt)
        assert events[-1].is_final is True
        assert engine.last_context_diagnostics is not None
        assert engine.last_context_diagnostics.active_project_id is None
        sent2 = "\n".join(m.content for m in provider.requests[-1].messages)
        assert "## 1. IDENTITY" in sent2
        assert 'project_id="aura_ai"' not in sent2
        assert provider.requests[-1].messages[-1].role == MessageRole.USER
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_application_wires_prompting_subsystem_with_real_services(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "data",
        ai_default_model="gemma3:4b",
    )
    app = Application(settings, logging.getLogger("aura.test.prompting"))
    await app.start()
    try:
        assert app.system_prompt_manager.get_active_template().version == "1.0.0"
        entries = app.user_profile_manager.get_entries()
        assert len(entries) >= 10
        assert app.prompt_context_builder is not None
        assert app.prompt_optimizer is not None
        assert (tmp_path / "data" / "user_profiles.db").exists()
    finally:
        await app.shutdown()
