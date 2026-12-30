"""Section 2.5 hardening tests: cloud disclosure blocking for SENSITIVE_LOCAL_DATA_TOOLS."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from aura.agent.engine import AgentEngine, StepExecutionRecord, StepStatus, TaskGoal
from aura.agent.executor import ToolExecutor
from aura.agent.planner import AgentTaskKind, PlanStepKind
from aura.agent.policy import SENSITIVE_LOCAL_DATA_TOOLS, PolicyConfig, PolicyEngine
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import GenerationRequest, GenerationResponse
from aura.ai.manager import AIProviderManager
from aura.ai.providers.ollama.config import OllamaProviderConfig
from aura.ai.providers.ollama.provider import OllamaProvider
from aura.ai.providers.openai_compatible.config import OpenAICompatibleConfig
from aura.ai.providers.openai_compatible.provider import OpenAICompatibleProvider
from aura.tools.contracts import ToolExecutionResult, ToolExecutionStatus
from aura.tools.registry import ToolRegistry

_CORE_NINE_SENSITIVE_TOOLS = (
    "read_clipboard",
    "capture_screenshot",
    "get_system_info",
    "get_resource_usage",
    "get_disk_usage",
    "get_battery_status",
    "get_network_status",
    "list_running_processes",
    "list_windows",
)


def _make_goal(raw_request: str) -> TaskGoal:
    return TaskGoal(
        raw_request=raw_request,
        objective=raw_request,
        task_kind=AgentTaskKind.TOOL_ACTION,
    )


def _build_manager_with_local_and_cloud() -> tuple[
    AIProviderManager,
    list[GenerationRequest],
    list[GenerationRequest],
]:
    cloud_calls: list[GenerationRequest] = []
    local_calls: list[GenerationRequest] = []

    local_provider = OllamaProvider(OllamaProviderConfig())
    cloud_provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            provider_id="groq_cloud",
            base_url="https://api.groq.com/openai/v1",
            api_key="gsk_TestCloudKey1234567890abcdef12345678",
        )
    )

    async def _local_gen(req: GenerationRequest) -> GenerationResponse:
        local_calls.append(req)
        return GenerationResponse(
            provider_id="ollama",
            model_id=req.model_id,
            content="local synthesis ok",
        )

    async def _cloud_gen(req: GenerationRequest) -> GenerationResponse:
        cloud_calls.append(req)
        return GenerationResponse(
            provider_id="groq_cloud",
            model_id=req.model_id,
            content="cloud synthesis ok",
        )

    local_provider.generate = _local_gen  # type: ignore[method-assign]
    cloud_provider.generate = _cloud_gen  # type: ignore[method-assign]

    manager = AIProviderManager()
    manager.register_provider(local_provider)
    manager.register_provider(cloud_provider)
    manager.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="qwen2.5:7b",
            display_name="Qwen Local",
            capabilities=ProviderCapabilities(streaming=True, structured_output=True),
        )
    )
    manager.register_model(
        ModelMetadata(
            provider_id="groq_cloud",
            model_id="llama-3.3-70b-versatile",
            display_name="Groq Llama",
            capabilities=ProviderCapabilities(streaming=True, structured_output=True),
        )
    )
    manager.select_model("ollama", "qwen2.5:7b")
    return manager, local_calls, cloud_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", sorted(SENSITIVE_LOCAL_DATA_TOOLS))
async def test_s2_5_every_sensitive_local_tool_is_blocked_from_cloud_synthesis(
    tool_name: str,
) -> None:
    manager, _local_calls, cloud_calls = _build_manager_with_local_and_cloud()
    executor = ToolExecutor(
        ToolRegistry(),
        PolicyEngine(PolicyConfig(allow_cloud_sensitive_data=False)),
    )
    engine = AgentEngine(executor, ai_manager=manager)

    gaps: list[str] = []
    goal = _make_goal(f"Inspect {tool_name}")
    now = datetime.now(UTC)
    step_records = [
        StepExecutionRecord(
            step_id="step-1",
            description=f"Run {tool_name}",
            kind=PlanStepKind.TOOL_CALL,
            status=StepStatus.SUCCEEDED,
            started_at=now,
            completed_at=now,
        )
    ]
    tool_results = [
        ToolExecutionResult(
            invocation_id=uuid4(),
            tool_name=tool_name,
            status=ToolExecutionStatus.SUCCEEDED,
            output={"secret_local_data": f"private-{tool_name}-payload"},
            duration_ms=5,
        )
    ]

    report = await engine._synthesize_response(
        goal=goal,
        step_records=step_records,
        all_tool_results=tool_results,
        sources=(tool_name,),
        gaps=gaps,
        use_llm_synthesis=True,
        provider_id="groq_cloud",
        model_id="llama-3.3-70b-versatile",
    )
    assert cloud_calls == []
    assert report
    assert f"private-{tool_name}-payload" not in report


def test_s2_5_core_nine_telemetry_and_desktop_tools_present_in_sensitive_set() -> None:
    for name in _CORE_NINE_SENSITIVE_TOOLS:
        assert name in SENSITIVE_LOCAL_DATA_TOOLS


@pytest.mark.asyncio
async def test_s2_5_explicit_cloud_model_id_without_provider_id_still_blocks_cloud() -> None:
    manager, _local_calls, cloud_calls = _build_manager_with_local_and_cloud()
    executor = ToolExecutor(
        ToolRegistry(),
        PolicyEngine(PolicyConfig(allow_cloud_sensitive_data=False)),
    )
    engine = AgentEngine(executor, ai_manager=manager)

    gaps: list[str] = []
    now = datetime.now(UTC)
    await engine._synthesize_response(
        goal=_make_goal("Read clipboard"),
        step_records=[
            StepExecutionRecord(
                step_id="step-1",
                description="Read clipboard",
                kind=PlanStepKind.TOOL_CALL,
                status=StepStatus.SUCCEEDED,
                started_at=now,
                completed_at=now,
            )
        ],
        all_tool_results=[
            ToolExecutionResult(
                invocation_id=uuid4(),
                tool_name="read_clipboard",
                status=ToolExecutionStatus.SUCCEEDED,
                output={"text": "PRIVATE_CLIPBOARD_TOKEN"},
                duration_ms=2,
            )
        ],
        sources=("read_clipboard",),
        gaps=gaps,
        use_llm_synthesis=True,
        provider_id=None,
        model_id="llama-3.3-70b-versatile",
    )
    assert cloud_calls == []
    assert any("Blocked sending sensitive local tool output" in g for g in gaps)


@pytest.mark.asyncio
async def test_s2_5_react_propose_blocks_cloud_when_sensitive_observations_exist() -> None:
    manager, _local_calls, _cloud_calls = _build_manager_with_local_and_cloud()
    structured_called: list[Any] = []

    async def _spy_structured(*args: Any, **kwargs: Any) -> Any:
        structured_called.append((args, kwargs))
        raise AssertionError("generate_structured must not be called on cloud with sensitive data")

    manager.generate_structured = _spy_structured  # type: ignore[method-assign]

    executor = ToolExecutor(
        ToolRegistry(),
        PolicyEngine(PolicyConfig(allow_cloud_sensitive_data=False)),
    )
    engine = AgentEngine(executor, ai_manager=manager)

    proposal = await engine._propose_react_action(
        goal=_make_goal("Check clipboard and summarize"),
        shortlist=(),
        observations=("<untrusted_observation>PRIVATE_CLIPBOARD</untrusted_observation>",),
        step_index=2,
        remaining_steps=3,
        remaining_tool_calls=3,
        provider_id="groq_cloud",
        model_id="llama-3.3-70b-versatile",
        has_sensitive_observations=True,
    )
    assert proposal is None
    assert structured_called == []
