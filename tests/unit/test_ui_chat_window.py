"""Headless PySide6 tests for MainWindow, Sidebar, Streaming Chat, Attachments, and Agent mode."""

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
import pytest
from PySide6.QtWidgets import QApplication

from aura.agent import AgentExecutionResult, AgentTaskStatus
from aura.ai import (
    GenerationRequest,
    GenerationResponse,
    ModelMetadata,
    ProviderCapabilities,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    TokenUsage,
)
from aura.ai.providers.ollama import OllamaProvider, OllamaProviderConfig
from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow, ThemeMode


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _pump_until(
    qt_app: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 5.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qt_app.processEvents()
    return predicate()


class _SlowStreamProvider:
    """Fake AI provider for testing live streaming and cancellation cleanly."""

    provider_id = "fake"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=False,
    )

    def __init__(self, *, block_after_first: bool = False) -> None:
        self.block_after_first = block_after_first
        self.stream_requests: list[GenerationRequest] = []

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return (
            ModelMetadata(
                provider_id="fake",
                model_id="qwen2.5:3b",
                capabilities=self.capabilities,
            ),
        )

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content="Summary ok",
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        self.stream_requests.append(request)

        async def _iter() -> AsyncIterator[StreamingChunk]:
            yield StreamingChunk(
                provider_id="fake",
                model_id=request.model_id,
                index=0,
                delta="Hello ",
            )
            if self.block_after_first:
                await asyncio.sleep(30.0)
            yield StreamingChunk(
                provider_id="fake",
                model_id=request.model_id,
                index=1,
                delta="from AURA!",
                is_final=True,
                finish_reason="stop",
                usage=TokenUsage(input_tokens=5, output_tokens=3, total_tokens=8),
            )

        return _iter()

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def _make_app_with_fake_provider(
    tmp_path: Path,
    *,
    block_after_first: bool = False,
) -> tuple[Application, _SlowStreamProvider]:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        conversation_auto_summarize=False,
    )
    app = Application(settings, logging.getLogger("test.aura.ui.chat"))
    provider = _SlowStreamProvider(block_after_first=block_after_first)
    app.ai_manager.register_provider(provider)
    app.ai_manager.register_model(
        ModelMetadata(
            provider_id="fake",
            model_id="qwen2.5:3b",
            capabilities=provider.capabilities,
        )
    )
    app.ai_manager.select_model("fake", "qwen2.5:3b")
    return app, provider


def test_main_window_streams_chat_handles_attachments_and_persists_sidebar(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app, provider = _make_app_with_fake_provider(tmp_path)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    note_file = tmp_path / "notes.md"
    note_file.write_text("Generators yield items lazily.", encoding="utf-8")
    bad_bin = tmp_path / "bin.dat"
    bad_bin.write_bytes(b"\x00\x01binary")

    window = MainWindow(bridge)
    try:
        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)
        assert window.model_bar.selected_model_key == ("fake", "qwen2.5:3b")

        # Valid UTF-8 attachment accepted; binary file rejected cleanly.
        assert window.chat_workspace.add_attachment(note_file) is True
        assert window.chat_workspace.add_attachment(bad_bin) is False
        assert window.chat_workspace.attached_paths == (note_file.resolve(),)

        window.chat_workspace.set_input_text("Explain this note")
        window.chat_workspace._on_send_clicked()

        assert _pump_until(
            qt_app,
            lambda: (
                not window.chat_workspace.is_busy
                and "Hello from AURA!" in window.chat_workspace.transcript_plain_text()
            ),
        )
        assert window.active_conversation_id is not None
        assert _pump_until(qt_app, lambda: window.sidebar.conversation_count == 1)
        assert len(provider.stream_requests) == 1
        assert "Generators yield items lazily." in (
            provider.stream_requests[0].messages[-1].content
        )

        # Theme toggle switches cleanly from dark to light.
        window._on_toggle_theme()
        assert window.theme_manager.mode is ThemeMode.LIGHT

        # Voice controls deliver transcript directly into the composer.
        window.chat_workspace.voice_controls.deliver_transcript("follow up question")
        assert window.chat_workspace._input.toPlainText() == "follow up question"
    finally:
        window.close()
        bridge.stop()


def test_main_window_cancels_streaming_response_without_freezing_ui(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app, _ = _make_app_with_fake_provider(tmp_path, block_after_first=True)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    window = MainWindow(bridge)
    try:
        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)

        window.send_chat_message("Stream slowly please")
        assert _pump_until(
            qt_app,
            lambda: "Hello " in window.chat_workspace.transcript_plain_text(),
        )
        assert window.cancel_active_task() is True
        assert _pump_until(
            qt_app,
            lambda: (
                not window.chat_workspace.is_busy
                and "[Generation cancelled]" in window.chat_workspace.transcript_plain_text()
            ),
        )
    finally:
        window.close()
        bridge.stop()


def test_main_window_runs_agent_mode_end_to_end_and_reports_sources(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    notes_dir = tmp_path / "approved_notes"
    notes_dir.mkdir()
    py_note = notes_dir / "python_concepts.md"
    py_note.write_text("Asyncio enables cooperative multitasking.", encoding="utf-8")

    async def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": "Key Python concept: asyncio (python_concepts.md)."
                    },
                    "done": True,
                    "done_reason": "stop",
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        ai_default_model="qwen2.5:3b",
        agent_approved_directories=(notes_dir,),
    )
    app = Application(settings, logging.getLogger("test.aura.ui.agent"))
    app.ai_manager._providers["ollama"] = OllamaProvider(
        OllamaProviderConfig(),
        transport=httpx.MockTransport(ollama_handler),
    )

    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    finished_results: list[AgentExecutionResult] = []
    window.agent_run_finished.connect(finished_results.append)

    try:
        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)

        window.chat_workspace.set_mode("agent")
        window.chat_workspace.set_input_text(
            "Find my Python notes and summarize the important concepts."
        )
        window.chat_workspace._on_send_clicked()

        assert _pump_until(qt_app, lambda: len(finished_results) == 1)
        result = finished_results[0]
        assert result.status is AgentTaskStatus.COMPLETED
        assert str(py_note.resolve()) in result.sources
        transcript = window.chat_workspace.transcript_plain_text()
        assert "Key Python concept: asyncio" in transcript
        assert "python_concepts.md" in transcript
    finally:
        window.close()
        bridge.stop()
