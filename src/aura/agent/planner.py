"""Task interpretation, decomposition, and validated planning for AURA's agent."""

import json
import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aura.agent.exceptions import ExecutionLimitExceededError, PlanningError
from aura.agent.policy import ExecutionLimits
from aura.ai.contracts import (
    GenerationParameters,
    Message,
    MessageRole,
    StructuredGenerationRequest,
)
from aura.ai.exceptions import AIProviderError
from aura.ai.manager import AIProviderManager
from aura.tools.contracts import ToolSpec
from aura.tools.registry import ToolRegistry

_SEARCH_TRIGGERS = (
    "find",
    "search",
    "locate",
    "look for",
    "lookup",
    "check",
    "read",
    "open",
    "list",
    "show",
)
_SUMMARY_TRIGGERS = (
    "summarize",
    "summary",
    "key concepts",
    "important concepts",
    "overview",
    "recap",
    "highlights",
    "explain",
)
_STOP_WORDS = frozenset(
    {
        "find",
        "search",
        "locate",
        "look",
        "for",
        "my",
        "the",
        "a",
        "an",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "me",
        "please",
        "can",
        "you",
        "summarize",
        "summary",
        "important",
        "concepts",
        "key",
        "points",
        "overview",
        "recap",
        "about",
        "from",
        "files",
        "file",
        "documents",
        "document",
        "notes",
        "note",
        "read",
        "show",
        "get",
        "give",
    }
)
_WORD_RE = re.compile(r"[A-Za-z0-9_.-]+")


class AgentTaskKind(StrEnum):
    """High-level interpreted category of an agent request."""

    RETRIEVE_AND_SUMMARIZE = "retrieve_and_summarize"
    INFORMATION_RETRIEVAL = "information_retrieval"
    TOOL_ACTION = "tool_action"
    DIRECT_RESPONSE = "direct_response"


class PlanStepKind(StrEnum):
    """Supported execution step types inside an ExecutionPlan."""

    TOOL_CALL = "tool_call"
    SYNTHESIZE = "synthesize"


class TaskGoal(BaseModel):
    """Immutable interpreted goal produced from a user request."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    raw_request: str = Field(min_length=1, max_length=4000)
    objective: str = Field(min_length=1, max_length=500)
    task_kind: AgentTaskKind
    requires_tools: bool = False
    search_query: str | None = Field(default=None, max_length=200)
    needs_summarization: bool = False
    requested_tool_name: str | None = Field(default=None, max_length=64)


class PlanStep(BaseModel):
    """One deterministic step in an agent ExecutionPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    step_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=3, max_length=300)
    kind: PlanStepKind
    tool_name: str | None = Field(default=None, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    expand_from_step: str | None = Field(default=None, max_length=64)
    expand_list_field: str | None = Field(default=None, max_length=64)
    expand_item_key: str | None = Field(default=None, max_length=64)
    expand_target_argument: str | None = Field(default=None, max_length=64)
    max_expanded_calls: int = Field(default=3, ge=1, le=10)
    required: bool = True

    @model_validator(mode="after")
    def validate_step_shape(self) -> PlanStep:
        """Ensure tool calls specify a tool_name and expansion fields are complete."""
        if self.kind is PlanStepKind.TOOL_CALL and not self.tool_name:
            raise ValueError("TOOL_CALL steps must specify tool_name.")
        if self.kind is PlanStepKind.SYNTHESIZE and self.tool_name is not None:
            raise ValueError("SYNTHESIZE steps must not specify tool_name.")

        expansion_fields = (
            self.expand_from_step,
            self.expand_list_field,
            self.expand_target_argument,
        )
        if any(expansion_fields) and not all(expansion_fields):
            raise ValueError(
                "Dynamic step expansion requires expand_from_step, "
                "expand_list_field, and expand_target_argument."
            )
        return self


class ExecutionPlan(BaseModel):
    """Validated ordered plan of steps for one agent task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: TaskGoal
    steps: tuple[PlanStep, ...] = Field(min_length=1)
    notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_step_graph(self) -> ExecutionPlan:
        """Reject duplicate step IDs and forward/unknown dependencies."""
        seen: set[str] = set()
        for step in self.steps:
            if step.step_id in seen:
                raise ValueError(f"Duplicate step_id '{step.step_id}' in ExecutionPlan.")
            for dep in step.depends_on:
                if dep not in seen:
                    raise ValueError(
                        f"Step '{step.step_id}' depends on unknown or later step '{dep}'."
                    )
            if step.expand_from_step is not None and step.expand_from_step not in seen:
                raise ValueError(
                    f"Step '{step.step_id}' expands from unknown or later step "
                    f"'{step.expand_from_step}'."
                )
            seen.add(step.step_id)
        return self


class _ProposedStep(BaseModel):
    """Strict schema used when asking an LLM to propose tool steps."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=3, max_length=300)
    kind: PlanStepKind
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)


class _StructuredPlanProposal(BaseModel):
    """Structured LLM plan proposal validated before execution."""

    model_config = ConfigDict(extra="forbid")

    steps: list[_ProposedStep] = Field(min_length=1, max_length=10)


_BATTERY_KEYWORDS: tuple[str, ...] = (
    "battery",
    "charging",
    "charge level",
    "charge percentage",
    "ac power",
    "power plugged",
    "plugged in",
)

_SYSTEM_INFO_KEYWORDS: tuple[str, ...] = (
    "system info",
    "system information",
    "os version",
    "windows version",
    "uptime",
    "hostname",
    "machine info",
)

_RESOURCE_KEYWORDS: tuple[str, ...] = (
    "cpu usage",
    "ram usage",
    "memory usage",
    "swap usage",
    "resource usage",
)

_DISK_KEYWORDS: tuple[str, ...] = (
    "disk space",
    "disk usage",
    "free space",
    "storage space",
    "drive space",
)

_NETWORK_KEYWORDS: tuple[str, ...] = (
    "network status",
    "network adapter",
    "ip address",
    "wifi status",
    "wi-fi status",
)

_PROCESS_KEYWORDS: tuple[str, ...] = (
    "running processes",
    "process list",
    "active processes",
)

_WINDOW_KEYWORDS: tuple[str, ...] = (
    "list windows",
    "open windows",
    "active windows",
    "show windows",
)

_INSTALLED_APPS_KEYWORDS: tuple[str, ...] = (
    "installed apps",
    "installed applications",
    "discover apps",
)

_BROWSER_TABS_KEYWORDS: tuple[str, ...] = (
    "list browser tabs",
    "open browser tabs",
    "show browser tabs",
)

_KNOWLEDGE_STATUS_KEYWORDS: tuple[str, ...] = (
    "knowledge status",
    "knowledge base status",
    "index status",
)

_KNOWLEDGE_LIST_KEYWORDS: tuple[str, ...] = (
    "list indexed documents",
    "list knowledge documents",
    "indexed documents",
)

_KNOWLEDGE_ASK_KEYWORDS: tuple[str, ...] = (
    "ask knowledge",
    "ask my knowledge",
    "from my knowledge base",
)

_KNOWLEDGE_SEARCH_KEYWORDS: tuple[str, ...] = (
    "search knowledge",
    "search my knowledge",
    "knowledge base",
)

_PROACTIVE_TASKS_KEYWORDS: tuple[str, ...] = (
    "list reminders",
    "my reminders",
    "upcoming reminders",
    "scheduled tasks",
    "scheduler status",
    "proactive tasks",
)

_PROACTIVE_NOTIFICATIONS_KEYWORDS: tuple[str, ...] = (
    "list notifications",
    "my notifications",
    "unread notifications",
    "proactive notifications",
)

_DETERMINISTIC_TOOL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("get_battery_status", _BATTERY_KEYWORDS),
    ("get_system_info", _SYSTEM_INFO_KEYWORDS),
    ("get_resource_usage", _RESOURCE_KEYWORDS),
    ("get_disk_usage", _DISK_KEYWORDS),
    ("get_network_status", _NETWORK_KEYWORDS),
    ("list_running_processes", _PROCESS_KEYWORDS),
    ("list_windows", _WINDOW_KEYWORDS),
    ("discover_installed_apps", _INSTALLED_APPS_KEYWORDS),
    ("browser_list_tabs", _BROWSER_TABS_KEYWORDS),
    ("knowledge_status", _KNOWLEDGE_STATUS_KEYWORDS),
    ("knowledge_list_documents", _KNOWLEDGE_LIST_KEYWORDS),
    ("knowledge_ask", _KNOWLEDGE_ASK_KEYWORDS),
    ("knowledge_search", _KNOWLEDGE_SEARCH_KEYWORDS),
    ("proactive_list_tasks", _PROACTIVE_TASKS_KEYWORDS),
    ("proactive_list_notifications", _PROACTIVE_NOTIFICATIONS_KEYWORDS),
)


def _infer_system_tool_name(lowered: str, tool_names: set[str]) -> str | None:
    """Infer a high-frequency read-only tool from natural-language user queries."""
    for tool_name, keywords in _DETERMINISTIC_TOOL_RULES:
        if tool_name in tool_names and any(kw in lowered for kw in keywords):
            return tool_name
    return None


class TaskInterpreter:
    """Interpret a natural-language request into an immutable TaskGoal."""

    def interpret(
        self,
        user_request: str,
        *,
        available_tools: Sequence[ToolSpec] = (),
    ) -> TaskGoal:
        """Analyze user text and available tool names into a structured TaskGoal."""
        cleaned = user_request.strip()
        if not cleaned:
            raise PlanningError("User request must not be empty.")

        lowered = cleaned.lower()
        tool_names = {spec.name for spec in available_tools}

        explicit_tool = next(
            (name for name in sorted(tool_names) if name in lowered),
            None,
        )
        inferred_tool = _infer_system_tool_name(lowered, tool_names)
        matched_tool = explicit_tool or inferred_tool
        wants_search = any(trigger in lowered for trigger in _SEARCH_TRIGGERS)
        wants_summary = any(trigger in lowered for trigger in _SUMMARY_TRIGGERS)
        query = self._extract_search_query(cleaned)

        if matched_tool is not None:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.TOOL_ACTION,
                requires_tools=True,
                search_query=query,
                needs_summarization=wants_summary,
                requested_tool_name=matched_tool,
            )

        if wants_search and wants_summary:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.RETRIEVE_AND_SUMMARIZE,
                requires_tools=True,
                search_query=query,
                needs_summarization=True,
            )

        if wants_search:
            return TaskGoal(
                raw_request=cleaned,
                objective=cleaned,
                task_kind=AgentTaskKind.INFORMATION_RETRIEVAL,
                requires_tools=True,
                search_query=query,
                needs_summarization=False,
            )

        return TaskGoal(
            raw_request=cleaned,
            objective=cleaned,
            task_kind=AgentTaskKind.DIRECT_RESPONSE,
            requires_tools=False,
            search_query=query,
            needs_summarization=wants_summary,
        )

    @staticmethod
    def _extract_search_query(text: str) -> str | None:
        quoted = re.findall(r'"([^"]+)"|\'([^\']+)\'', text)
        for pair in quoted:
            candidate = (pair[0] or pair[1]).strip()
            if candidate:
                return candidate

        tokens: list[str] = []
        for raw_token in _WORD_RE.findall(text):
            cleaned_token = raw_token.strip(".-_")
            if len(cleaned_token) >= 2 and cleaned_token.lower() not in _STOP_WORDS:
                tokens.append(cleaned_token)
        if not tokens:
            return None
        return " ".join(tokens[:4])


class PlanningEngine:
    """Decompose an interpreted TaskGoal into a validated, bounded ExecutionPlan."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        ai_manager: AIProviderManager | None = None,
        limits: ExecutionLimits | None = None,
    ) -> None:
        self._registry = registry
        self._ai_manager = ai_manager
        self._limits = limits or ExecutionLimits()

    def validate_plan(self, plan: ExecutionPlan) -> ExecutionPlan:
        """Enforce step limits and verify every referenced tool is registered."""
        if len(plan.steps) > self._limits.max_steps_per_task:
            raise ExecutionLimitExceededError(
                f"ExecutionPlan has {len(plan.steps)} steps, exceeding "
                f"max_steps_per_task ({self._limits.max_steps_per_task})."
            )
        for step in plan.steps:
            if step.kind is PlanStepKind.TOOL_CALL:
                if not step.tool_name:
                    raise PlanningError(f"Plan step '{step.step_id}' is missing a tool_name.")
                if not self._registry.has(step.tool_name):
                    raise PlanningError(
                        f"Plan step '{step.step_id}' references unregistered tool "
                        f"'{step.tool_name}'."
                    )
        return plan

    async def create_plan(
        self,
        goal: TaskGoal,
        *,
        use_llm: bool = False,
        provider_id: str | None = None,
        model_id: str | None = None,
    ) -> ExecutionPlan:
        """Build a validated ExecutionPlan using deterministic or LLM-structured planning."""
        specs = self._registry.list_specs()
        if use_llm and self._ai_manager is not None and specs:
            llm_plan = await self._try_llm_plan(
                goal,
                specs,
                provider_id=provider_id,
                model_id=model_id,
            )
            if llm_plan is not None:
                return self.validate_plan(llm_plan)

        plan = self._build_deterministic_plan(goal, specs)
        return self.validate_plan(plan)

    def _build_deterministic_plan(
        self,
        goal: TaskGoal,
        specs: tuple[ToolSpec, ...],
    ) -> ExecutionPlan:
        spec_by_name = {spec.name: spec for spec in specs}
        steps: list[PlanStep] = []
        notes: list[str] = []

        if goal.requested_tool_name and goal.requested_tool_name in spec_by_name:
            args: dict[str, Any] = {}
            schema_props = spec_by_name[goal.requested_tool_name].input_schema.get(
                "properties",
                {},
            )
            if "query" in schema_props:
                args["query"] = goal.search_query or goal.raw_request
            if "question" in schema_props:
                args["question"] = goal.raw_request
            steps.append(
                PlanStep(
                    step_id="step-1",
                    description=f"Invoke registered tool '{goal.requested_tool_name}'.",
                    kind=PlanStepKind.TOOL_CALL,
                    tool_name=goal.requested_tool_name,
                    arguments=args,
                )
            )
            steps.append(
                PlanStep(
                    step_id="step-2",
                    description="Report verified tool results and any gaps.",
                    kind=PlanStepKind.SYNTHESIZE,
                    depends_on=("step-1",),
                )
            )
            return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

        if goal.task_kind in (
            AgentTaskKind.RETRIEVE_AND_SUMMARIZE,
            AgentTaskKind.INFORMATION_RETRIEVAL,
        ):
            has_search = "search_files" in spec_by_name
            has_read = "read_text_file" in spec_by_name

            if has_search:
                query = goal.search_query or goal.raw_request
                steps.append(
                    PlanStep(
                        step_id="step-1",
                        description=f"Search approved directories for '{query}'.",
                        kind=PlanStepKind.TOOL_CALL,
                        tool_name="search_files",
                        arguments={"query": query},
                    )
                )
                if has_read:
                    steps.append(
                        PlanStep(
                            step_id="step-2",
                            description="Read top matching documents from approved directories.",
                            kind=PlanStepKind.TOOL_CALL,
                            tool_name="read_text_file",
                            arguments={},
                            depends_on=("step-1",),
                            expand_from_step="step-1",
                            expand_list_field="matches",
                            expand_item_key="path",
                            expand_target_argument="path",
                            max_expanded_calls=3,
                            required=False,
                        )
                    )
                    synth_deps = ("step-1", "step-2")
                    synth_id = "step-3"
                else:
                    notes.append("No document reader tool is registered.")
                    synth_deps = ("step-1",)
                    synth_id = "step-2"

                summary_desc = (
                    "Summarize key concepts with verified source references and report gaps."
                    if goal.needs_summarization
                    else "Report found documents with verified paths and any gaps."
                )
                steps.append(
                    PlanStep(
                        step_id=synth_id,
                        description=summary_desc,
                        kind=PlanStepKind.SYNTHESIZE,
                        depends_on=synth_deps,
                    )
                )
                return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

            notes.append("No matching retrieval tools are currently registered.")

        steps.append(
            PlanStep(
                step_id="step-1",
                description="Respond directly using verified available context.",
                kind=PlanStepKind.SYNTHESIZE,
            )
        )
        return ExecutionPlan(goal=goal, steps=tuple(steps), notes=tuple(notes))

    async def _try_llm_plan(
        self,
        goal: TaskGoal,
        specs: tuple[ToolSpec, ...],
        *,
        provider_id: str | None,
        model_id: str | None,
    ) -> ExecutionPlan | None:
        if self._ai_manager is None:
            return None
        selected = self._ai_manager.selected_model
        resolved_model = model_id or (selected.model_id if selected is not None else None)
        resolved_provider = provider_id or (selected.provider_id if selected is not None else None)
        if resolved_model is None:
            return None

        tools_json = json.dumps(
            [
                {
                    "name": s.name,
                    "description": s.description,
                    "risk_level": s.risk_level.value,
                    "input_schema": s.input_schema,
                }
                for s in specs
            ],
            indent=2,
        )
        system_msg = (
            "You are AURA's planning module. Decompose the user's goal into a short, "
            "ordered plan using ONLY the provided registered tools. End with a "
            "'synthesize' step. Never invent tool names or claim execution happened."
        )
        user_msg = (
            f"User goal: {goal.raw_request}\n\n"
            f"Max steps: {self._limits.max_steps_per_task}\n\n"
            f"Available tools:\n{tools_json}"
        )

        try:
            response = await self._ai_manager.generate_structured(
                StructuredGenerationRequest(
                    model_id=resolved_model,
                    messages=(
                        Message(role=MessageRole.SYSTEM, content=system_msg),
                        Message(role=MessageRole.USER, content=user_msg),
                    ),
                    response_model=_StructuredPlanProposal,
                    parameters=GenerationParameters(temperature=0.0, max_tokens=512),
                ),
                provider_id=resolved_provider,
            )
        except AIProviderError:
            return None

        proposal = response.output
        if not isinstance(proposal, _StructuredPlanProposal):
            return None
        try:
            steps = tuple(
                PlanStep(
                    step_id=item.step_id,
                    description=item.description,
                    kind=item.kind,
                    tool_name=item.tool_name,
                    arguments=item.arguments,
                    depends_on=tuple(item.depends_on),
                )
                for item in proposal.steps
            )
            plan = ExecutionPlan(goal=goal, steps=steps)
            return self.validate_plan(plan)
        except ValueError, PlanningError, ExecutionLimitExceededError:
            return None
