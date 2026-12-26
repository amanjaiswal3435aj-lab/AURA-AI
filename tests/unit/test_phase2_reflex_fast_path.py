"""Regression and speed tests for Phase 2 reflex-first zero-LLM tool dispatch."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from aura.agent.engine import AgentEngine, AgentEngineConfig, AgentTaskStatus
from aura.agent.executor import ToolExecutor
from aura.agent.planner import PlanningEngine, TaskInterpreter, _is_deterministic_fast_path
from aura.agent.policy import PolicyConfig, PolicyEngine
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.manager import AIProviderManager
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools.registry import ToolRegistry
from aura.tools.system_info import create_system_info_tools


class _FailIfCalledAIProvider:
    """AI provider stub that fails the test if any LLM call is attempted on reflex paths."""

    provider_id = "ollama"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
    )

    def __init__(self) -> None:
        self.generate_calls = 0
        self.structured_calls = 0

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls += 1
        raise AssertionError("LLM generate() must not be called on deterministic reflex path.")

    def stream(self, request: GenerationRequest):
        raise AssertionError("LLM stream() must not be called on deterministic reflex path.")

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        self.structured_calls += 1
        raise AssertionError(
            "LLM generate_structured() must not be called on deterministic reflex path."
        )

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_phase2_reflex_extractors_build_exact_plans(tmp_path: Path) -> None:
    cases: tuple[tuple[str, str, dict[str, object]], ...] = (
        ("set volume to 45%", "set_system_volume", {"volume_percent": 45}),
        ("mute audio", "set_system_volume", {"muted": True}),
        ("unmute volume", "set_system_volume", {"muted": False}),
        ("what is current volume", "get_system_volume", {}),
        ("set brightness to 70%", "set_screen_brightness", {"brightness_percent": 70}),
        ("check screen brightness", "get_screen_brightness", {}),
        ("turn on night light", "set_night_light", {"enabled": True}),
        ("turn off night light", "set_night_light", {"enabled": False}),
        ("is night light on", "get_night_light_status", {}),
        ("pause music", "control_media_playback", {"action": "play_pause"}),
        ("next song", "control_media_playback", {"action": "next_track"}),
        ("previous track", "control_media_playback", {"action": "previous_track"}),
        ("volume up", "control_media_playback", {"action": "volume_up"}),
        ("list power plans", "list_power_plans", {}),
        ("switch power plan to high performance", "set_power_plan", {"plan": "High Performance"}),
        ("lock screen", "system_power_action", {"action": "lock"}),
        ("turn off bluetooth", "set_wireless_radio", {"radio": "bluetooth", "enabled": False}),
        ("check bluetooth status", "list_wireless_status", {}),
        ("list audio devices", "list_audio_devices", {"direction": "all"}),
        ("show microphones", "list_audio_devices", {"direction": "input"}),
        ("check frozen apps", "find_unresponsive_processes", {}),
        ("git status", "git_inspect_repo", {"diff_mode": "stat"}),
        ("git diff", "git_inspect_repo", {"diff_mode": "full"}),
        ("open notepad", "launch_application", {"app_name": "notepad.exe"}),
        ("launch vs code", "launch_application", {"app_name": "code.exe"}),
    )

    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.phase2.reflex"))
    await app.start()
    try:
        specs = app.tool_registry.list_specs()
        interpreter = TaskInterpreter()
        planner = PlanningEngine(app.tool_registry)
        for prompt, expected_tool, expected_args in cases:
            goal = interpreter.interpret(prompt, available_tools=specs)
            assert goal.requested_tool_name == expected_tool, f"Prompt failed: {prompt!r}"
            assert _is_deterministic_fast_path(goal, specs) is True, f"Not fast-path: {prompt!r}"
            plan = await planner.create_plan(goal, use_llm=False, specs=specs)
            assert plan.steps[0].tool_name == expected_tool
            assert plan.steps[0].arguments == expected_args
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_phase2_reflex_bypasses_react_and_llm_planner_with_zero_llm_calls() -> None:
    registry = ToolRegistry()
    for tool in create_system_info_tools():
        registry.register(tool)

    provider = _FailIfCalledAIProvider()
    ai_manager = AIProviderManager()
    ai_manager.register_provider(provider)
    ai_manager.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="gemma3:4b",
            capabilities=ProviderCapabilities(
                text_generation=True,
                streaming=True,
                structured_output=True,
            ),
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
            use_llm_planner=True,
            use_llm_synthesis=True,
            use_react_loop=True,
            fast_synthesis_for_direct_tools=True,
        ),
    )

    try:
        started = time.perf_counter()
        res = await engine.run("what is battery percentage")
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert res.status is AgentTaskStatus.COMPLETED
        assert res.tool_calls_used == 1
        assert provider.generate_calls == 0
        assert provider.structured_calls == 0
        assert "battery" in res.final_response.lower()
        assert elapsed_ms < 1000.0
    finally:
        await engine.stop()
        await ai_manager.close_all()


@pytest.mark.asyncio
async def test_phase2_reminders_direct_formatter_returns_clean_message(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.phase2.reminders"))
    await app.start()
    try:
        res = await app.agent_engine.run("list my reminders")
        assert res.status is AgentTaskStatus.COMPLETED
        assert "task outcome for:" not in res.final_response.lower()
        assert "reminder" in res.final_response.lower() or "task" in res.final_response.lower()
    finally:
        await app.shutdown()
