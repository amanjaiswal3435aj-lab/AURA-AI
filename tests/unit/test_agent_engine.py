"""Unit tests for TaskInterpreter, PlanningEngine, and AgentEngine orchestration."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import Field

from aura.agent import (
    AgentEngine,
    AgentEngineConfig,
    AgentProgressEvent,
    AgentTaskKind,
    AgentTaskStatus,
    AuditRepository,
    ExecutionLimitExceededError,
    ExecutionLimits,
    ExecutionPlan,
    PlanStep,
    PlanStepKind,
    PolicyConfig,
    PolicyEngine,
    StepStatus,
    TaskGoal,
    TaskInterpreter,
    ToolExecutor,
)
from aura.ai import (
    AIProviderManager,
    GenerationRequest,
    GenerationResponse,
    ModelMetadata,
    ProviderCapabilities,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    FunctionTool,
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
)


class _SearchInput(StrictToolModel):
    query: str = Field(min_length=1)


class _SearchMatch(StrictToolModel):
    path: str
    name: str


class _SearchOutput(StrictToolModel):
    matches: tuple[_SearchMatch, ...]


class _ReadInput(StrictToolModel):
    path: str = Field(min_length=1)


class _ReadOutput(StrictToolModel):
    path: str
    content: str


class _FakeAIProvider:
    """Deterministic AI provider for synthesis and structured planning tests."""

    provider_id = "fake"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=False,
        structured_output=True,
    )

    def __init__(
        self,
        *,
        generate_text: str = "Summary based on verified files.",
        structured_payload: dict[str, object] | None = None,
    ) -> None:
        self._generate_text = generate_text
        self._structured_payload = structured_payload
        self.generate_requests: list[GenerationRequest] = []
        self.structured_requests: list[StructuredGenerationRequest] = []

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_requests.append(request)
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content=self._generate_text,
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        raise NotImplementedError

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        self.structured_requests.append(request)
        assert self._structured_payload is not None
        validated = request.response_model.model_validate_json(
            json.dumps(self._structured_payload)
        )
        return StructuredGenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            output=validated,
        )

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def _make_ai_manager(provider: _FakeAIProvider) -> AIProviderManager:
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(
        ModelMetadata(
            provider_id="fake",
            model_id="qwen2.5:3b",
            capabilities=ProviderCapabilities(
                text_generation=True,
                structured_output=True,
            ),
        )
    )
    manager.select_model("fake", "qwen2.5:3b")
    return manager


def test_task_interpreter_extracts_retrieval_and_summarization_goal() -> None:
    interpreter = TaskInterpreter()
    goal = interpreter.interpret(
        "Find my Python notes and summarize the important concepts."
    )

    assert goal.task_kind is AgentTaskKind.RETRIEVE_AND_SUMMARIZE
    assert goal.requires_tools is True
    assert goal.needs_summarization is True
    assert goal.search_query == "Python"


@pytest.mark.asyncio
async def test_agent_engine_decomposes_executes_fans_out_and_synthesizes_with_sources(
    tmp_path: Path,
) -> None:
    approved_dir = tmp_path / "notes"
    approved_dir.mkdir()
    doc1 = approved_dir / "python_basics.md"
    doc2 = approved_dir / "python_async.md"
    doc1.write_text("Decorators wrap functions cleanly.", encoding="utf-8")
    doc2.write_text("asyncio runs coroutines cooperatively.", encoding="utf-8")

    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "agent.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    async def search_files(params: _SearchInput) -> _SearchOutput:
        assert "python" in params.query.lower()
        return _SearchOutput(
            matches=(
                _SearchMatch(path=str(doc1), name=doc1.name),
                _SearchMatch(path=str(doc2), name=doc2.name),
            )
        )

    async def read_text_file(params: _ReadInput) -> _ReadOutput:
        p = Path(params.path)
        return _ReadOutput(path=str(p), content=p.read_text(encoding="utf-8"))

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="search_files",
                description="Search approved directories for matching text files.",
                category=ToolCategory.FILESYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_SearchInput,
            output_model=_SearchOutput,
            handler=search_files,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="read_text_file",
                description="Read one UTF-8 text file inside approved directories.",
                category=ToolCategory.FILESYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_ReadInput,
            output_model=_ReadOutput,
            handler=read_text_file,
        )
    )

    provider = _FakeAIProvider(
        generate_text="Key concepts: decorators (python_basics.md) and asyncio (python_async.md)."
    )
    ai_manager = _make_ai_manager(provider)
    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(approved_directories=(approved_dir,))),
        audit_repository=audit_repo,
    )
    engine = AgentEngine(executor, ai_manager=ai_manager)

    progress_events: list[AgentProgressEvent] = []

    def track(event: AgentProgressEvent) -> None:
        progress_events.append(event)

    try:
        result = await engine.run(
            "Find my Python notes and summarize the important concepts.",
            on_progress=track,
        )

        assert result.status is AgentTaskStatus.COMPLETED
        assert result.tool_calls_used == 3
        assert [s.status for s in result.steps] == [
            StepStatus.SUCCEEDED,
            StepStatus.SUCCEEDED,
            StepStatus.SUCCEEDED,
        ]
        assert str(doc1) in result.sources
        assert str(doc2) in result.sources
        assert "decorators" in result.final_response
        assert result.gaps == ()

        assert progress_events[0].status is AgentTaskStatus.PLANNING
        assert progress_events[-1].status is AgentTaskStatus.COMPLETED
        assert engine.get_task_status(result.task_id) == progress_events[-1]

        audits = await audit_repo.list_records(task_id=result.task_id)
        assert len(audits) == 3
    finally:
        await engine.stop()
        await ai_manager.close_all()
        await db.stop()


@pytest.mark.asyncio
async def test_agent_engine_reports_policy_denial_honestly_and_skips_dependent_steps(
    tmp_path: Path,
) -> None:
    async def search_files(params: _SearchInput) -> _SearchOutput:
        return _SearchOutput(matches=())

    async def read_text_file(params: _ReadInput) -> _ReadOutput:
        return _ReadOutput(path=params.path, content="secret")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="search_files",
                description="Search approved directories for files.",
                category=ToolCategory.FILESYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_SearchInput,
            output_model=_SearchOutput,
            handler=search_files,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="read_text_file",
                description="Read a text file inside approved directories.",
                category=ToolCategory.FILESYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_ReadInput,
            output_model=_ReadOutput,
            handler=read_text_file,
        )
    )

    # Empty approved_directories -> PolicyEngine denies filesystem tools deterministically.
    executor = ToolExecutor(registry, PolicyEngine(PolicyConfig()))
    engine = AgentEngine(
        executor,
        config=AgentEngineConfig(use_llm_synthesis=False),
    )

    result = await engine.run("Find my Python notes and summarize the important concepts.")

    assert result.status is AgentTaskStatus.DENIED
    assert result.steps[0].status is StepStatus.DENIED
    assert result.steps[1].status is StepStatus.SKIPPED
    assert any("Policy denied 'search_files'" in gap for gap in result.gaps)
    assert "Gaps / issues:" in result.final_response


@pytest.mark.asyncio
async def test_agent_engine_enforces_step_and_tool_call_execution_limits(
    tmp_path: Path,
) -> None:
    approved_dir = tmp_path / "docs"
    approved_dir.mkdir()
    files = []
    for idx in range(3):
        f = approved_dir / f"doc_{idx}.md"
        f.write_text(f"Content {idx}", encoding="utf-8")
        files.append(f)

    async def search_files(params: _SearchInput) -> _SearchOutput:
        return _SearchOutput(
            matches=tuple(_SearchMatch(path=str(f), name=f.name) for f in files)
        )

    async def read_text_file(params: _ReadInput) -> _ReadOutput:
        return _ReadOutput(path=params.path, content="ok")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="search_files",
                description="Search approved directories for files.",
                category=ToolCategory.FILESYSTEM,
            ),
            input_model=_SearchInput,
            output_model=_SearchOutput,
            handler=search_files,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="read_text_file",
                description="Read text file from approved directory.",
                category=ToolCategory.FILESYSTEM,
            ),
            input_model=_ReadInput,
            output_model=_ReadOutput,
            handler=read_text_file,
        )
    )

    # Cap total tool calls to 2 -> 1 search + 1 read, remaining reads stopped by limit.
    limits = ExecutionLimits(max_steps_per_task=4, max_tool_calls_per_task=2)
    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(approved_directories=(approved_dir,))),
        limits=limits,
    )
    engine = AgentEngine(
        executor,
        limits=limits,
        config=AgentEngineConfig(use_llm_synthesis=False),
    )

    result = await engine.run("Find my Python notes and summarize them.")
    assert result.status is AgentTaskStatus.PARTIAL
    assert result.tool_calls_used == 2
    assert any("max_tool_calls_per_task" in gap for gap in result.gaps)

    # Plan exceeding max_steps_per_task is rejected before execution starts.
    goal = TaskGoal(
        raw_request="Too many steps",
        objective="Too many steps",
        task_kind=AgentTaskKind.DIRECT_RESPONSE,
    )
    oversized_plan = ExecutionPlan(
        goal=goal,
        steps=tuple(
            PlanStep(
                step_id=f"s-{i}",
                description=f"Step {i}",
                kind=PlanStepKind.SYNTHESIZE,
            )
            for i in range(1, 6)
        ),
    )
    with pytest.raises(ExecutionLimitExceededError):
        await engine.run("Too many steps", plan=oversized_plan)


@pytest.mark.asyncio
async def test_planning_engine_validates_llm_structured_plan_and_rejects_hallucinations() -> None:
    async def search_files(params: _SearchInput) -> _SearchOutput:
        return _SearchOutput(matches=())

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="search_files",
                description="Search approved directories.",
            ),
            input_model=_SearchInput,
            output_model=_SearchOutput,
            handler=search_files,
        )
    )

    # Valid structured LLM plan is accepted.
    good_provider = _FakeAIProvider(
        structured_payload={
            "steps": [
                {
                    "step_id": "s1",
                    "description": "Search notes",
                    "kind": "tool_call",
                    "tool_name": "search_files",
                    "arguments": {"query": "Python"},
                    "depends_on": [],
                },
                {
                    "step_id": "s2",
                    "description": "Summarize",
                    "kind": "synthesize",
                    "tool_name": None,
                    "arguments": {},
                    "depends_on": ["s1"],
                },
            ]
        }
    )
    good_ai = _make_ai_manager(good_provider)
    engine_good = AgentEngine(ToolExecutor(registry, PolicyEngine()), ai_manager=good_ai)

    goal = TaskInterpreter().interpret("Find Python notes")
    plan = await engine_good.planner.create_plan(goal, use_llm=True)
    assert [s.step_id for s in plan.steps] == ["s1", "s2"]
    assert plan.steps[0].tool_name == "search_files"

    # Hallucinated unregistered tool falls back safely to deterministic planning.
    bad_provider = _FakeAIProvider(
        structured_payload={
            "steps": [
                {
                    "step_id": "s1",
                    "description": "Run shell",
                    "kind": "tool_call",
                    "tool_name": "shell_exec",
                    "arguments": {"cmd": "whoami"},
                    "depends_on": [],
                }
            ]
        }
    )
    bad_ai = _make_ai_manager(bad_provider)
    engine_bad = AgentEngine(ToolExecutor(registry, PolicyEngine()), ai_manager=bad_ai)

    fallback_plan = await engine_bad.planner.create_plan(goal, use_llm=True)
    assert fallback_plan.steps[0].tool_name == "search_files"
    await good_ai.close_all()
    await bad_ai.close_all()
