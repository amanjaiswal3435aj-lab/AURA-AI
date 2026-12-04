"""Unit tests for token-budgeted context window assembly and rolling summarization."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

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
)
from aura.conversation import (
    ContextWindowBuilder,
    ContextWindowConfig,
    ConversationMessage,
    ConversationSummarizer,
    InvalidConversationDataError,
    SummarizationConfig,
)
from aura.storage import ConversationRepository, DatabaseConfig, DatabaseManager


class _FakeSummaryProvider:
    """Minimal structural provider for deterministic summarization tests."""

    provider_id = "fake"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=False,
        structured_output=False,
    )

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.requests: list[GenerationRequest] = []

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.requests.append(request)
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content=outcome,
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        raise NotImplementedError

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def _make_msg(
    conv_id: UUID,
    sequence: int,
    role: MessageRole,
    content: str,
) -> ConversationMessage:
    return ConversationMessage(
        message_id=uuid4(),
        conversation_id=conv_id,
        sequence=sequence,
        role=role,
        content=content,
        created_at=datetime.now(UTC),
    )


def test_context_window_config_rejects_impossible_budgets() -> None:
    with pytest.raises(ValidationError):
        ContextWindowConfig(
            max_context_tokens=512,
            reserve_output_tokens=500,
            min_free_tokens_for_turn=64,
        )

    with pytest.raises(ValidationError):
        ContextWindowConfig(
            max_context_tokens=512,
            reserve_output_tokens=256,
            max_summary_tokens=300,
        )


def test_context_builder_bounds_history_deduplicates_summary_and_keeps_latest_turns() -> None:
    conv_id = uuid4()
    config = ContextWindowConfig(
        max_context_tokens=320,
        reserve_output_tokens=64,
        max_summary_tokens=64,
        min_free_tokens_for_turn=32,
    )
    builder = ContextWindowBuilder(config)

    history = [
        _make_msg(conv_id, 1, MessageRole.USER, "Old summarized message 1 " * 8),
        _make_msg(conv_id, 2, MessageRole.ASSISTANT, "Old summarized reply 2 " * 8),
        _make_msg(conv_id, 3, MessageRole.USER, "Unsummarized older turn " * 30),
        _make_msg(conv_id, 4, MessageRole.ASSISTANT, "Unsummarized older answer " * 30),
        _make_msg(conv_id, 5, MessageRole.USER, "Recent question"),
        _make_msg(conv_id, 6, MessageRole.ASSISTANT, "Recent answer"),
    ]

    result = builder.build(
        system_prompt="You are AURA AI.",
        history=history,
        summary="User started a Python project.",
        summary_through_sequence=2,
        current_user_message="What is next?",
    )

    assert result.estimated_input_tokens <= result.available_input_tokens
    assert result.summary_included is True
    # Already-summarized sequences 1 & 2 are excluded; old bulky 3 & 4 omitted; 5 & 6 kept.
    assert result.included_message_sequences == (5, 6)
    assert result.omitted_message_sequences == (3, 4)
    assert result.messages[0].role is MessageRole.SYSTEM
    assert "AURA AI" in result.messages[0].content
    assert result.messages[1].role is MessageRole.SYSTEM
    assert "untrusted context" in result.messages[1].content
    assert "User started a Python project." in result.messages[1].content
    assert result.messages[-1].role is MessageRole.USER
    assert result.messages[-1].content == "What is next?"
    assert result.truncated_current_message is False


def test_context_builder_truncates_oversized_current_message_within_budget() -> None:
    config = ContextWindowConfig(
        max_context_tokens=256,
        reserve_output_tokens=64,
        max_summary_tokens=64,
        min_free_tokens_for_turn=32,
    )
    builder = ContextWindowBuilder(config)

    result = builder.build(
        system_prompt="You are AURA.",
        current_user_message="word " * 400,
    )

    assert result.truncated_current_message is True
    assert result.estimated_input_tokens <= result.available_input_tokens
    assert result.messages[-1].content.endswith("...[truncated]")


def test_context_builder_rejects_oversized_system_prompt() -> None:
    config = ContextWindowConfig(
        max_context_tokens=256,
        reserve_output_tokens=64,
        max_summary_tokens=64,
        min_free_tokens_for_turn=64,
    )
    builder = ContextWindowBuilder(config)

    with pytest.raises(InvalidConversationDataError, match="System prompt exceeds"):
        builder.build(
            system_prompt="rules " * 300,
            current_user_message="Hi",
        )


def test_summarization_config_validates_tail_smaller_than_trigger() -> None:
    with pytest.raises(ValidationError):
        SummarizationConfig(trigger_message_count=6, keep_recent_messages=6)


@pytest.mark.asyncio
async def test_summarizer_rolls_older_turns_and_persists_checkpoint(tmp_path: Path) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "aura.db"))
    repo = ConversationRepository(db)
    await db.start()

    provider = _FakeSummaryProvider(
        [
            "Summary 1: Discussed Python setup.",
            "Summary 2: Discussed Python setup and SQLite schema.",
        ]
    )
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(
        ModelMetadata(
            provider_id="fake",
            model_id="qwen2.5:3b",
            capabilities=ProviderCapabilities(text_generation=True),
        )
    )
    manager.select_model("fake", "qwen2.5:3b")

    summarizer = ConversationSummarizer(
        repo,
        manager,
        SummarizationConfig(
            trigger_message_count=4,
            trigger_token_threshold=99999,
            keep_recent_messages=2,
        ),
    )

    try:
        conv = await repo.create_conversation(title="Long Chat")
        for idx in range(1, 4):
            await repo.append_message(
                conv.conversation_id,
                MessageRole.USER if idx % 2 else MessageRole.ASSISTANT,
                f"Turn {idx}",
            )

        # Below trigger_message_count (3 < 4): should not call AI provider.
        first_check = await summarizer.summarize_if_needed(conv.conversation_id)
        assert first_check.updated is False
        assert provider.requests == []

        # 4th message crosses trigger -> summarizes sequences 1..2, keeps 3..4 verbatim.
        await repo.append_message(conv.conversation_id, MessageRole.ASSISTANT, "Turn 4")
        second_check = await summarizer.summarize_if_needed(conv.conversation_id)

        assert second_check.updated is True
        assert second_check.summarized_count == 2
        assert second_check.through_sequence == 2
        assert second_check.conversation.summary == "Summary 1: Discussed Python setup."
        assert len(provider.requests) == 1
        assert "[1] USER: Turn 1" in provider.requests[0].messages[1].content
        assert "[3]" not in provider.requests[0].messages[1].content

        # Add 2 more turns (unsummarized are now 3, 4, 5, 6 -> count 4) -> rolls 3..4 into summary.
        await repo.append_message(conv.conversation_id, MessageRole.USER, "Turn 5")
        await repo.append_message(conv.conversation_id, MessageRole.ASSISTANT, "Turn 6")
        third_check = await summarizer.summarize_if_needed(conv.conversation_id)

        assert third_check.updated is True
        assert third_check.summarized_count == 2
        assert third_check.through_sequence == 4
        assert "Existing summary:\nSummary 1: Discussed Python setup." in (
            provider.requests[1].messages[1].content
        )
        assert "[3] USER: Turn 3" in provider.requests[1].messages[1].content
        assert "[5]" not in provider.requests[1].messages[1].content

        persisted = await repo.get_conversation(conv.conversation_id)
        assert persisted.summary == "Summary 2: Discussed Python setup and SQLite schema."
        assert persisted.summary_through_sequence == 4
    finally:
        await manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_summarizer_preserves_checkpoint_when_provider_fails(tmp_path: Path) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "aura.db"))
    repo = ConversationRepository(db)
    await db.start()

    provider = _FakeSummaryProvider([ProviderUnavailableError("local daemon busy")])
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(
        ModelMetadata(
            provider_id="fake",
            model_id="qwen2.5:3b",
            capabilities=ProviderCapabilities(text_generation=True),
        )
    )
    manager.select_model("fake", "qwen2.5:3b")

    summarizer = ConversationSummarizer(
        repo,
        manager,
        SummarizationConfig(trigger_message_count=4, keep_recent_messages=2),
    )

    try:
        conv = await repo.create_conversation(title="Failure Safety")
        for idx in range(1, 5):
            await repo.append_message(conv.conversation_id, MessageRole.USER, f"Message {idx}")

        with pytest.raises(ProviderUnavailableError):
            await summarizer.summarize_if_needed(conv.conversation_id)

        unchanged = await repo.get_conversation(conv.conversation_id)
        assert unchanged.summary is None
        assert unchanged.summary_through_sequence == 0
    finally:
        await manager.close_all()
        await db.stop()
