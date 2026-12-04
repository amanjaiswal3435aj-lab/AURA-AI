"""Integration tests for Phase 4 storage and ConversationEngine wired into Application."""

import json
import logging
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from aura.ai.providers.ollama import OllamaProvider, OllamaProviderConfig
from aura.conversation import ConversationEngine
from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState
from aura.storage import ConversationRepository, DatabaseManager


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path, **overrides)


@pytest.mark.parametrize(
    "filename",
    [
        "",
        "   ",
        "..",
        "../aura.db",
        "sub/aura.db",
        r"sub\aura.db",
    ],
)
def test_settings_rejects_unsafe_database_filenames(tmp_path: Path, filename: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(tmp_path, database_filename=filename)


def test_settings_builds_database_and_conversation_configs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AURA_DATABASE_FILENAME", "custom.db")
    monkeypatch.setenv("AURA_CONVERSATION_MAX_CONTEXT_TOKENS", "1024")
    monkeypatch.setenv("AURA_CONVERSATION_RESERVE_OUTPUT_TOKENS", "128")
    monkeypatch.setenv("AURA_CONVERSATION_AUTO_SUMMARIZE", "false")

    settings = _make_settings(tmp_path)

    assert settings.to_database_config().db_path == (tmp_path / "custom.db").resolve()
    engine_cfg = settings.to_conversation_engine_config()
    assert engine_cfg.context_window.max_context_tokens == 1024
    assert engine_cfg.context_window.reserve_output_tokens == 128
    assert engine_cfg.auto_summarize is False


@pytest.mark.asyncio
async def test_application_wires_phase4_services_and_persists_across_restarts(
    tmp_path: Path,
) -> None:
    async def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream") is True:
                ndjson = "\n".join(
                    [
                        json.dumps({"message": {"content": "Streamed"}, "done": False}),
                        json.dumps(
                            {
                                "message": {"content": " reply."},
                                "done": True,
                                "done_reason": "stop",
                                "prompt_eval_count": 8,
                                "eval_count": 3,
                            }
                        ),
                    ]
                ).encode("utf-8")
                return httpx.Response(200, content=ndjson)
            return httpx.Response(
                200,
                json={
                    "message": {"content": "SQLite persists messages locally."},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 7,
                    "eval_count": 5,
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    settings = _make_settings(
        tmp_path,
        ai_default_model="qwen2.5:3b",
        conversation_auto_summarize=False,
    )
    logger = logging.getLogger("test.aura.phase4.application")
    app1 = Application(settings, logger)

    assert DatabaseManager in app1.registered_service_keys
    assert ConversationRepository in app1.registered_service_keys
    assert ConversationEngine in app1.registered_service_keys
    assert app1.resolve_service(ConversationEngine) is app1.conversation_engine

    names = app1._lifecycle.component_names
    assert names.index("session_manager") < names.index("database_manager")
    assert names.index("database_manager") < names.index("ai_provider_manager")
    assert names.index("ai_provider_manager") < names.index("conversation_engine")
    assert names.index("conversation_engine") < names.index("task_manager")

    # Inject mock local Ollama transport without changing manager registrations.
    app1.ai_manager._providers["ollama"] = OllamaProvider(
        OllamaProviderConfig(),
        transport=httpx.MockTransport(ollama_handler),
    )

    await app1.start()
    assert app1.state is LifecycleState.RUNNING
    assert app1.database_manager.is_started
    assert not app1.ai_manager.is_initialized("ollama")

    session = await app1.session_manager.create_session()
    conv = await app1.conversation_engine.create_conversation(session_id=session.session_id)

    turn1 = await app1.conversation_engine.send_message(
        conv.conversation_id,
        "How does AURA persist chat history?",
    )
    assert turn1.assistant_message.content == "SQLite persists messages locally."

    stream_events = [
        ev
        async for ev in app1.conversation_engine.stream_message(
            conv.conversation_id,
            "And does streaming work too?",
        )
    ]
    assert "".join(e.delta for e in stream_events) == "Streamed reply."
    assert stream_events[-1].is_final is True

    await app1.shutdown()
    assert app1.state is LifecycleState.STOPPED
    assert app1.database_manager.is_stopped

    # Restart a fresh Application instance and verify history survives on disk.
    app2 = Application(settings, logger)
    await app2.start()
    try:
        reloaded = await app2.conversation_engine.get_conversation(conv.conversation_id)
        assert reloaded.session_id == session.session_id
        assert reloaded.message_count == 4

        history = await app2.conversation_engine.get_history(conv.conversation_id)
        assert [m.sequence for m in history] == [1, 2, 3, 4]
        assert history[3].content == "Streamed reply."

        hits = await app2.conversation_engine.search_conversations("SQLite persists")
        assert len(hits) == 1
        assert hits[0].conversation_id == conv.conversation_id
    finally:
        await app2.shutdown()
