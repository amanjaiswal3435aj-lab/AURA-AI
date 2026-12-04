"""Unit tests for response preferences, intent classification, follow-ups, and ambiguity."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from aura.ai.contracts import MessageRole
from aura.conversation import (
    ConversationMessage,
    ResponseFormat,
    ResponsePreferences,
    ResponseTone,
    ResponseVerbosity,
    TurnAnalyzer,
    TurnIntent,
)


def _msg(sequence: int, role: MessageRole, content: str) -> ConversationMessage:
    return ConversationMessage(
        message_id=uuid4(),
        conversation_id=uuid4(),
        sequence=sequence,
        role=role,
        content=content,
        created_at=datetime.now(UTC),
    )


def test_response_preferences_compile_to_deterministic_system_instructions() -> None:
    prefs = ResponsePreferences(
        verbosity=ResponseVerbosity.CONCISE,
        tone=ResponseTone.TECHNICAL,
        output_format=ResponseFormat.STEP_BY_STEP,
        language="English",
        include_code_examples=True,
        custom_instructions="Prefer Python 3.14 type syntax.",
    )

    compiled = prefs.to_system_instructions()
    assert "Respond in English." in compiled
    assert "brief and to the point" in compiled
    assert "precise technical terminology" in compiled
    assert "numbered steps" in compiled
    assert "runnable code examples" in compiled
    assert "Prefer Python 3.14 type syntax." in compiled

    with pytest.raises(ValidationError):
        ResponsePreferences(custom_instructions="   ")


def test_turn_analyzer_classifies_core_intents_without_false_ambiguity() -> None:
    analyzer = TurnAnalyzer()

    coding = analyzer.analyze("Debug this Python asyncio timeout error.")
    assert coding.intent is TurnIntent.CODING_ASSISTANCE
    assert not coding.is_ambiguous
    assert not coding.is_follow_up

    summary = analyzer.analyze("Summarize my Binary Search Tree notes.")
    assert summary.intent is TurnIntent.SUMMARIZATION_ANALYSIS
    assert not summary.is_ambiguous

    planning = analyzer.analyze("Prepare my study schedule for tomorrow.")
    assert planning.intent is TurnIntent.PLANNING_PRODUCTIVITY
    assert not planning.is_ambiguous

    action = analyzer.analyze("Open Visual Studio Code.")
    assert action.intent is TurnIntent.ACTION_REQUEST
    assert not action.is_ambiguous

    question = analyzer.analyze("What is Lagrange's method for PDEs?")
    assert question.intent is TurnIntent.QUESTION_EXPLANATION
    assert not question.is_ambiguous

    greeting = analyzer.analyze("Hello")
    assert greeting.intent is TurnIntent.GENERAL_CHAT
    assert not greeting.is_ambiguous


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix it",
        "Delete that",
        "Explain this",
        "open",
        "help",
    ],
)
def test_turn_analyzer_flags_ungrounded_ambiguous_requests(prompt: str) -> None:
    analyzer = TurnAnalyzer()

    analysis = analyzer.analyze(prompt)
    assert analysis.is_ambiguous is True
    assert analysis.ambiguity_reason is not None
    assert analysis.clarification_question is not None
    assert analysis.clarification_question.endswith("?")


def test_turn_analyzer_grounds_follow_ups_when_history_exists() -> None:
    analyzer = TurnAnalyzer()
    history = [
        _msg(1, MessageRole.USER, "Explain SQLite WAL mode."),
        _msg(2, MessageRole.ASSISTANT, "WAL mode allows concurrent readers with one writer."),
    ]

    follow_up = analyzer.analyze("Why is that faster?", history=history)
    assert follow_up.is_follow_up is True
    assert follow_up.is_ambiguous is False
    assert follow_up.context_note is not None
    assert "SQLite WAL mode" in follow_up.context_note
    assert "concurrent readers" in follow_up.context_note


def test_turn_analyzer_recognizes_clarification_reply_after_assistant_question() -> None:
    analyzer = TurnAnalyzer()
    history = [
        _msg(1, MessageRole.USER, "Fix it"),
        _msg(2, MessageRole.ASSISTANT, "Which file or error are you referring to?"),
    ]

    reply = analyzer.analyze("The timeout in provider.py", history=history)
    assert reply.is_follow_up is True
    assert reply.is_ambiguous is False
    assert reply.intent is TurnIntent.CLARIFICATION_REPLY
