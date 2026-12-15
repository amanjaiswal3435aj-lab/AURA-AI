"""Unit tests for Slice 2.1: DAG Planner and Specialist Sub-Agents."""

from __future__ import annotations

import pytest

from aura.agents.dag_planner import (
    CycleDetectedError,
    DagTaskNode,
    MissingDependencyError,
    PlannerAgent,
    SubAgentRegistry,
    SubAgentRole,
    TaskDag,
    TaskNodeStatus,
)


def test_sub_agent_registry_roles_and_tool_scoping() -> None:
    registry = SubAgentRegistry()
    roles = {spec.role for spec in registry.list_specs()}
    assert roles == {
        SubAgentRole.RESEARCH,
        SubAgentRole.CODING,
        SubAgentRole.FILE_OPS,
        SubAgentRole.WEB_AUTOMATION,
        SubAgentRole.COMMUNICATIONS,
    }

    coding_tools = registry.filter_tools(
        SubAgentRole.CODING,
        ["file_read", "file_write", "browser_click", "email_send", "test_runner"],
    )
    assert coding_tools == ["file_read", "file_write", "test_runner"]
    assert registry.get(SubAgentRole.RESEARCH).default_risk_tier == 0
    assert registry.get(SubAgentRole.WEB_AUTOMATION).default_risk_tier == 2


def test_task_dag_scheduling_failure_cascade_and_serialization() -> None:
    n1 = DagTaskNode("n1", "Gather docs", "Read specs", SubAgentRole.RESEARCH)
    n2 = DagTaskNode(
        "n2", "Write module", "Implement feature", SubAgentRole.CODING, depends_on=["n1"]
    )
    n3 = DagTaskNode("n3", "Write tests", "Add unit tests", SubAgentRole.CODING, depends_on=["n1"])
    n4 = DagTaskNode(
        "n4",
        "Draft summary",
        "Summarize output",
        SubAgentRole.COMMUNICATIONS,
        depends_on=["n2", "n3"],
    )

    dag = TaskDag("Build feature", [n1, n2, n3, n4])
    layers = dag.topological_layers()
    assert [[node.task_id for node in layer] for layer in layers] == [
        ["n1"],
        ["n2", "n3"],
        ["n4"],
    ]

    assert [node.task_id for node in dag.ready_tasks()] == ["n1"]
    dag.mark_running("n1")
    dag.mark_completed("n1", output={"notes": "ok"})

    parallel_ready = [node.task_id for node in dag.ready_tasks()]
    assert parallel_ready == ["n2", "n3"]

    dag.mark_failed("n2", error="SyntaxError")
    assert dag.nodes["n2"].status == TaskNodeStatus.FAILED
    assert dag.nodes["n4"].status == TaskNodeStatus.BLOCKED

    restored = TaskDag.from_dict(dag.to_dict())
    assert restored.dag_id == dag.dag_id
    assert restored.nodes["n4"].status == TaskNodeStatus.BLOCKED


def test_task_dag_detects_cycles_and_missing_dependencies() -> None:
    a = DagTaskNode("a", "A", "Step A", SubAgentRole.CODING, depends_on=["b"])
    b = DagTaskNode("b", "B", "Step B", SubAgentRole.CODING, depends_on=["a"])
    cyclic = TaskDag("Cycle goal", [a, b])
    with pytest.raises(CycleDetectedError):
        cyclic.validate()

    bad = TaskDag(
        "Missing dep",
        [DagTaskNode("x", "X", "Step X", SubAgentRole.FILE_OPS, depends_on=["missing_id"])],
    )
    with pytest.raises(MissingDependencyError):
        bad.validate()


def test_planner_agent_decomposes_multi_step_goals() -> None:
    planner = PlannerAgent()
    dag = planner.decompose_goal(
        "Research FastAPI rate limiting and then implement middleware and write unit tests",
        context={"project": "AURA AI"},
    )
    topo = dag.validate()
    assert len(topo) >= 3
    assert dag.nodes[topo[0]].role == SubAgentRole.RESEARCH
    assert dag.nodes[topo[0]].inputs["project"] == "AURA AI"
    for idx in range(1, len(topo)):
        assert topo[idx - 1] in dag.nodes[topo[idx]].depends_on
