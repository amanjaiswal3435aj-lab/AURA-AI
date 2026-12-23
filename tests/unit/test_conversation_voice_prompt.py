"""Unit tests for spoken AURA_MULTILINGUAL_VOICE_PROMPT routing in ConversationEngine."""

from __future__ import annotations

import asyncio
import inspect
import os
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from PySide6.QtWidgets import QApplication

from aura.conversation.context import ContextWindowBuilder
from aura.conversation.engine import ConversationEngine, ConversationEngineConfig
from aura.conversation.preferences import ResponseFormat, ResponsePreferences, ResponseVerbosity
from aura.ui.main_window import MainWindow
from aura.voice.sanitizer import AURA_MULTILINGUAL_VOICE_PROMPT


def _make_engine() -> ConversationEngine:
    return ConversationEngine(
        repository=None,  # type: ignore[arg-type]
        ai_manager=None,  # type: ignore[arg-type]
        config=ConversationEngineConfig(),
        context_builder=ContextWindowBuilder(),
    )


def test_preferences_default_and_spoken_modes_avoid_conflicts() -> None:
    prefs = ResponsePreferences(
        verbosity=ResponseVerbosity.DETAILED,
        output_format=ResponseFormat.MARKDOWN,
        include_code_examples=True,
        custom_instructions="Keep answers grounded.",
    )

    text_instructions = prefs.to_system_instructions()
    assert "Respond in English." in text_instructions
    assert "Use clean Markdown formatting" in text_instructions
    assert "Include runnable code examples" in text_instructions

    spoken_instructions = prefs.to_system_instructions(spoken=True)
    assert "Respond in English." not in spoken_instructions
    assert "Use clean Markdown formatting" not in spoken_instructions
    assert "Include runnable code examples" not in spoken_instructions
    assert "Provide thorough explanations" not in spoken_instructions
    assert "Keep answers grounded." in spoken_instructions

    hindi_prefs = ResponsePreferences(language="Hindi")
    assert "Language override: Respond in Hindi." in hindi_prefs.to_system_instructions(spoken=True)


def test_engine_build_context_injects_voice_prompt_only_when_spoken() -> None:
    engine = _make_engine()
    conv = SimpleNamespace(summary=None, summary_through_sequence=0)
    analysis = SimpleNamespace(context_note="User is asking a quick follow-up.")
    prefs = ResponsePreferences(include_code_examples=True)

    text_ctx = engine._build_context(
        conversation=conv,  # type: ignore[arg-type]
        history=(),
        analysis=analysis,  # type: ignore[arg-type]
        preferences=prefs,
        current_user_message="Show me a Python list comprehension.",
        spoken=False,
    )
    text_sys = text_ctx.messages[0].content
    assert AURA_MULTILINGUAL_VOICE_PROMPT not in text_sys
    assert "Respond in English." in text_sys
    assert "Use clean Markdown formatting" in text_sys
    assert "User is asking a quick follow-up." in text_sys

    spoken_ctx = engine._build_context(
        conversation=conv,  # type: ignore[arg-type]
        history=(),
        analysis=analysis,  # type: ignore[arg-type]
        preferences=prefs,
        current_user_message="Bhai Python list comprehension samjha de.",
        spoken=True,
    )
    spoken_sys = spoken_ctx.messages[0].content
    assert AURA_MULTILINGUAL_VOICE_PROMPT in spoken_sys
    assert "Respond in English." not in spoken_sys
    assert "Use clean Markdown formatting" not in spoken_sys
    assert "Include runnable code examples" not in spoken_sys
    assert "User is asking a quick follow-up." in spoken_sys


def test_engine_message_apis_expose_spoken_kwarg() -> None:
    for method in (ConversationEngine.send_message, ConversationEngine.stream_message):
        sig = inspect.signature(method)
        assert "spoken" in sig.parameters
        assert sig.parameters["spoken"].kind is inspect.Parameter.KEYWORD_ONLY
        assert sig.parameters["spoken"].default is False


def _get_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_mainwindow_send_chat_message_forwards_spoken_flag() -> None:
    _get_qapp()
    captured_tasks: list[Any] = []
    stream_calls: list[tuple[UUID, str, bool]] = []
    conv_id = uuid4()
    tts_state = {"enabled": False}

    class _FakeEngine:
        async def create_conversation(self, *, session_id: UUID | None = None) -> Any:
            return SimpleNamespace(conversation_id=conv_id, title="Test")

        async def get_conversation(self, cid: UUID) -> Any:
            return SimpleNamespace(conversation_id=cid, title="Test")

        async def stream_message(
            self,
            cid: UUID,
            message: str,
            *,
            spoken: bool = False,
            is_private: bool = False,
        ) -> Any:
            stream_calls.append((cid, message, spoken))
            if False:
                yield None

    def _capture_task(*args: Any, **kwargs: Any) -> Any:
        captured_tasks.append(args[0])
        return SimpleNamespace()

    window = MainWindow.__new__(MainWindow)
    window._active_conversation_id = conv_id
    window._active_session_id = uuid4()
    window.statusBar = lambda: SimpleNamespace(showMessage=lambda _msg: None)
    window._chat_workspace = SimpleNamespace(
        voice_controls=SimpleNamespace(
            is_tts_enabled=lambda: tts_state["enabled"],
            speak_if_enabled=lambda _text: False,
        ),
        set_busy=lambda _busy: None,
        append_message=lambda _role, _text: None,
        begin_assistant_stream=lambda _role: None,
        append_stream_delta=lambda _delta: None,
        finish_assistant_stream=lambda _text: None,
        set_conversation_title=lambda _title: None,
    )
    window._bridge = SimpleNamespace(
        application=SimpleNamespace(conversation_engine=_FakeEngine()),
        submit=_capture_task,
    )

    # Muted: forwards spoken=False
    window.send_chat_message("Show a Python example")
    assert len(captured_tasks) == 1
    asyncio.run(captured_tasks.pop(0)(lambda _event: None))
    assert stream_calls[-1] == (conv_id, "Show a Python example", False)

    # TTS enabled: snapshots spoken=True before async turn starts
    tts_state["enabled"] = True
    window.send_chat_message("Bhai Python samjha de")
    tts_state["enabled"] = False
    assert len(captured_tasks) == 1
    asyncio.run(captured_tasks.pop(0)(lambda _event: None))
    assert stream_calls[-1] == (conv_id, "Bhai Python samjha de", True)
