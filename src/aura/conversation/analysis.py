"""Deterministic turn analysis: intent, follow-up grounding, and ambiguity detection."""

import re
from collections.abc import Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from aura.ai.contracts import MessageRole
from aura.conversation.contracts import ConversationMessage


class TurnIntent(StrEnum):
    """Advisory classification of a user turn (never grants execution authority)."""

    GENERAL_CHAT = "general_chat"
    QUESTION_EXPLANATION = "question_explanation"
    CODING_ASSISTANCE = "coding_assistance"
    SUMMARIZATION_ANALYSIS = "summarization_analysis"
    PLANNING_PRODUCTIVITY = "planning_productivity"
    ACTION_REQUEST = "action_request"
    CLARIFICATION_REPLY = "clarification_reply"


class TurnAnalysis(BaseModel):
    """Immutable advisory metadata produced before generating a response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: TurnIntent
    is_follow_up: bool = False
    is_ambiguous: bool = False
    ambiguity_reason: str | None = None
    clarification_question: str | None = None
    context_note: str | None = None
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


_WORD_RE = re.compile(r"[a-zA-Z0-9_']+")

_DEICTIC_PRONOUNS = frozenset(
    {"it", "this", "that", "these", "those", "them", "they", "there", "here"}
)

_FOLLOW_UP_STARTERS = (
    "and ",
    "also ",
    "what about ",
    "how about ",
    "why",
    "how so",
    "can you expand",
    "tell me more",
    "more details",
    "elaborate",
    "continue",
    "go on",
    "next",
    "instead",
    "same for",
    "now ",
)

_DIRECT_ACTION_VERBS = frozenset(
    {
        "open",
        "close",
        "launch",
        "start",
        "stop",
        "delete",
        "remove",
        "move",
        "rename",
        "copy",
        "send",
        "email",
        "organize",
    }
)

_ACTION_VERBS = _DIRECT_ACTION_VERBS | frozenset(
    {"run", "execute", "fix", "update", "edit", "change", "check"}
)

_CODING_KEYWORDS = frozenset(
    {
        "python",
        "code",
        "function",
        "class",
        "bug",
        "error",
        "traceback",
        "exception",
        "pytest",
        "test",
        "refactor",
        "debug",
        "sql",
        "api",
        "git",
        "regex",
        "script",
        "async",
    }
)

_SUMMARY_KEYWORDS = frozenset(
    {"summarize", "summary", "tl;dr", "tldr", "recap", "compare", "analyze", "overview"}
)

_PLANNING_KEYWORDS = frozenset(
    {
        "plan",
        "schedule",
        "remind",
        "reminder",
        "roadmap",
        "todo",
        "checklist",
        "deadline",
        "milestone",
    }
)

_QUESTION_STARTERS = (
    "what ",
    "why ",
    "how ",
    "when ",
    "where ",
    "who ",
    "which ",
    "explain ",
    "define ",
    "describe ",
    "difference between ",
)

_GREETINGS = frozenset({"hi", "hello", "hey", "thanks", "thank you", "ok", "okay", "bye"})

_VAGUE_STANDALONE = frozenset(
    {
        "help",
        "fix it",
        "do it",
        "do that",
        "fix this",
        "check it",
        "check that",
        "open it",
        "delete it",
        "delete that",
        "send it",
        "send that",
        "run it",
        "update it",
        "change it",
    }
)


def _preview(text: str, max_chars: int = 120) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


class TurnAnalyzer:
    """Fast, deterministic analyzer for intent, follow-ups, and ambiguity."""

    def analyze(
        self,
        user_message: str,
        *,
        history: Sequence[ConversationMessage] = (),
        summary: str | None = None,
    ) -> TurnAnalysis:
        """Analyze one user turn against prior conversation context."""
        cleaned = user_message.strip()
        lowered = cleaned.lower()
        words = _WORD_RE.findall(lowered)
        word_set = set(words)
        has_context = bool(history) or bool(summary and summary.strip())

        last_assistant = next(
            (m for m in reversed(history) if m.role is MessageRole.ASSISTANT),
            None,
        )
        last_user = next(
            (m for m in reversed(history) if m.role is MessageRole.USER),
            None,
        )
        prior_asked_question = (
            last_assistant is not None and last_assistant.content.strip().endswith("?")
        )

        is_follow_up = self._detect_follow_up(
            lowered=lowered,
            words=words,
            word_set=word_set,
            has_context=has_context,
            prior_asked_question=prior_asked_question,
        )

        is_ambiguous, ambiguity_reason, clarification = self._detect_ambiguity(
            cleaned=cleaned,
            lowered=lowered,
            words=words,
            has_context=has_context,
            prior_asked_question=prior_asked_question,
        )

        intent = self._classify_intent(
            lowered=lowered,
            words=words,
            word_set=word_set,
            prior_asked_question=prior_asked_question,
            is_follow_up=is_follow_up,
        )

        context_note = self._build_context_note(
            intent=intent,
            is_follow_up=is_follow_up,
            last_user=last_user,
            last_assistant=last_assistant,
        )

        confidence = 0.85 if not is_ambiguous else 0.75
        return TurnAnalysis(
            intent=intent,
            is_follow_up=is_follow_up,
            is_ambiguous=is_ambiguous,
            ambiguity_reason=ambiguity_reason,
            clarification_question=clarification,
            context_note=context_note,
            confidence=confidence,
        )

    @staticmethod
    def _detect_follow_up(
        *,
        lowered: str,
        words: list[str],
        word_set: set[str],
        has_context: bool,
        prior_asked_question: bool,
    ) -> bool:
        if not has_context or lowered in _GREETINGS:
            return False
        if prior_asked_question:
            return True
        if any(lowered.startswith(prefix) for prefix in _FOLLOW_UP_STARTERS):
            return True
        if len(words) <= 12 and bool(word_set & _DEICTIC_PRONOUNS):
            return True
        return len(words) <= 3 and lowered.endswith("?")

    @staticmethod
    def _detect_ambiguity(
        *,
        cleaned: str,
        lowered: str,
        words: list[str],
        has_context: bool,
        prior_asked_question: bool,
    ) -> tuple[bool, str | None, str | None]:
        normalized = lowered.rstrip("?!.")
        if normalized in _GREETINGS:
            return False, None, None

        if prior_asked_question and cleaned:
            return False, None, None

        if not has_context:
            if normalized in _VAGUE_STANDALONE:
                return (
                    True,
                    "Missing target or context for standalone request.",
                    "Could you share which file, error, or task you are referring to?",
                )
            if words and len(words) <= 4 and words[-1] in _DEICTIC_PRONOUNS:
                return (
                    True,
                    "Request references an unspecified item with no prior conversation context.",
                    "Could you specify what you are referring to and share the relevant details?",
                )

        if len(words) == 1 and words[0] in _ACTION_VERBS and not has_context:
            verb = words[0]
            return (
                True,
                f"Action verb '{verb}' has no specified target.",
                f"What would you like me to {verb}?",
            )

        if normalized == "help":
            return (
                True,
                "Request is too broad without a topic or goal.",
                "What would you like help with (for example, coding, notes, or planning)?",
            )

        return False, None, None

    @staticmethod
    def _classify_intent(
        *,
        lowered: str,
        words: list[str],
        word_set: set[str],
        prior_asked_question: bool,
        is_follow_up: bool,
    ) -> TurnIntent:
        if prior_asked_question and is_follow_up and len(words) <= 15:
            return TurnIntent.CLARIFICATION_REPLY
        if words and words[0] in _DIRECT_ACTION_VERBS:
            return TurnIntent.ACTION_REQUEST
        if word_set & _CODING_KEYWORDS or "```" in lowered:
            return TurnIntent.CODING_ASSISTANCE
        if word_set & _SUMMARY_KEYWORDS:
            return TurnIntent.SUMMARIZATION_ANALYSIS
        if word_set & _PLANNING_KEYWORDS:
            return TurnIntent.PLANNING_PRODUCTIVITY
        if words and words[0] in _ACTION_VERBS:
            return TurnIntent.ACTION_REQUEST
        if lowered.endswith("?") or any(lowered.startswith(p) for p in _QUESTION_STARTERS):
            return TurnIntent.QUESTION_EXPLANATION
        return TurnIntent.GENERAL_CHAT

    @staticmethod
    def _build_context_note(
        *,
        intent: TurnIntent,
        is_follow_up: bool,
        last_user: ConversationMessage | None,
        last_assistant: ConversationMessage | None,
    ) -> str | None:
        if not is_follow_up:
            return None

        parts = [
            f"Turn analysis (advisory): classified as '{intent.value}' follow-up "
            "continuing the active thread."
        ]
        if last_user is not None:
            parts.append(f"Previous user turn: {_preview(last_user.content)}")
        if last_assistant is not None:
            parts.append(f"Previous assistant turn: {_preview(last_assistant.content)}")
        return " ".join(parts)
