"""Section 4.1-4.6 tests: routing, compound guard, shortlist ranking, query, schema, errors."""

from __future__ import annotations

from enum import StrEnum
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, Field

from aura.agent.engine import (
    _extract_payload_tool_error,
    _format_compact_tool_catalog,
    _select_react_tools,
    _strip_negated_clauses,
    _strip_quoted_literals,
)
from aura.agent.planner import (
    AgentTaskKind,
    PlanningEngine,
    TaskGoal,
    TaskInterpreter,
    _has_compound_intent_clause,
    _is_deterministic_fast_path,
)
from aura.tools import ToolCategory, ToolRiskLevel, ToolSpec


def _spec(name: str, description: str, schema: dict | None = None) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        category=ToolCategory.SYSTEM,
        risk_level=ToolRiskLevel.READ_ONLY,
        side_effects=False,
        idempotent=True,
        input_schema=schema or {"type": "object", "properties": {}},
        output_schema={"type": "object", "properties": {}},
    )


def test_s4_1_task_interpreter_classifies_all_four_kinds_and_word_boundaries() -> None:
    interpreter = TaskInterpreter()
    tools = [
        _spec("run", "Run a sandboxed command."),
        _spec("memory_search", "Search local memories."),
        _spec("get_system_info", "Inspect system CPU/RAM."),
    ]

    # DIRECT_RESPONSE (and must NOT match 'run' inside 'running')
    g_direct = interpreter.interpret(
        "Explain why running async code helps UI latency",
        available_tools=tools,
    )
    assert g_direct.task_kind is AgentTaskKind.DIRECT_RESPONSE
    assert g_direct.requires_tools is False

    # TOOL_ACTION (exact word-boundary match on tool name)
    g_tool = interpreter.interpret("Use memory_search for AURA notes", available_tools=tools)
    assert g_tool.task_kind is AgentTaskKind.TOOL_ACTION
    assert g_tool.requested_tool_name == "memory_search"

    # INFORMATION_RETRIEVAL
    g_retrieve = interpreter.interpret("Find recent notes about AURA", available_tools=())
    assert g_retrieve.task_kind is AgentTaskKind.INFORMATION_RETRIEVAL
    assert g_retrieve.requires_tools is True

    # RETRIEVE_AND_SUMMARIZE
    g_sum = interpreter.interpret(
        "Search my project notes and summarize the architecture", available_tools=()
    )
    assert g_sum.task_kind is AgentTaskKind.RETRIEVE_AND_SUMMARIZE
    assert g_sum.needs_summarization is True


def test_s4_2_compound_intent_guard_blocks_multi_action_fast_path_but_keeps_single_site() -> None:
    assert _has_compound_intent_clause("Open notepad and write hello") is True
    assert _has_compound_intent_clause("Check battery and close notepad") is True
    assert _has_compound_intent_clause("Turn off wifi and turn on bluetooth") is True
    assert _has_compound_intent_clause("Check git status, then inspect memory") is True

    # Single website open + search must NOT be misclassified as compound
    assert _has_compound_intent_clause("Open YouTube and search for Python asyncio") is False

    specs = [_spec("get_system_info", "Inspect CPU/RAM.")]
    goal = TaskGoal(
        raw_request="Check system info and list audio devices",
        objective="Check system info and list audio devices",
        task_kind=AgentTaskKind.TOOL_ACTION,
        requires_tools=True,
        requested_tool_name="get_system_info",
    )
    assert _is_deterministic_fast_path(goal, specs) is False


def test_s4_3_react_shortlist_negation_apostrophe_quotes_and_synonyms() -> None:
    # Leading sentence negation & trailing negation both stripped
    stripped_lead = _strip_negated_clauses("Do not open Chrome. Check laptop specs.")
    assert "chrome" not in stripped_lead.lower()
    assert "laptop specs" in stripped_lead.lower()

    # Apostrophe-safe quoted literal stripping keeps unquoted contractions/possessives intact
    quoted = _strip_quoted_literals(
        "Inspect this computer's specs for 'O'Reilly' and 'user's notes'"
    )
    assert "computer's" in quoted
    assert "Reilly" not in quoted
    assert "user's notes" not in quoted

    specs = [
        _spec("get_system_info", "Return local Windows OS, CPU, RAM total, and uptime details."),
        _spec("memory_search", "Search approved persistent memories with provenance."),
        _spec("browser_open_tab", "Open a browser tab."),
        _spec("delete_file", "Delete a local file."),
        _spec("send_email", "Send an email message."),
    ]
    prompt = (
        "Do not send email or delete files. Recall laptop specs matching 'delete_file' "
        "without opening Chrome."
    )
    selected = _select_react_tools(prompt, specs, limit=4)
    names = [s.name for s in selected]
    assert "get_system_info" in names
    assert "memory_search" in names


def test_s4_4_extract_search_query_apostrophe_safety_negations_and_length_cap() -> None:
    # Leading & trailing negations stripped before extracting query
    q1 = TaskInterpreter._extract_search_query(
        "Do not open Chrome. Search memory for 'O'Reilly's Python' without editing files."
    )
    assert q1 == "O'Reilly's Python"

    # Unquoted contractions/possessives must not be misread as single-quoted spans
    q2 = TaskInterpreter._extract_search_query(
        "Find Aman's laptop specs without checking Bob's email"
    )
    assert q2 is not None
    assert "Bob" not in q2
    assert "email" not in q2
    assert "laptop" in q2.lower()

    # Long quoted literals clamp cleanly within TaskGoal.search_query max_length=200
    huge = "x" * 260
    q3 = TaskInterpreter._extract_search_query(f'Search for "{huge}"')
    assert q3 is not None
    assert len(q3) == 200


class _PriorityEnum(StrEnum):
    LOW = "low"
    HIGH = "high"


class _SamplePydanticV2Input(BaseModel):
    priority: _PriorityEnum | None = Field(default=None, description="Task priority level.")
    mode: Literal["fast", "accurate"] = "fast"
    tags: list[str] = Field(default_factory=list)


def test_s4_5_compact_catalog_and_planner_schema_unwrap_pydantic_v2_defs_and_anyof() -> None:
    raw_schema = _SamplePydanticV2Input.model_json_schema()
    spec = _spec("plan_task", "Plan a prioritized task.", schema=raw_schema)

    rendered = _format_compact_tool_catalog([spec])
    assert "priority:enum[low|high]|null" in rendered
    assert "mode:enum[fast|accurate]" in rendered
    assert "tags:array[string]" in rendered

    compact = PlanningEngine._compact_schema(raw_schema)
    props = compact["properties"]
    assert props["priority"]["enum"] == ["low", "high"]
    assert props["priority"]["nullable"] is True
    assert props["mode"]["enum"] == ["fast", "accurate"]


def test_s4_6_structured_tool_payload_error_detection_catches_masked_failures() -> None:
    assert (
        _extract_payload_tool_error(SimpleNamespace(output={"ok": False, "error": "Disk full"}))
        == "Disk full"
    )
    assert (
        _extract_payload_tool_error(
            SimpleNamespace(output={"success": False, "message": "Timeout"})
        )
        == "Timeout"
    )
    assert (
        _extract_payload_tool_error(SimpleNamespace(output={"allowed": False, "error": "Denied"}))
        == "Denied"
    )
    assert (
        _extract_payload_tool_error(SimpleNamespace(output={"error": "Missing target file"}))
        == "Missing target file"
    )
    assert (
        _extract_payload_tool_error(
            SimpleNamespace(output={"status": "failed", "data": {"error": "Bad arg"}})
        )
        == "Bad arg"
    )
    assert (
        _extract_payload_tool_error(
            SimpleNamespace(output={"ok": True, "status": "ok", "data": {}})
        )
        is None
    )
