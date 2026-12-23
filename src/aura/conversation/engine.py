"""Conversation Engine orchestrating history, context budgets, analysis, and streaming."""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from aura.ai.contracts import (
    GenerationParameters,
    GenerationRequest,
    MessageRole,
    TokenUsage,
)
from aura.ai.exceptions import AIProviderError, ProviderResponseError
from aura.ai.manager import AIProviderManager
from aura.ai.resilience import FallbackPolicy, RetryPolicy
from aura.conversation.analysis import TurnAnalysis, TurnAnalyzer
from aura.conversation.context import (
    ContextWindowBuilder,
    ContextWindowConfig,
    ContextWindowResult,
)
from aura.conversation.contracts import (
    ConversationMessage,
    ConversationRecord,
    ConversationSearchHit,
    ConversationStatus,
)
from aura.conversation.exceptions import InvalidConversationDataError
from aura.conversation.preferences import ResponsePreferences
from aura.conversation.summarizer import (
    ConversationSummarizer,
    SummarizationConfig,
    SummaryUpdateResult,
)

if TYPE_CHECKING:
    from aura.prompting.context_builder import ContextBuilder
    from aura.prompting.optimizer import ContextDiagnostics, PromptOptimizer
    from aura.prompting.perception import TurnScopedPerceptionBuffer
    from aura.storage.repositories import ConversationRepository

_DEFAULT_SYSTEM_PROMPT = (
    "You are AURA AI (Autonomous Utility and Reasoning Assistant), a local-first "
    "personal assistant running on the user's Windows computer. Be accurate, clear, "
    "and honest about uncertainty. Never claim an action or file change succeeded "
    "unless verified."
)

logger = logging.getLogger(__name__)


def _derive_conversation_title(user_message: str, max_length: int = 80) -> str:
    """Derive a compact conversation title from the opening user turn."""
    compact = " ".join(user_message.split())
    if len(compact) <= max_length:
        return compact
    clipped = compact[: max_length - 3].rsplit(" ", 1)[0].rstrip()
    if not clipped:
        clipped = compact[: max_length - 3]
    return f"{clipped}..."


class ConversationEngineConfig(BaseModel):
    """Validated configuration controlling ConversationEngine behavior."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    system_prompt: str = Field(default=_DEFAULT_SYSTEM_PROMPT, min_length=1, max_length=4000)
    default_preferences: ResponsePreferences = Field(default_factory=ResponsePreferences)
    context_window: ContextWindowConfig = Field(default_factory=ContextWindowConfig)
    summarization: SummarizationConfig = Field(default_factory=SummarizationConfig)
    auto_summarize: bool = True
    auto_title: bool = True
    clarify_on_ambiguity: bool = True


class ConversationTurnResult(BaseModel):
    """Immutable outcome of one completed conversation turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    conversation: ConversationRecord
    user_message: ConversationMessage
    assistant_message: ConversationMessage
    analysis: TurnAnalysis
    context: ContextWindowResult | None = None
    clarification_requested: bool = False
    summarization: SummaryUpdateResult | None = None
    provider_id: str | None = None
    model_id: str | None = None
    finish_reason: str | None = None
    usage: TokenUsage | None = None


class ConversationStreamEvent(BaseModel):
    """One ordered streaming event emitted by ConversationEngine.stream_message()."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=False,
    )

    conversation_id: UUID
    index: int = Field(ge=0)
    delta: str
    is_final: bool = False
    clarification_requested: bool = False
    turn_result: ConversationTurnResult | None = None


class ConversationEngine:
    """Coordinate persistent multi-turn conversations over AIProviderManager.

    Implements ``LifecycleComponent`` cleanly with lazy provider interaction.
    """

    def __init__(
        self,
        repository: ConversationRepository,
        ai_manager: AIProviderManager,
        config: ConversationEngineConfig | None = None,
        *,
        analyzer: TurnAnalyzer | None = None,
        context_builder: ContextWindowBuilder | None = None,
        summarizer: ConversationSummarizer | None = None,
        prompt_context_builder: ContextBuilder | None = None,
        prompt_optimizer: PromptOptimizer | None = None,
        perception_buffer: TurnScopedPerceptionBuffer | None = None,
    ) -> None:
        self._repository = repository
        self._ai_manager = ai_manager
        self._config = config or ConversationEngineConfig()
        self._preferences = self._config.default_preferences
        self._analyzer = analyzer or TurnAnalyzer()
        self._context_builder = context_builder or ContextWindowBuilder(self._config.context_window)
        self._summarizer = summarizer or ConversationSummarizer(
            repository=repository,
            ai_manager=ai_manager,
            config=self._config.summarization,
        )
        self._prompt_context_builder = prompt_context_builder
        self._prompt_optimizer = prompt_optimizer
        self._perception_buffer = perception_buffer
        self._last_context_diagnostics: ContextDiagnostics | None = None
        self._conversation_locks: dict[UUID, asyncio.Lock] = {}

    @property
    def name(self) -> str:
        """Return the unique application lifecycle component name."""
        return "conversation_engine"

    @property
    def config(self) -> ConversationEngineConfig:
        """Return immutable conversation engine configuration."""
        return self._config

    @property
    def preferences(self) -> ResponsePreferences:
        """Return active default response preferences."""
        return self._preferences

    def set_preferences(self, preferences: ResponsePreferences) -> None:
        """Update active default response preferences."""
        if not isinstance(preferences, ResponsePreferences):
            raise InvalidConversationDataError(
                "preferences must be a ResponsePreferences instance."
            )
        self._preferences = preferences

    @property
    def last_context_diagnostics(self) -> ContextDiagnostics | None:
        """Return diagnostics from the most recent managed prompt assembly, if any."""
        return self._last_context_diagnostics

    @property
    def perception_buffer(self) -> TurnScopedPerceptionBuffer | None:
        """Return the attached turn-scoped perception buffer, if any."""
        return self._perception_buffer

    def configure_prompting(
        self,
        *,
        context_builder: ContextBuilder | None,
        optimizer: PromptOptimizer | None,
        perception_buffer: TurnScopedPerceptionBuffer | None = None,
    ) -> None:
        """Attach or detach the managed Prompt Engineering & Context Management pipeline."""
        self._prompt_context_builder = context_builder
        self._prompt_optimizer = optimizer
        if perception_buffer is not None:
            self._perception_buffer = perception_buffer

    async def start(self) -> None:
        """Participate in application startup without eagerly contacting AI providers."""
        return None

    async def stop(self) -> None:
        """Release transient per-conversation locks during shutdown."""
        self._conversation_locks.clear()

    def _get_lock(self, conversation_id: UUID) -> asyncio.Lock:
        lock = self._conversation_locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._conversation_locks[conversation_id] = lock
        return lock

    async def create_conversation(
        self,
        *,
        title: str | None = None,
        session_id: UUID | None = None,
    ) -> ConversationRecord:
        """Create and persist a new conversation."""
        return await self._repository.create_conversation(
            title=title,
            session_id=session_id,
        )

    async def get_conversation(self, conversation_id: UUID) -> ConversationRecord:
        """Fetch metadata for one persisted conversation."""
        return await self._repository.get_conversation(conversation_id)

    async def list_conversations(
        self,
        *,
        session_id: UUID | None = None,
        status: ConversationStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[ConversationRecord, ...]:
        """List persisted conversations ordered by recent activity."""
        return await self._repository.list_conversations(
            session_id=session_id,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def get_history(
        self,
        conversation_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> tuple[ConversationMessage, ...]:
        """Retrieve ordered message history for a conversation."""
        return await self._repository.get_messages(
            conversation_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    async def search_conversations(
        self,
        query: str,
        *,
        conversation_id: UUID | None = None,
        limit: int = 20,
    ) -> tuple[ConversationSearchHit, ...]:
        """Search persisted conversation messages."""
        return await self._repository.search_messages(
            query,
            conversation_id=conversation_id,
            limit=limit,
        )

    async def delete_conversation(self, conversation_id: UUID) -> None:
        """Delete a conversation, its messages, and its transient lock."""
        await self._repository.delete_conversation(conversation_id)
        self._conversation_locks.pop(conversation_id, None)

    def _resolve_target_model(
        self,
        provider_id: str | None,
        model_id: str | None,
    ) -> tuple[str | None, str]:
        if model_id is not None:
            return provider_id, model_id
        selected = self._ai_manager.selected_model
        if selected is None:
            raise InvalidConversationDataError(
                "No model_id was supplied and no AI model is currently selected."
            )
        return provider_id or selected.provider_id, selected.model_id

    @staticmethod
    def _validate_user_message(user_message: str) -> str:
        if not isinstance(user_message, str) or not user_message.strip():
            raise InvalidConversationDataError("User message must not be empty.")
        return user_message

    def _should_short_circuit_clarification(
        self,
        analysis: TurnAnalysis,
        preferences: ResponsePreferences,
    ) -> bool:
        return (
            self._config.clarify_on_ambiguity
            and preferences.ask_clarifying_questions_when_ambiguous
            and analysis.is_ambiguous
            and analysis.clarification_question is not None
        )

    def _build_context(
        self,
        *,
        conversation: ConversationRecord,
        history: tuple[ConversationMessage, ...],
        analysis: TurnAnalysis,
        preferences: ResponsePreferences,
        current_user_message: str,
        spoken: bool = False,
    ) -> ContextWindowResult:
        if spoken:
            from aura.voice.sanitizer import AURA_MULTILINGUAL_VOICE_PROMPT

            extra_notes: list[str] = [
                AURA_MULTILINGUAL_VOICE_PROMPT,
                preferences.to_system_instructions(spoken=True),
            ]
        else:
            extra_notes = [preferences.to_system_instructions()]
        if analysis.context_note:
            extra_notes.append(analysis.context_note)

        return self._context_builder.build(
            system_prompt=self._config.system_prompt,
            history=history,
            summary=conversation.summary,
            summary_through_sequence=conversation.summary_through_sequence,
            extra_system_notes=extra_notes,
            current_user_message=current_user_message,
        )

    async def _build_context_async(
        self,
        *,
        conversation: ConversationRecord,
        history: tuple[ConversationMessage, ...],
        analysis: TurnAnalysis,
        preferences: ResponsePreferences,
        current_user_message: str,
        model_id: str | None = None,
        spoken: bool = False,
        is_private: bool = False,
    ) -> ContextWindowResult:
        if self._prompt_context_builder is None or self._prompt_optimizer is None:
            return self._build_context(
                conversation=conversation,
                history=history,
                analysis=analysis,
                preferences=preferences,
                current_user_message=current_user_message,
                spoken=spoken,
            )

        if spoken:
            from aura.voice.sanitizer import AURA_MULTILINGUAL_VOICE_PROMPT

            extra_notes: list[str] = [
                AURA_MULTILINGUAL_VOICE_PROMPT,
                preferences.to_system_instructions(spoken=True),
            ]
        else:
            extra_notes = [preferences.to_system_instructions()]
        if analysis.context_note:
            extra_notes.append(analysis.context_note)
        if self._config.system_prompt != _DEFAULT_SYSTEM_PROMPT:
            extra_notes.append(self._config.system_prompt)

        external_payloads: tuple[str, ...] = ()
        buf = getattr(self, "_perception_buffer", None)
        if buf is not None and not is_private:
            external_payloads = tuple(buf.consume_external_payloads())

        try:
            if external_payloads:
                bundle = await self._prompt_context_builder.build(
                    user_message=current_user_message,
                    model_id=model_id,
                    session_summary=conversation.summary,
                    extra_task_notes=extra_notes,
                    external_content=external_payloads,
                )
            else:
                bundle = await self._prompt_context_builder.build(
                    user_message=current_user_message,
                    model_id=model_id,
                    session_summary=conversation.summary,
                    extra_task_notes=extra_notes,
                )
            optimized = self._prompt_optimizer.optimize(
                bundle=bundle,
                current_user_message=current_user_message,
                history=history,
                summary_through_sequence=conversation.summary_through_sequence,
                model_id=model_id,
                configured_num_ctx=self._config.context_window.max_context_tokens,
            )
        except Exception as exc:
            logger.warning(
                "Managed context assembly fell back to bounded ContextWindowBuilder: %s",
                exc,
            )
            return self._build_context(
                conversation=conversation,
                history=history,
                analysis=analysis,
                preferences=preferences,
                current_user_message=current_user_message,
                spoken=spoken,
            )

        self._last_context_diagnostics = optimized.diagnostics
        eligible = [
            msg
            for msg in history
            if msg.sequence > conversation.summary_through_sequence
            and msg.role in {MessageRole.USER, MessageRole.ASSISTANT}
        ]
        kept_n = optimized.diagnostics.included_history_count
        kept_msgs = eligible[-kept_n:] if kept_n > 0 else []
        kept_set = {m.sequence for m in kept_msgs}
        omitted_seqs = tuple(m.sequence for m in eligible if m.sequence not in kept_set)
        return ContextWindowResult(
            messages=optimized.messages,
            estimated_input_tokens=optimized.diagnostics.estimated_input_tokens,
            available_input_tokens=optimized.diagnostics.available_input_tokens,
            included_message_sequences=tuple(m.sequence for m in kept_msgs),
            omitted_message_sequences=omitted_seqs,
            summary_included="session_summary" in optimized.diagnostics.included_sections,
            truncated_current_message=False,
        )

    async def _maybe_auto_title(
        self,
        conversation: ConversationRecord,
        user_message: str,
    ) -> ConversationRecord:
        if not self._config.auto_title or conversation.title is not None:
            return conversation
        derived_title = _derive_conversation_title(user_message)
        return await self._repository.update_conversation(
            conversation.conversation_id,
            title=derived_title,
        )

    def _persist_episodic_brief(
        self,
        result: SummaryUpdateResult | None,
        *,
        user_message: str,
        is_private: bool,
    ) -> None:
        if (
            is_private
            or result is None
            or not result.updated
            or not result.conversation.summary
            or self._prompt_context_builder is None
        ):
            return
        save_fn = getattr(self._prompt_context_builder, "save_session_brief", None)
        if not callable(save_fn):
            return
        try:
            save_fn(
                summary=result.conversation.summary,
                user_message=user_message,
                is_private=is_private,
            )
        except Exception as exc:
            logger.warning(
                "Episodic brief persistence skipped for conversation %s: %s",
                result.conversation.conversation_id,
                exc,
            )

    async def _maybe_summarize(
        self,
        conversation_id: UUID,
        *,
        provider_id: str | None,
        model_id: str,
        user_message: str = "",
        is_private: bool = False,
    ) -> SummaryUpdateResult | None:
        if not self._config.auto_summarize:
            return None
        try:
            result = await self._summarizer.summarize_if_needed(
                conversation_id,
                provider_id=provider_id,
                model_id=model_id,
            )
            self._persist_episodic_brief(
                result,
                user_message=user_message,
                is_private=is_private,
            )
            return result
        except asyncio.CancelledError:
            raise
        except AIProviderError as exc:
            logger.warning(
                "Rolling summarization skipped for conversation %s: %s",
                conversation_id,
                exc,
            )
            return None

    async def send_message(
        self,
        conversation_id: UUID,
        user_message: str,
        *,
        provider_id: str | None = None,
        model_id: str | None = None,
        parameters: GenerationParameters | None = None,
        preferences: ResponsePreferences | None = None,
        retry_policy: RetryPolicy | None = None,
        fallback_policy: FallbackPolicy | None = None,
        timeout_seconds: float | None = None,
        spoken: bool = False,
        is_private: bool = False,
    ) -> ConversationTurnResult:
        """Process one non-streamed conversation turn with bounded context and persistence."""
        validated_message = self._validate_user_message(user_message)
        active_preferences = preferences or self._preferences
        lock = self._get_lock(conversation_id)

        async with lock:
            conversation = await self._repository.get_conversation(conversation_id)
            history = await self._repository.get_messages(
                conversation_id,
                after_sequence=conversation.summary_through_sequence,
            )
            analysis = self._analyzer.analyze(
                validated_message,
                history=history,
                summary=conversation.summary,
            )

            conversation = await self._maybe_auto_title(conversation, validated_message)
            user_row = await self._repository.append_message(
                conversation_id,
                MessageRole.USER,
                validated_message,
            )

            if (
                self._should_short_circuit_clarification(analysis, active_preferences)
                and analysis.clarification_question is not None
            ):
                assistant_row = await self._repository.append_message(
                    conversation_id,
                    MessageRole.ASSISTANT,
                    analysis.clarification_question,
                )
                refreshed = await self._repository.get_conversation(conversation_id)
                return ConversationTurnResult(
                    conversation=refreshed,
                    user_message=user_row,
                    assistant_message=assistant_row,
                    analysis=analysis,
                    context=None,
                    clarification_requested=True,
                )

            resolved_provider_id, resolved_model_id = self._resolve_target_model(
                provider_id,
                model_id,
            )
            context = await self._build_context_async(
                conversation=conversation,
                history=history,
                analysis=analysis,
                preferences=active_preferences,
                current_user_message=validated_message,
                model_id=resolved_model_id,
                spoken=spoken,
                is_private=is_private,
            )
            effective_parameters = parameters or GenerationParameters()
            if spoken and effective_parameters.think is None:
                effective_parameters = effective_parameters.model_copy(update={"think": False})
            request = GenerationRequest(
                model_id=resolved_model_id,
                messages=context.messages,
                parameters=effective_parameters,
            )
            response = await self._ai_manager.generate(
                request,
                provider_id=resolved_provider_id,
                retry_policy=retry_policy,
                fallback_policy=fallback_policy,
                timeout_seconds=timeout_seconds,
            )

            if not response.content.strip():
                raise ProviderResponseError("AI provider returned an empty response.")

            assistant_row = await self._repository.append_message(
                conversation_id,
                MessageRole.ASSISTANT,
                response.content,
                provider_id=response.provider_id,
                model_id=response.model_id,
                usage=response.usage,
            )
            summary_result = await self._maybe_summarize(
                conversation_id,
                provider_id=response.provider_id,
                model_id=response.model_id,
                user_message=user_message,
                is_private=is_private,
            )
            refreshed = await self._repository.get_conversation(conversation_id)
            return ConversationTurnResult(
                conversation=refreshed,
                user_message=user_row,
                assistant_message=assistant_row,
                analysis=analysis,
                context=context,
                clarification_requested=False,
                summarization=summary_result,
                provider_id=response.provider_id,
                model_id=response.model_id,
                finish_reason=response.finish_reason,
                usage=response.usage,
            )

    def stream_message(
        self,
        conversation_id: UUID,
        user_message: str,
        *,
        provider_id: str | None = None,
        model_id: str | None = None,
        parameters: GenerationParameters | None = None,
        preferences: ResponsePreferences | None = None,
        retry_policy: RetryPolicy | None = None,
        fallback_policy: FallbackPolicy | None = None,
        timeout_seconds: float | None = None,
        spoken: bool = False,
        is_private: bool = False,
    ) -> AsyncIterator[ConversationStreamEvent]:
        """Stream ordered response chunks and persist the completed assistant message."""
        validated_message = self._validate_user_message(user_message)
        active_preferences = preferences or self._preferences
        return self._stream_message_impl(
            conversation_id=conversation_id,
            user_message=validated_message,
            provider_id=provider_id,
            model_id=model_id,
            parameters=parameters,
            preferences=active_preferences,
            retry_policy=retry_policy,
            fallback_policy=fallback_policy,
            timeout_seconds=timeout_seconds,
            spoken=spoken,
            is_private=is_private,
        )

    async def _stream_message_impl(
        self,
        *,
        conversation_id: UUID,
        user_message: str,
        provider_id: str | None,
        model_id: str | None,
        parameters: GenerationParameters | None,
        preferences: ResponsePreferences,
        retry_policy: RetryPolicy | None,
        fallback_policy: FallbackPolicy | None,
        timeout_seconds: float | None,
        spoken: bool = False,
        is_private: bool = False,
    ) -> AsyncIterator[ConversationStreamEvent]:
        lock = self._get_lock(conversation_id)

        async with lock:
            conversation = await self._repository.get_conversation(conversation_id)
            history = await self._repository.get_messages(
                conversation_id,
                after_sequence=conversation.summary_through_sequence,
            )
            analysis = self._analyzer.analyze(
                user_message,
                history=history,
                summary=conversation.summary,
            )

            conversation = await self._maybe_auto_title(conversation, user_message)
            user_row = await self._repository.append_message(
                conversation_id,
                MessageRole.USER,
                user_message,
            )

            if (
                self._should_short_circuit_clarification(analysis, preferences)
                and analysis.clarification_question is not None
            ):
                assistant_row = await self._repository.append_message(
                    conversation_id,
                    MessageRole.ASSISTANT,
                    analysis.clarification_question,
                )
                refreshed = await self._repository.get_conversation(conversation_id)
                result = ConversationTurnResult(
                    conversation=refreshed,
                    user_message=user_row,
                    assistant_message=assistant_row,
                    analysis=analysis,
                    context=None,
                    clarification_requested=True,
                )
                yield ConversationStreamEvent(
                    conversation_id=conversation_id,
                    index=0,
                    delta=analysis.clarification_question,
                    is_final=True,
                    clarification_requested=True,
                    turn_result=result,
                )
                return

            resolved_provider_id, resolved_model_id = self._resolve_target_model(
                provider_id,
                model_id,
            )
            context = await self._build_context_async(
                conversation=conversation,
                history=history,
                analysis=analysis,
                preferences=preferences,
                current_user_message=user_message,
                model_id=resolved_model_id,
                spoken=spoken,
                is_private=is_private,
            )
            effective_parameters = parameters or GenerationParameters()
            if spoken and effective_parameters.think is None:
                effective_parameters = effective_parameters.model_copy(update={"think": False})
            request = GenerationRequest(
                model_id=resolved_model_id,
                messages=context.messages,
                parameters=effective_parameters,
            )

            deltas: list[str] = []
            final_provider_id: str = resolved_provider_id or ""
            final_model_id: str = resolved_model_id
            finish_reason: str | None = None
            usage: TokenUsage | None = None
            last_index = 0
            final_delta = ""
            saw_final = False

            stream_iter = self._ai_manager.stream(
                request,
                provider_id=resolved_provider_id,
                retry_policy=retry_policy,
                fallback_policy=fallback_policy,
                timeout_seconds=timeout_seconds,
            )
            try:
                async for chunk in stream_iter:
                    final_provider_id = chunk.provider_id
                    final_model_id = chunk.model_id
                    last_index = chunk.index
                    deltas.append(chunk.delta)

                    if chunk.is_final:
                        saw_final = True
                        finish_reason = chunk.finish_reason
                        usage = chunk.usage
                        final_delta = chunk.delta
                        break

                    yield ConversationStreamEvent(
                        conversation_id=conversation_id,
                        index=chunk.index,
                        delta=chunk.delta,
                        is_final=False,
                    )
            finally:
                aclose = getattr(stream_iter, "aclose", None)
                if callable(aclose):
                    await aclose()

            if not saw_final:
                raise ProviderResponseError("AI provider stream ended before signaling completion.")

            full_content = "".join(deltas)
            if not full_content.strip():
                raise ProviderResponseError("AI provider returned an empty streamed response.")

            assistant_row = await self._repository.append_message(
                conversation_id,
                MessageRole.ASSISTANT,
                full_content,
                provider_id=final_provider_id or None,
                model_id=final_model_id,
                usage=usage,
            )
            summary_result = await self._maybe_summarize(
                conversation_id,
                provider_id=final_provider_id or None,
                model_id=final_model_id,
                user_message=user_message,
                is_private=is_private,
            )
            refreshed = await self._repository.get_conversation(conversation_id)
            turn_result = ConversationTurnResult(
                conversation=refreshed,
                user_message=user_row,
                assistant_message=assistant_row,
                analysis=analysis,
                context=context,
                clarification_requested=False,
                summarization=summary_result,
                provider_id=final_provider_id or None,
                model_id=final_model_id,
                finish_reason=finish_reason,
                usage=usage,
            )
            yield ConversationStreamEvent(
                conversation_id=conversation_id,
                index=last_index,
                delta=final_delta,
                is_final=True,
                clarification_requested=False,
                turn_result=turn_result,
            )
