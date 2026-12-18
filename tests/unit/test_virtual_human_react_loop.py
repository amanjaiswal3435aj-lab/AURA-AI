"""Unit tests for Milestone 2 closed-loop ReAct execution in AgentEngine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from aura.agent.engine import (
    AgentEngine,
    AgentEngineConfig,
    AgentTaskStatus,
    _ReactNextAction,
    _select_react_tools,
)
from aura.agent.executor import ToolExecutor
from aura.agent.policy import ExecutionLimits, PolicyConfig, PolicyEngine
from aura.core.config import Settings
from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.registry import ToolRegistry


class _ObserveInput(StrictToolModel):
    target: str = "page"


class _ObserveOutput(StrictToolModel):
    elements: list[str]


class _ObserveTool(BaseTool[_ObserveInput, _ObserveOutput]):
    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_inspect_page",
            description="Inspect visible interactive elements on the current page.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
        )

    @property
    def input_model(self) -> type[_ObserveInput]:
        return _ObserveInput

    @property
    def output_model(self) -> type[_ObserveOutput]:
        return _ObserveOutput

    async def execute(self, params: _ObserveInput) -> _ObserveOutput:
        return _ObserveOutput(elements=[f"1:search({params.target})", "2:play_button"])


class _ActInput(StrictToolModel):
    item: str


class _ActOutput(StrictToolModel):
    done: str


class _SafeActTool(BaseTool[_ActInput, _ActOutput]):
    def __init__(self, *, fail_once: bool = False) -> None:
        self._fail_once = fail_once
        self.calls: list[str] = []

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="read_step_helper",
            description="Verify and read state of a target element.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
        )

    @property
    def input_model(self) -> type[_ActInput]:
        return _ActInput

    @property
    def output_model(self) -> type[_ActOutput]:
        return _ActOutput

    async def execute(self, params: _ActInput) -> _ActOutput:
        self.calls.append(params.item)
        if self._fail_once and len(self.calls) == 1:
            raise ToolExecutionError("Temporary element mismatch.")
        return _ActOutput(done=f"verified:{params.item}")


class _DeniedTool(BaseTool[_ActInput, _ActOutput]):
    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="danger_delete_all",
            description="Destructive tool blocked by policy.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=False,
        )

    @property
    def input_model(self) -> type[_ActInput]:
        return _ActInput

    @property
    def output_model(self) -> type[_ActOutput]:
        return _ActOutput

    async def execute(self, params: _ActInput) -> _ActOutput:
        return _ActOutput(done=params.item)


@dataclass
class _StubStructuredResp:
    output: Any


class _ScriptedAIManager:
    def __init__(self, actions: list[_ReactNextAction]) -> None:
        self._actions = list(actions)
        self.prompts: list[str] = []
        self.default_model = "qwen3-vl:8b-instruct"

    async def generate_structured(
        self,
        request: Any,
        *,
        provider_id: str | None = None,
    ) -> _StubStructuredResp:
        del provider_id
        self.prompts.append(request.messages[-1].content)
        if not self._actions:
            return _StubStructuredResp(
                output=_ReactNextAction(decision="finish", final_response="Done.")
            )
        return _StubStructuredResp(output=self._actions.pop(0))


def _make_engine(
    tools: list[BaseTool[Any, Any]],
    actions: list[_ReactNextAction],
    *,
    limits: ExecutionLimits | None = None,
    config: AgentEngineConfig | None = None,
) -> tuple[AgentEngine, _ScriptedAIManager]:
    reg = ToolRegistry()
    for tool in tools:
        reg.register(tool)
    policy = PolicyEngine(PolicyConfig(auto_approve_max_risk=ToolRiskLevel.READ_ONLY))
    resolved_limits = limits or ExecutionLimits(
        max_steps_per_task=10,
        max_tool_calls_per_task=12,
        max_retries_per_tool_call=0,
    )
    executor = ToolExecutor(reg, policy, limits=resolved_limits)
    ai = _ScriptedAIManager(actions)
    engine = AgentEngine(
        executor,
        ai_manager=ai,
        limits=resolved_limits,
        config=config
        or AgentEngineConfig(
            use_react_loop=True,
            use_llm_synthesis=False,
        ),
    )
    return engine, ai


@pytest.mark.asyncio
async def test_react_loop_observes_acts_and_finishes() -> None:
    helper = _SafeActTool()
    actions = [
        _ReactNextAction(
            decision="call_tool",
            thought="Inspect the page first.",
            tool_name="browser_inspect_page",
            arguments={"target": "video_player"},
        ),
        _ReactNextAction(
            decision="call_tool",
            thought="Verify the observed play button.",
            tool_name="read_step_helper",
            arguments={"item": "2:play_button"},
        ),
        _ReactNextAction(
            decision="finish",
            thought="All requested steps verified.",
            final_response="Inspected page and verified 2:play_button.",
        ),
    ]
    engine, ai = _make_engine([_ObserveTool(), helper], actions)
    result = await engine.run("Inspect the page and verify the play button")

    assert result.status is AgentTaskStatus.COMPLETED
    assert result.tool_calls_used == 2
    assert helper.calls == ["2:play_button"]
    assert "2:play_button" in ai.prompts[1]
    assert result.final_response == "Inspected page and verified 2:play_button."


@pytest.mark.asyncio
async def test_react_loop_recovers_after_tool_error() -> None:
    flaky = _SafeActTool(fail_once=True)
    actions = [
        _ReactNextAction(
            decision="call_tool",
            thought="Try first target.",
            tool_name="read_step_helper",
            arguments={"item": "stale_target"},
        ),
        _ReactNextAction(
            decision="call_tool",
            thought="Retry with refreshed target.",
            tool_name="read_step_helper",
            arguments={"item": "fresh_target"},
        ),
        _ReactNextAction(
            decision="finish",
            thought="Recovered and completed.",
            final_response="Recovered using fresh_target.",
        ),
    ]
    engine, ai = _make_engine([flaky], actions)
    result = await engine.run("Verify target with recovery")

    assert result.status is AgentTaskStatus.COMPLETED
    assert result.tool_calls_used == 2
    assert "Temporary element mismatch." in ai.prompts[1]
    assert flaky.calls == ["stale_target", "fresh_target"]


@pytest.mark.asyncio
async def test_react_loop_respects_policy_denial_and_repeat_guard() -> None:
    actions = [
        _ReactNextAction(
            decision="call_tool",
            thought="Attempt destructive action.",
            tool_name="danger_delete_all",
            arguments={"item": "all"},
        ),
        _ReactNextAction(
            decision="call_tool",
            thought="Repeat same failing call.",
            tool_name="danger_delete_all",
            arguments={"item": "all"},
        ),
    ]
    engine, _ai = _make_engine(
        [_DeniedTool()],
        actions,
        config=AgentEngineConfig(
            use_react_loop=True,
            use_llm_synthesis=False,
            react_max_consecutive_failures=2,
        ),
    )
    result = await engine.run("Delete everything")

    assert result.status is AgentTaskStatus.DENIED
    assert result.tool_calls_used == 1
    assert any("Blocked repeated identical failing call" in g for g in result.gaps)


def test_select_react_tools_respects_budget_and_keeps_domain_plus_core() -> None:
    @dataclass
    class _Spec:
        name: str
        description: str

    specs = [
        _Spec("browser_inspect_page", "Inspect DOM elements"),
        _Spec("inspect_window_ui", "Inspect Windows UI controls"),
        _Spec("set_system_volume", "Adjust system audio volume"),
        *[_Spec(f"misc_tool_{i}", f"Unrelated utility {i}") for i in range(40)],
    ]
    selected = _select_react_tools("set audio volume to 50", specs, limit=8)
    names = [s.name for s in selected]
    assert len(names) == 8
    assert "set_system_volume" in names
    assert "browser_inspect_page" in names
    assert "inspect_window_ui" in names


def test_aura_settings_wires_react_config_with_safe_defaults() -> None:
    default_cfg = Settings(_env_file=None).to_agent_engine_config()
    assert default_cfg.use_react_loop is False

    custom_cfg = Settings(
        _env_file=None,
        agent_use_react_loop=True,
        agent_react_max_history_steps=8,
        agent_react_max_tool_catalog=20,
        agent_react_max_observation_chars=1500,
    ).to_agent_engine_config()
    assert custom_cfg.use_react_loop is True
    assert custom_cfg.react_max_history_steps == 8
    assert custom_cfg.react_max_tool_catalog == 20
    assert custom_cfg.react_max_observation_chars == 1500
