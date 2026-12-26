"""Regression and latency tests for Phase 1 fast-path tool execution."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aura.agent.engine import AgentEngine, AgentEngineConfig, AgentTaskStatus
from aura.agent.executor import ToolExecutor
from aura.agent.policy import PolicyConfig, PolicyEngine
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import GenerationRequest, GenerationResponse
from aura.ai.manager import AIProviderManager
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools.registry import ToolRegistry
from aura.tools.system_info import create_system_info_tools


class _CountingAIProvider:
    provider_id = "ollama"
    capabilities = ProviderCapabilities(text_generation=True, streaming=True)

    def __init__(self) -> None:
        self.generate_calls: list[GenerationRequest] = []

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls.append(request)
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content="LLM synthesized response.",
        )

    def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def generate_structured(self, request):
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def test_tool_registry_caches_specs_and_invalidates_on_change() -> None:
    registry = ToolRegistry()
    tools = create_system_info_tools()
    for tool in tools:
        registry.register(tool)

    first = registry.list_specs()
    second = registry.list_specs()
    assert first is second
    assert len(first) == len(tools)

    registry.unregister("get_battery_status")
    after_remove = registry.list_specs()
    assert after_remove is not first
    assert len(after_remove) == len(tools) - 1


@pytest.mark.asyncio
async def test_direct_tool_action_skips_llm_synthesis_when_fast_path_enabled() -> None:
    registry = ToolRegistry()
    for tool in create_system_info_tools():
        registry.register(tool)

    provider = _CountingAIProvider()
    ai_manager = AIProviderManager()
    ai_manager.register_provider(provider)
    ai_manager.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="gemma3:4b",
            capabilities=ProviderCapabilities(text_generation=True),
        )
    )
    ai_manager.select_model("ollama", "gemma3:4b")

    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig()),
        require_audit_for_protected=False,
    )
    engine = AgentEngine(
        executor=executor,
        ai_manager=ai_manager,
        config=AgentEngineConfig(
            use_llm_planner=False,
            use_llm_synthesis=True,
            fast_synthesis_for_direct_tools=True,
        ),
    )

    try:
        res = await engine.run("what is battery percentage")
        assert res.status is AgentTaskStatus.COMPLETED
        assert res.tool_calls_used == 1
        assert len(provider.generate_calls) == 0
        assert "battery" in res.final_response.lower()

        slow_engine = AgentEngine(
            executor=executor,
            ai_manager=ai_manager,
            config=AgentEngineConfig(
                use_llm_planner=False,
                use_llm_synthesis=True,
                fast_synthesis_for_direct_tools=False,
            ),
        )
        res_llm = await slow_engine.run("what is battery percentage")
        assert res_llm.status is AgentTaskStatus.COMPLETED
        assert len(provider.generate_calls) == 1
        assert res_llm.final_response == "LLM synthesized response."
    finally:
        await engine.stop()
        await ai_manager.close_all()


@pytest.mark.asyncio
async def test_application_direct_tool_executes_under_one_point_five_seconds(
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.phase1.speed"))
    await app.start()
    try:
        started = time.perf_counter()
        res = await app.agent_engine.run("what is battery percentage")
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert res.status is AgentTaskStatus.COMPLETED
        assert "battery" in res.final_response.lower()
        assert elapsed_ms < 1500.0
    finally:
        await app.shutdown()


def test_mainwindow_apply_connectivity_route_reuses_fresh_cached_probe() -> None:
    import os

    from PySide6.QtWidgets import QApplication

    from aura.ai.resilience import FallbackPolicy
    from aura.ui.main_window import MainWindow

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if QApplication.instance() is None:
        QApplication([])

    models = [
        SimpleNamespace(provider_id="openai_compatible", model_id="gpt-4o-mini"),
        SimpleNamespace(provider_id="ollama", model_id="gemma3:4b"),
    ]
    selected: list[tuple[str, str]] = []
    fake_ai = SimpleNamespace(
        list_models=lambda: models,
        selected_model=lambda: models[0],
        select_model=lambda pid, mid: selected.append((pid, mid)),
        _default_fallback_policy=FallbackPolicy(),
    )

    window = MainWindow.__new__(MainWindow)
    window._connectivity_mode = "auto"
    window._last_probed_online = True
    window._last_probed_monotonic = time.monotonic()

    with patch("aura.ai.connectivity_router.probe_internet") as probe_mock:
        decision = window._apply_connectivity_route(fake_ai)

    probe_mock.assert_not_called()
    assert decision is not None
    assert decision.is_online is True
    assert selected[-1] == ("openai_compatible", "gpt-4o-mini")
