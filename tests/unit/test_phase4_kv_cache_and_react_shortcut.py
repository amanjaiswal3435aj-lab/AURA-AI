"""Regression tests for Phase 4 KV-cache prefix stability and ReAct single-tool auto-finish."""

from __future__ import annotations

import pytest

from aura.agent.engine import AgentEngine, AgentEngineConfig, AgentTaskStatus, _ReactNextAction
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
from aura.prompting.context_builder import ContextBuilder
from aura.prompting.contracts import PromptFragment, ResponseMode
from aura.prompting.manager import SystemPromptManager
from aura.prompting.optimizer import PromptOptimizer
from aura.prompting.profiles import UserProfileManager
from aura.tools.base import FunctionTool
from aura.tools.contracts import StrictToolModel, ToolCategory, ToolMetadata, ToolRiskLevel
from aura.tools.registry import ToolRegistry


class _ActionIn(StrictToolModel):
    mode: str = "enable"


class _ActionOut(StrictToolModel):
    summary: str


async def _gaming_handler(params: _ActionIn) -> _ActionOut:
    return _ActionOut(summary=f"Gaming performance mode set to {params.mode}.")


async def _inspect_handler(params: _ActionIn) -> _ActionOut:
    return _ActionOut(summary=f"Observed elements for {params.mode}.")


class _SequencedStructuredProvider:
    provider_id = "ollama"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
    )

    def __init__(self, payloads: list[object]) -> None:
        self._payloads = list(payloads)
        self.structured_requests: list[StructuredGenerationRequest] = []
        self.generate_calls = 0

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls += 1
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content="Synthesized fallback.",
        )

    def stream(self, request: GenerationRequest):
        raise NotImplementedError

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        self.structured_requests.append(request)
        if not self._payloads:
            raise AssertionError("Unexpected extra LLM structured call.")
        raw = self._payloads.pop(0)
        output = (
            raw
            if isinstance(raw, request.response_model)
            else request.response_model.model_validate(raw)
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


def _make_ai(provider: _SequencedStructuredProvider) -> AIProviderManager:
    ai = AIProviderManager()
    ai.register_provider(provider)
    ai.register_model(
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
    ai.select_model("ollama", "gemma3:4b")
    return ai


def _make_tool(name: str, description: str, handler) -> FunctionTool[_ActionIn, _ActionOut]:
    return FunctionTool(
        metadata=ToolMetadata(
            name=name,
            description=description,
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
        ),
        input_model=_ActionIn,
        output_model=_ActionOut,
        handler=handler,
    )


@pytest.mark.asyncio
async def test_phase4_react_prompt_preserves_kv_prefix_and_sets_think_false() -> None:
    registry = ToolRegistry()
    registry.register(_make_tool("browser_inspect_page", "Inspect web page DOM.", _inspect_handler))
    registry.register(_make_tool("toggle_gaming_mode", "Toggle gaming mode.", _gaming_handler))

    provider = _SequencedStructuredProvider(
        [
            _ReactNextAction(
                decision="call_tool",
                thought="Inspect first.",
                tool_name="browser_inspect_page",
                arguments={"mode": "check"},
            ),
            _ReactNextAction(
                decision="call_tool",
                thought="Now toggle gaming mode.",
                tool_name="toggle_gaming_mode",
                arguments={"mode": "enable"},
            ),
            _ReactNextAction(
                decision="finish",
                thought="Both steps complete.",
                final_response="Inspected and enabled gaming mode.",
            ),
        ]
    )
    ai = _make_ai(provider)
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
        res = await engine.run("Inspect the dashboard and enable gaming mode")
        assert res.status is AgentTaskStatus.COMPLETED
        assert len(provider.structured_requests) == 3

        prompts = [r.messages[-1].content for r in provider.structured_requests]
        for req, text in zip(provider.structured_requests, prompts, strict=True):
            assert req.parameters.think is False
            assert text.index("Available tools:") < text.index("Recent observations:")
            assert text.index("Recent observations:") < text.index("Step:")

        prefix_marker = "Recent observations:\n"
        p0_prefix = prompts[0].split(prefix_marker, 1)[0] + prefix_marker
        p1_prefix = prompts[1].split(prefix_marker, 1)[0] + prefix_marker
        p2_prefix = prompts[2].split(prefix_marker, 1)[0] + prefix_marker
        assert p0_prefix == p1_prefix == p2_prefix
    finally:
        await engine.stop()
        await ai.close_all()


@pytest.mark.asyncio
async def test_phase4_react_single_tool_auto_finishes_in_one_llm_call() -> None:
    registry = ToolRegistry()
    registry.register(_make_tool("toggle_gaming_mode", "Toggle gaming mode.", _gaming_handler))

    provider = _SequencedStructuredProvider(
        [
            _ReactNextAction(
                decision="call_tool",
                thought="Enable gaming mode now.",
                tool_name="toggle_gaming_mode",
                arguments={"mode": "enable"},
            ),
        ]
    )
    ai = _make_ai(provider)
    engine = AgentEngine(
        executor=ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            require_audit_for_protected=False,
        ),
        ai_manager=ai,
        config=AgentEngineConfig(
            use_react_loop=True,
            use_llm_synthesis=True,
            react_auto_finish_single_tool=True,
        ),
    )

    try:
        res = await engine.run("Boost laptop for gaming")
        assert res.status is AgentTaskStatus.COMPLETED
        assert res.tool_calls_used == 1
        assert len(provider.structured_requests) == 1
        assert provider.generate_calls == 0
        assert "gaming performance mode set to enable" in res.final_response.lower()
    finally:
        await engine.stop()
        await ai.close_all()


@pytest.mark.asyncio
async def test_phase4_react_auto_finish_opt_out_and_precursor_guard() -> None:
    registry = ToolRegistry()
    registry.register(_make_tool("browser_inspect_page", "Inspect web page DOM.", _inspect_handler))

    provider = _SequencedStructuredProvider(
        [
            _ReactNextAction(
                decision="call_tool",
                thought="Inspect page first.",
                tool_name="browser_inspect_page",
                arguments={"mode": "dom"},
            ),
            _ReactNextAction(
                decision="finish",
                thought="Inspection complete.",
                final_response="DOM inspected cleanly.",
            ),
        ]
    )
    ai = _make_ai(provider)
    engine = AgentEngine(
        executor=ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            require_audit_for_protected=False,
        ),
        ai_manager=ai,
        config=AgentEngineConfig(
            use_react_loop=True,
            use_llm_synthesis=False,
            react_auto_finish_single_tool=True,
        ),
    )

    try:
        res = await engine.run("Look at the current webpage layout")
        assert res.status is AgentTaskStatus.COMPLETED
        assert len(provider.structured_requests) == 2
        assert res.final_response == "DOM inspected cleanly."
    finally:
        await engine.stop()
        await ai.close_all()


@pytest.mark.asyncio
async def test_phase4_llm_planner_sets_think_false_and_settings_wires_flag() -> None:
    default_cfg = Settings(_env_file=None).to_agent_engine_config()
    assert default_cfg.react_auto_finish_single_tool is True

    disabled_cfg = Settings(
        _env_file=None,
        agent_react_auto_finish_single_tool=False,
    ).to_agent_engine_config()
    assert disabled_cfg.react_auto_finish_single_tool is False

    registry = ToolRegistry()
    registry.register(_make_tool("toggle_gaming_mode", "Toggle gaming mode.", _gaming_handler))
    provider = _SequencedStructuredProvider(
        [
            {
                "steps": [
                    {
                        "step_id": "step-1",
                        "description": "Enable gaming mode",
                        "kind": "tool_call",
                        "tool_name": "toggle_gaming_mode",
                        "arguments": {"mode": "enable"},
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
        ]
    )
    ai = _make_ai(provider)
    try:
        planner = PlanningEngine(registry, ai_manager=ai)
        goal = TaskInterpreter().interpret(
            "Boost laptop for gaming",
            available_tools=registry.list_specs(),
        )
        await planner.create_plan(goal, use_llm=True)
        assert len(provider.structured_requests) == 1
        assert provider.structured_requests[0].parameters.think is False
    finally:
        await ai.close_all()


def test_phase4_prompt_manager_and_optimizer_preserve_static_prefix_order() -> None:
    mgr = SystemPromptManager()
    mgr.register_fragment(
        PromptFragment(
            fragment_id="stable_rule",
            title="Stable Rule",
            content="Always stay concise.",
            priority=50,
        )
    )
    direct = mgr.assemble_system_prompt(
        model_id="gemma3:4b",
        response_mode=ResponseMode.DIRECT_ANSWER,
    )
    debug = mgr.assemble_system_prompt(
        model_id="gemma3:4b",
        response_mode=ResponseMode.DEBUGGING,
    )

    mode_marker = "## ACTIVE RESPONSE MODE"
    assert direct.system_text.index("Stable Rule") < direct.system_text.index(mode_marker)
    assert direct.system_text.split(mode_marker, 1)[0] == debug.system_text.split(mode_marker, 1)[0]

    profile_mgr = UserProfileManager(seed_defaults=True)
    builder = ContextBuilder(profile_manager=profile_mgr)
    optimizer = PromptOptimizer()
    try:
        bundle = builder.build_sync(
            user_message="Debug AURA AI policy engine behavior",
            model_id="gemma3:4b",
            session_summary="Earlier discussion on PolicyEngine.",
            extra_task_notes=("Current turn note",),
            external_content=("Active window: main_window.py",),
        )
        optimized = optimizer.optimize(
            bundle=bundle,
            current_user_message="Debug AURA AI policy engine behavior",
            model_id="gemma3:4b",
        )
        data_msg = optimized.messages[1].content
        assert data_msg.index("<user_profile") < data_msg.index("<project_context")
        assert data_msg.index("<project_context") < data_msg.index("<session_summary")
        assert data_msg.index("<session_summary") < data_msg.index("Current turn note")
        assert data_msg.index("Current turn note") < data_msg.index("<external_content")
    finally:
        profile_mgr.close()


@pytest.mark.asyncio
async def test_phase4_react_resolves_selected_model_without_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AURA_OLLAMA_MODEL", raising=False)
    provider = _SequencedStructuredProvider([])
    ai = AIProviderManager()
    ai.register_provider(provider)
    ai.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="custom-ci-model:7b",
            display_name="Custom CI Model",
            capabilities=ProviderCapabilities(
                text_generation=True,
                streaming=True,
                structured_output=True,
            ),
        )
    )
    ai.select_model("ollama", "custom-ci-model:7b")
    engine = AgentEngine(
        executor=ToolExecutor(
            ToolRegistry(),
            PolicyEngine(PolicyConfig()),
            require_audit_for_protected=False,
        ),
        ai_manager=ai,
        config=AgentEngineConfig(use_react_loop=True, use_llm_synthesis=False),
    )
    try:
        assert engine._resolve_react_target(None, None) == ("ollama", "custom-ci-model:7b")
    finally:
        await engine.stop()
        await ai.close_all()
