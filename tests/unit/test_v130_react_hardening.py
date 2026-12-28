from __future__ import annotations

from types import SimpleNamespace

import pytest

from aura.agent.engine import (
    _extract_payload_tool_error,
    _format_compact_tool_catalog,
    _select_react_tools,
)
from aura.agent.planner import AgentTaskKind, TaskGoal, _is_deterministic_fast_path
from aura.memory.tools import MemorySearchInput, MemoryToolOutput, _parse_category


def test_fast_path_rejects_compound_intent_prompts() -> None:
    specs = [SimpleNamespace(name="get_system_info", description="OS, CPU, RAM details.")]
    compound = (
        "Inspect this computer's OS version and hardware details, "
        "and also search local memory for 'AURA'. Reply briefly."
    )
    goal = TaskGoal(
        raw_request=compound,
        objective=compound,
        task_kind=AgentTaskKind.TOOL_ACTION,
        requires_tools=True,
        requested_tool_name="get_system_info",
    )
    assert _is_deterministic_fast_path(goal, specs) is False


def test_select_react_tools_strips_negation_stopwords_and_ranks_system_info() -> None:
    specs = [
        SimpleNamespace(
            name="check_system_thermals_and_workload",
            description="Check CPU thermals and active system workload.",
        ),
        SimpleNamespace(
            name="get_system_volume", description="Return current system audio volume."
        ),
        SimpleNamespace(name="manage_display_profiles", description="Adjust display settings."),
        SimpleNamespace(
            name="get_system_info",
            description="Return basic local Windows OS, CPU, RAM total, and uptime details.",
        ),
        SimpleNamespace(
            name="memory_search",
            description="Search approved persistent memories with provenance and scores.",
        ),
        SimpleNamespace(name="memory_propose", description="Propose a memory item for review."),
        SimpleNamespace(name="memory_summarize", description="Summarize approved memories."),
        SimpleNamespace(name="search_files", description="Search local files by name."),
        SimpleNamespace(name="browser_open_tab", description="Open a browser tab."),
        SimpleNamespace(name="browser_navigate", description="Navigate browser tab."),
        SimpleNamespace(name="browser_inspect_page", description="Inspect page DOM."),
        SimpleNamespace(name="browser_interact", description="Interact with web element."),
        SimpleNamespace(name="browser_extract_text", description="Extract page text."),
        SimpleNamespace(name="browser_list_tabs", description="List open browser tabs."),
    ]
    prompt = (
        "Compare this machine's system specs with the current memory notes matching "
        "'project' in two short sentences. Do not change any settings or access external files."
    )
    selected = _select_react_tools(prompt, specs, limit=12)
    names = [s.name for s in selected]
    assert "get_system_info" in names
    assert "memory_search" in names
    assert "search_files" not in names
    assert "manage_display_profiles" not in names
    assert any(n.startswith("browser_") for n in names)


def test_compact_catalog_renders_anyof_and_memory_category_enum() -> None:
    spec = SimpleNamespace(
        name="memory_search",
        description="Search approved persistent memories with provenance and scores.",
        input_schema=MemorySearchInput.model_json_schema(),
    )
    rendered = _format_compact_tool_catalog([spec])
    expected_cat = (
        "category:enum[conversation|episodic|semantic|preference|procedural|project]|null"
    )
    assert expected_cat in rendered
    assert "query:string" in rendered


def test_parse_category_error_lists_valid_values() -> None:
    with pytest.raises(ValueError) as exc_info:
        _parse_category("notes")
    msg = str(exc_info.value)
    assert "notes" in msg
    for cat in ("conversation", "episodic", "semantic", "preference", "procedural", "project"):
        assert cat in msg


def test_extract_payload_tool_error_detects_masked_memory_errors() -> None:
    bad = SimpleNamespace(
        output=MemoryToolOutput(
            allowed=False,
            status="error",
            data={"error": "Unknown memory category 'notes'."},
        ).model_dump()
    )
    good = SimpleNamespace(
        output=MemoryToolOutput(
            allowed=True, status="ok", data={"count": 0, "items": []}
        ).model_dump()
    )
    assert _extract_payload_tool_error(bad) == "Unknown memory category 'notes'."
    assert _extract_payload_tool_error(good) is None


def test_select_react_tools_ignores_quoted_filter_literals() -> None:
    specs = [
        SimpleNamespace(
            name="create_project_structure",
            description="Create a new project folder scaffold on disk.",
        ),
        SimpleNamespace(
            name="get_system_info",
            description="Return local Windows OS, CPU, RAM total, and uptime details.",
        ),
        SimpleNamespace(
            name="memory_search",
            description="Search approved persistent memories with provenance and scores.",
        ),
        SimpleNamespace(
            name="memory_summarize",
            description="Summarize approved memories for a category or project scope.",
        ),
        SimpleNamespace(
            name="get_system_volume",
            description="Return current system audio volume.",
        ),
        SimpleNamespace(
            name="browser_open_tab",
            description="Open a browser tab.",
        ),
    ]
    prompt = (
        "Compare this machine's system specs with the current memory notes "
        "matching 'project' in two short sentences. Do not change any settings "
        "or access external files."
    )
    shortlist = _select_react_tools(prompt, specs, recent_tool_names=(), limit=4)
    names = [s.name for s in shortlist]
    assert "get_system_info" in names
    assert "memory_search" in names
    assert "create_project_structure" not in names[:2]


def test_extract_search_query_handles_apostrophes_and_negations() -> None:
    from aura.agent.planner import TaskInterpreter

    compound = (
        "Inspect this computer's OS version and hardware details, and also search "
        "local memory for 'AURA'. Reply in two brief sentences without changing "
        "any settings or files."
    )
    assert TaskInterpreter._extract_search_query(compound) == "AURA"

    leading_neg = "Without changing any system settings, check CPU thermals."
    lead_q = (TaskInterpreter._extract_search_query(leading_neg) or "").lower()
    assert "without" not in lead_q
    assert "changing" not in lead_q

    trailing_neg = "Check CPU thermals without changing any system settings."
    trail_q = (TaskInterpreter._extract_search_query(trailing_neg) or "").lower()
    assert "without" not in trail_q
    assert "changing" not in trail_q
