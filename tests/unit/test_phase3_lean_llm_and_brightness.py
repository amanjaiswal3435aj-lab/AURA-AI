"""Regression tests for Phase 3 lean LLM planning, tight ReAct budgets, and fast brightness."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from aura.agent.engine import AgentEngine, AgentEngineConfig, _ReactNextAction
from aura.agent.executor import ToolExecutor
from aura.agent.planner import PlanningEngine, TaskInterpreter
from aura.agent.policy import PolicyConfig, PolicyEngine
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.manager import AIProviderManager
from aura.core.config import Settings
from aura.tools.base import FunctionTool
from aura.tools.contracts import StrictToolModel, ToolCategory, ToolMetadata, ToolRiskLevel
from aura.tools.os_controls import WindowsOSControlBackend
from aura.tools.registry import ToolRegistry


class _EchoIn(StrictToolModel):
    text: str = "ok"


class _EchoOut(StrictToolModel):
    echoed: str


async def _echo_handler(params: _EchoIn) -> _EchoOut:
    return _EchoOut(echoed=params.text)


class _CapturingStructuredProvider:
    provider_id = "ollama"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
    )

    def __init__(self, payload: object) -> None:
        self._payload = payload
        self.structured_requests: list[StructuredGenerationRequest] = []

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content="done",
        )

    def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        self.structured_requests.append(request)
        output = (
            self._payload
            if isinstance(self._payload, request.response_model)
            else request.response_model.model_validate(self._payload)
        )
        return StructuredGenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            output=output,
        )

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def _build_registry(count: int = 12) -> ToolRegistry:
    registry = ToolRegistry()
    for i in range(count):
        registry.register(
            FunctionTool(
                metadata=ToolMetadata(
                    name=f"sample_tool_{i}",
                    description=f"Sample utility tool number {i} for latency pruning tests.",
                    category=ToolCategory.SYSTEM,
                    risk_level=ToolRiskLevel.READ_ONLY,
                ),
                input_model=_EchoIn,
                output_model=_EchoOut,
                handler=_echo_handler,
            )
        )
    return registry


@pytest.mark.asyncio
async def test_phase3_llm_planner_prunes_to_top_five_and_caps_tokens() -> None:
    registry = _build_registry(12)
    provider = _CapturingStructuredProvider(
        {
            "steps": [
                {
                    "step_id": "step-1",
                    "description": "Run sample tool",
                    "kind": "tool_call",
                    "tool_name": "sample_tool_0",
                    "arguments": {"text": "hi"},
                    "depends_on": [],
                },
                {
                    "step_id": "step-2",
                    "description": "Report result",
                    "kind": "synthesize",
                    "tool_name": None,
                    "arguments": {},
                    "depends_on": ["step-1"],
                },
            ]
        }
    )
    ai = AIProviderManager()
    ai.register_provider(provider)
    ai.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="gemma3:4b",
            capabilities=ProviderCapabilities(text_generation=True, structured_output=True),
        )
    )
    ai.select_model("ollama", "gemma3:4b")

    try:
        planner = PlanningEngine(registry, ai_manager=ai)
        goal = TaskInterpreter().interpret(
            "Run sample tool zero",
            available_tools=registry.list_specs(),
        )
        plan = await planner.create_plan(goal, use_llm=True)
        assert plan.steps[0].tool_name == "sample_tool_0"
        assert len(provider.structured_requests) == 1
        req = provider.structured_requests[0]
        assert req.parameters.max_tokens == 320
        user_content = req.messages[-1].content
        tools_json_str = user_content.split("Available tools:\n", 1)[1]
        sent_tools = json.loads(tools_json_str)
        assert len(sent_tools) == 5
    finally:
        await ai.close_all()


@pytest.mark.asyncio
async def test_phase3_react_defaults_are_lean_and_cap_step_tokens() -> None:
    default_cfg = Settings(_env_file=None).to_agent_engine_config()
    assert default_cfg.react_max_tool_catalog == 12

    registry = _build_registry(15)
    provider = _CapturingStructuredProvider(
        _ReactNextAction(
            decision="finish",
            thought="Done immediately.",
            final_response="Completed.",
        )
    )
    ai = AIProviderManager()
    ai.register_provider(provider)
    ai.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="gemma3:4b",
            capabilities=ProviderCapabilities(text_generation=True, structured_output=True),
        )
    )
    ai.select_model("ollama", "gemma3:4b")

    engine = AgentEngine(
        executor=ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            require_audit_for_protected=False,
        ),
        ai_manager=ai,
        config=AgentEngineConfig(use_react_loop=True, use_llm_synthesis=False),
    )
    try:
        await engine.run("Handle an open-ended request")
        assert len(provider.structured_requests) == 1
        req = provider.structured_requests[0]
        assert req.parameters.max_tokens == 256
        catalog_lines = [
            ln for ln in req.messages[-1].content.splitlines() if ln.startswith("- sample_tool_")
        ]
        assert len(catalog_lines) == 12
    finally:
        await engine.stop()
        await ai.close_all()


def test_phase3_brightness_uses_com_fast_path_and_falls_back_to_powershell() -> None:
    backend = WindowsOSControlBackend()

    with (
        patch.object(backend, "_get_brightness_com", return_value=42),
        patch("aura.tools.os_controls.subprocess.run") as sub_mock,
    ):
        assert backend.get_brightness() == 42
        sub_mock.assert_not_called()

    with (
        patch.object(backend, "_set_brightness_com", return_value=75),
        patch("aura.tools.os_controls.subprocess.run") as sub_mock,
    ):
        assert backend.set_brightness(75) == 75
        sub_mock.assert_not_called()

    class _FakeCompleted:
        returncode = 0
        stdout = "55\n"
        stderr = ""

    with (
        patch.object(backend, "_get_brightness_com", return_value=None),
        patch("aura.tools.os_controls.subprocess.run", return_value=_FakeCompleted()) as sub_mock,
    ):
        assert backend.get_brightness() == 55
        sub_mock.assert_called_once()
