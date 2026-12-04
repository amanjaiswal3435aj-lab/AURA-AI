"""Conversation domain contracts, context management, analysis, preferences, and engine."""

from aura.conversation.analysis import TurnAnalysis, TurnAnalyzer, TurnIntent
from aura.conversation.context import (
    ContextWindowBuilder,
    ContextWindowConfig,
    ContextWindowResult,
    default_token_estimator,
    estimate_message_tokens,
)
from aura.conversation.contracts import (
    ConversationMessage,
    ConversationRecord,
    ConversationSearchHit,
    ConversationStatus,
)
from aura.conversation.engine import (
    ConversationEngine,
    ConversationEngineConfig,
    ConversationStreamEvent,
    ConversationTurnResult,
)
from aura.conversation.exceptions import (
    ConversationError,
    ConversationNotFoundError,
    InvalidConversationDataError,
)
from aura.conversation.preferences import (
    ResponseFormat,
    ResponsePreferences,
    ResponseTone,
    ResponseVerbosity,
)
from aura.conversation.summarizer import (
    ConversationSummarizer,
    SummarizationConfig,
    SummaryUpdateResult,
)

__all__ = [
    "ContextWindowBuilder",
    "ContextWindowConfig",
    "ContextWindowResult",
    "ConversationEngine",
    "ConversationEngineConfig",
    "ConversationError",
    "ConversationMessage",
    "ConversationNotFoundError",
    "ConversationRecord",
    "ConversationSearchHit",
    "ConversationStatus",
    "ConversationStreamEvent",
    "ConversationSummarizer",
    "ConversationTurnResult",
    "InvalidConversationDataError",
    "ResponseFormat",
    "ResponsePreferences",
    "ResponseTone",
    "ResponseVerbosity",
    "SummarizationConfig",
    "SummaryUpdateResult",
    "TurnAnalysis",
    "TurnAnalyzer",
    "TurnIntent",
    "default_token_estimator",
    "estimate_message_tokens",
]
