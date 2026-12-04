"""Unit tests for ConversationEngine orchestration, streaming, summarization, and safety."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest

from aura.ai import (
    AIProviderManager,
    GenerationRequest,
    GenerationResponse,
    MessageRole,
    ModelMetadata,
    ProviderCapabilities,
    ProviderUnavailableError,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    TokenUsage,
)
from aura.conversation import (
    ContextWindowConfig,
    ConversationEngine,
    ConversationEngineConfig,
    InvalidConversationDataError,
    ResponsePreferences,
    ResponseVerbosity,
    SummarizationConfig,
    TurnIntent,
)
from aura.storage import ConversationRepository, DatabaseConfig, DatabaseManager


class _ScriptedChatProvider:
    """Deterministic AI provider recording every prompt sent by ConversationEngine."""

    provider_id = "fake"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=False,
    )

    def __init__(self) -> None:
        self.generate_replies: list[str | Exception] = []
        self.stream_scripts: list[list[StreamingChunk | Exception]] = []
        self.generate_requests: list[GenerationRequest] = []
        self.stream_requests: list[GenerationRequest] = []
        self.stream_block_event: asyncio.Event | None = None
        self.stream_emitted_event: asyncio.Event | None = None

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_requests.append(request)
        outcome = self.generate_replies.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content=outcome,
            finish_reason="stop",
            usage=TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        self.stream_requests.append(request)
        script = self.stream_scripts.pop(0)

        async def _iterator() -> AsyncIterator[StreamingChunk]:
            for idx, item in enumerate(script):
                if isinstance(item, Exception):
                    raise item
                yield item
                if idx == 0 and self.stream_emitted_event is not None:
                    self.stream_emitted_event.set()
                if idx == 0 and self.stream_block_event is not None:
                    await self.stream_block_event.wait()

        return _iterator()

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


async def _make_stack(
    tmp_path: Path,
    *,
    config: ConversationEngineConfig | None = None,
) -> tuple[DatabaseManager, AIProviderManager, _ScriptedChatProvider, ConversationEngine]:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "aura.db"))
    await db.start()
    repo = ConversationRepository(db)

    provider = _ScriptedChatProvider()
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(
        ModelMetadata(
            provider_id="fake",
            model_id="qwen2.5:3b",
            capabilities=ProviderCapabilities(text_generation=True, streaming=True),
        )
    )
    manager.select_model("fake", "qwen2.5:3b")

    engine = ConversationEngine(repo, manager, config=config)
    return db, manager, provider, engine


@pytest.mark.asyncio
async def test_send_message_persists_turns_auto_titles_and_grounds_follow_up(
    tmp_path: Path,
) -> None:
    db, manager, provider, engine = await _make_stack(
        tmp_path,
        config=ConversationEngineConfig(auto_summarize=False),
    )
    provider.generate_replies = [
        "WAL mode writes changes to a write-ahead log for concurrent reads.",
        "Because readers do not block the writer.",
    ]

    try:
        session_id = uuid4()
        conv = await engine.create_conversation(session_id=session_id)
        assert conv.title is None

        turn1 = await engine.send_message(
            conv.conversation_id,
            "Explain SQLite WAL mode.",
            preferences=ResponsePreferences(verbosity=ResponseVerbosity.CONCISE),
        )
        assert turn1.conversation.title == "Explain SQLite WAL mode."
        assert turn1.conversation.session_id == session_id
        assert turn1.user_message.sequence == 1
        assert turn1.assistant_message.sequence == 2
        assert turn1.clarification_requested is False
        assert turn1.usage == TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)
        assert "brief and to the point" in provider.generate_requests[0].messages[0].content

        turn2 = await engine.send_message(conv.conversation_id, "Why is that faster?")
        assert turn2.analysis.is_follow_up is True
        assert turn2.analysis.is_ambiguous is False
        assert turn2.assistant_message.sequence == 4
        assert "SQLite WAL mode" in provider.generate_requests[1].messages[0].content

        history = await engine.get_history(conv.conversation_id)
        assert [m.sequence for m in history] == [1, 2, 3, 4]

        hits = await engine.search_conversations("write-ahead log")
        assert len(hits) == 1
        assert hits[0].conversation_id == conv.conversation_id
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_send_message_short_circuits_ambiguous_request_without_model_call(
    tmp_path: Path,
) -> None:
    db, manager, provider, engine = await _make_stack(tmp_path)
    try:
        conv = await engine.create_conversation()
        turn = await engine.send_message(conv.conversation_id, "Fix it")

        assert turn.clarification_requested is True
        assert turn.analysis.is_ambiguous is True
        assert turn.context is None
        assert provider.generate_requests == []
        assert turn.assistant_message.content.endswith("?")

        # Follow-up answer is classified as clarification reply and calls the model.
        provider.generate_replies = ["Check the timeout in provider.py line 140."]
        turn2 = await engine.send_message(conv.conversation_id, "The timeout in provider.py")
        assert turn2.clarification_requested is False
        assert turn2.analysis.intent is TurnIntent.CLARIFICATION_REPLY
        assert len(provider.generate_requests) == 1
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_stream_message_emits_ordered_events_persists_and_triggers_summary(
    tmp_path: Path,
) -> None:
    config = ConversationEngineConfig(
        context_window=ContextWindowConfig(
            max_context_tokens=512,
            reserve_output_tokens=64,
            max_summary_tokens=96,
            min_free_tokens_for_turn=32,
        ),
        summarization=SummarizationConfig(
            trigger_message_count=4,
            trigger_token_threshold=99999,
            keep_recent_messages=2,
        ),
        auto_summarize=True,
    )
    db, manager, provider, engine = await _make_stack(tmp_path, config=config)
    provider.stream_scripts = [
        [
            StreamingChunk(provider_id="fake", model_id="qwen2.5:3b", index=0, delta="Hello"),
            StreamingChunk(
                provider_id="fake",
                model_id="qwen2.5:3b",
                index=1,
                delta=" world",
                is_final=True,
                finish_reason="stop",
                usage=TokenUsage(input_tokens=6, output_tokens=2, total_tokens=8),
            ),
        ],
        [
            StreamingChunk(
                provider_id="fake",
                model_id="qwen2.5:3b",
                index=0,
                delta="Second reply",
                is_final=True,
                finish_reason="stop",
            )
        ],
    ]
    # Summarizer calls generate() after 4th message is persisted.
    provider.generate_replies = ["User greeted AURA and received Hello world."]

    try:
        conv = await engine.create_conversation(title="Streaming Chat")

        events1 = [
            ev async for ev in engine.stream_message(conv.conversation_id, "Say hello")
        ]
        assert [e.index for e in events1] == [0, 1]
        assert "".join(e.delta for e in events1) == "Hello world"
        assert events1[-1].is_final is True
        assert events1[-1].turn_result is not None
        assert events1[-1].turn_result.assistant_message.content == "Hello world"
        assert events1[-1].turn_result.summarization is not None
        assert events1[-1].turn_result.summarization.updated is False

        events2 = [
            ev async for ev in engine.stream_message(conv.conversation_id, "Tell me more")
        ]
        final_turn = events2[-1].turn_result
        assert final_turn is not None
        assert final_turn.summarization is not None
        assert final_turn.summarization.updated is True
        assert final_turn.summarization.through_sequence == 2
        assert final_turn.conversation.summary == "User greeted AURA and received Hello world."
        assert final_turn.conversation.summary_through_sequence == 2
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_stream_cancellation_does_not_persist_partial_assistant_message(
    tmp_path: Path,
) -> None:
    db, manager, provider, engine = await _make_stack(
        tmp_path,
        config=ConversationEngineConfig(auto_summarize=False),
    )
    provider.stream_emitted_event = asyncio.Event()
    provider.stream_block_event = asyncio.Event()
    provider.stream_scripts = [
        [
            StreamingChunk(provider_id="fake", model_id="qwen2.5:3b", index=0, delta="Partial"),
            StreamingChunk(
                provider_id="fake",
                model_id="qwen2.5:3b",
                index=1,
                delta=" complete",
                is_final=True,
            ),
        ]
    ]

    try:
        conv = await engine.create_conversation(title="Cancel Test")
        received: list[str] = []

        async def consume() -> None:
            async for event in engine.stream_message(conv.conversation_id, "Write a poem"):
                received.append(event.delta)

        task = asyncio.create_task(consume())
        await provider.stream_emitted_event.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert received == ["Partial"]
        history = await engine.get_history(conv.conversation_id)
        # User turn persisted, but truncated assistant stream was never saved.
        assert len(history) == 1
        assert history[0].role is MessageRole.USER
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_summarization_failure_does_not_discard_saved_assistant_reply(
    tmp_path: Path,
) -> None:
    config = ConversationEngineConfig(
        summarization=SummarizationConfig(
            trigger_message_count=4,
            trigger_token_threshold=99999,
            keep_recent_messages=2,
        ),
        auto_summarize=True,
    )
    db, manager, provider, engine = await _make_stack(tmp_path, config=config)
    provider.generate_replies = [
        "Reply 1",
        "Reply 2",
        ProviderUnavailableError("temporary summary error"),
    ]

    try:
        conv = await engine.create_conversation(title="Resilient Summary")
        await engine.send_message(conv.conversation_id, "First message")
        turn2 = await engine.send_message(conv.conversation_id, "Second message")

        assert turn2.assistant_message.content == "Reply 2"
        assert turn2.summarization is None
        assert turn2.conversation.message_count == 4
        assert turn2.conversation.summary is None
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_engine_rejects_blank_input_and_supports_deletion(tmp_path: Path) -> None:
    db, manager, _, engine = await _make_stack(tmp_path)
    try:
        conv = await engine.create_conversation(title="Disposable")

        with pytest.raises(InvalidConversationDataError):
            await engine.send_message(conv.conversation_id, "   ")

        with pytest.raises(InvalidConversationDataError):
            engine.stream_message(conv.conversation_id, "   ")

        await engine.delete_conversation(conv.conversation_id)
        assert await engine.list_conversations() == ()
    finally:
        await engine.stop()
        await manager.close_all()
        await db.stop()
