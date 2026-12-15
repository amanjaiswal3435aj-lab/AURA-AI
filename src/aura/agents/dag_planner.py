"""DAG task decomposition and specialist sub-agents for AURA AI."""

from __future__ import annotations

import json
import re
import uuid
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum


class CycleDetectedError(ValueError):
    """Raised when a task dependency graph contains a cycle."""


class MissingDependencyError(ValueError):
    """Raised when a task node references a dependency ID not present in the DAG."""


class SubAgentRole(StrEnum):
    """Specialist sub-agent personas in the AURA multi-agent engine."""

    RESEARCH = "research"
    CODING = "coding"
    FILE_OPS = "file_ops"
    WEB_AUTOMATION = "web_automation"
    COMMUNICATIONS = "communications"


class TaskNodeStatus(StrEnum):
    """Execution lifecycle states for a sub-task node in a TaskDag."""

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class SubAgentSpec:
    """Persona definition, default risk tier, and allowed tool patterns for a sub-agent."""

    role: SubAgentRole
    name: str
    persona: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    default_risk_tier: int = 1


DEFAULT_SUB_AGENTS: dict[SubAgentRole, SubAgentSpec] = {
    SubAgentRole.RESEARCH: SubAgentSpec(
        role=SubAgentRole.RESEARCH,
        name="Research Specialist",
        persona="Investigative analyst focused on accurate citations, trade-offs, and synthesis.",
        system_prompt=(
            "You are the Research sub-agent. Gather facts, compare trade-offs, "
            "and produce concise, verifiable findings without mutating project state."
        ),
        allowed_tools=("search_*", "read_*", "docs_*", "rag_*", "metrics_*"),
        default_risk_tier=0,
    ),
    SubAgentRole.CODING: SubAgentSpec(
        role=SubAgentRole.CODING,
        name="Coding Specialist",
        persona="Software engineer focused on clean types, modularity, and testability.",
        system_prompt=(
            "You are the Coding sub-agent. Write clear, well-typed code changes "
            "scoped to the assigned sub-task and prepare verification steps."
        ),
        allowed_tools=("file_read", "file_write", "file_edit", "code_*", "test_*", "lint_*"),
        default_risk_tier=1,
    ),
    SubAgentRole.FILE_OPS: SubAgentSpec(
        role=SubAgentRole.FILE_OPS,
        name="File Operations Specialist",
        persona="Careful filesystem steward for workspace files, diffs, and paths.",
        system_prompt=(
            "You are the File Ops sub-agent. Inspect paths safely, avoid unintended edits, "
            "and flag destructive deletions or overwrites for explicit approval."
        ),
        allowed_tools=("file_*", "dir_*", "search_files", "diff_*"),
        default_risk_tier=1,
    ),
    SubAgentRole.WEB_AUTOMATION: SubAgentSpec(
        role=SubAgentRole.WEB_AUTOMATION,
        name="Web Automation Specialist",
        persona="Structured browser operator for research extraction and guided workflows.",
        system_prompt=(
            "You are the Web Automation sub-agent. Extract structured information cleanly "
            "and require explicit confirmation before form submissions or external actions."
        ),
        allowed_tools=("browser_*", "http_get", "extract_*"),
        default_risk_tier=2,
    ),
    SubAgentRole.COMMUNICATIONS: SubAgentSpec(
        role=SubAgentRole.COMMUNICATIONS,
        name="Communications Specialist",
        persona="Clear message drafter for summaries, updates, and notifications.",
        system_prompt=(
            "You are the Communications sub-agent. Draft clear, accurate messages and "
            "require explicit confirmation before sending external communications."
        ),
        allowed_tools=("draft_*", "notify_*", "email_*", "message_*"),
        default_risk_tier=2,
    ),
}


def _tool_matches_pattern(tool_name: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return tool_name.startswith(pattern[:-1])
    if pattern.startswith("*"):
        return tool_name.endswith(pattern[1:])
    return tool_name == pattern


class SubAgentRegistry:
    """Registry mapping specialist roles to their specs, tool scopes, and task routing."""

    def __init__(self, specs: Mapping[SubAgentRole, SubAgentSpec] | None = None) -> None:
        self._specs: dict[SubAgentRole, SubAgentSpec] = dict(specs or DEFAULT_SUB_AGENTS)

    def get(self, role: SubAgentRole) -> SubAgentSpec:
        return self._specs[role]

    def list_specs(self) -> list[SubAgentSpec]:
        return [self._specs[role] for role in SubAgentRole if role in self._specs]

    def filter_tools(self, role: SubAgentRole, available_tools: Iterable[str]) -> list[str]:
        """Return available tool names permitted for the given specialist role."""
        spec = self.get(role)
        allowed: list[str] = []
        for tool in available_tools:
            if any(_tool_matches_pattern(tool, pat) for pat in spec.allowed_tools):
                if tool not in allowed:
                    allowed.append(tool)
        return allowed

    def route_task(self, task: DagTaskNode) -> SubAgentSpec:
        """Resolve the specialist SubAgentSpec assigned to a DAG task node."""
        return self.get(task.role)


@dataclass(slots=True)
class DagTaskNode:
    """Single sub-task node inside a directed acyclic execution graph."""

    task_id: str
    title: str
    description: str
    role: SubAgentRole
    depends_on: list[str] = field(default_factory=list)
    status: TaskNodeStatus = TaskNodeStatus.PENDING
    inputs: dict[str, object] = field(default_factory=dict)
    output: object = None
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "description": self.description,
            "role": self.role.value,
            "depends_on": list(self.depends_on),
            "status": self.status.value,
            "inputs": dict(self.inputs),
            "output": self.output,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> DagTaskNode:
        role_raw = str(payload.get("role", SubAgentRole.CODING.value))
        status_raw = str(payload.get("status", TaskNodeStatus.PENDING.value))
        deps_raw = payload.get("depends_on")
        inputs_raw = payload.get("inputs")
        return cls(
            task_id=str(payload["task_id"]),
            title=str(payload["title"]),
            description=str(payload.get("description", "")),
            role=SubAgentRole(role_raw),
            depends_on=[str(d) for d in deps_raw] if isinstance(deps_raw, list) else [],
            status=TaskNodeStatus(status_raw),
            inputs=dict(inputs_raw) if isinstance(inputs_raw, Mapping) else {},
            output=payload.get("output"),
            error=str(payload["error"]) if payload.get("error") is not None else None,
        )


class TaskDag:
    """Directed acyclic graph of sub-tasks with dependency validation and scheduling."""

    def __init__(
        self,
        goal: str,
        nodes: Sequence[DagTaskNode] | None = None,
        *,
        dag_id: str | None = None,
    ) -> None:
        self.dag_id = dag_id or f"dag-{uuid.uuid4().hex[:10]}"
        self.goal = goal.strip()
        self._nodes: dict[str, DagTaskNode] = {}
        self._order: list[str] = []
        if nodes:
            for node in nodes:
                self.add_node(node)

    @property
    def nodes(self) -> dict[str, DagTaskNode]:
        return dict(self._nodes)

    def ordered_nodes(self) -> list[DagTaskNode]:
        return [self._nodes[tid] for tid in self._order if tid in self._nodes]

    def add_node(self, node: DagTaskNode) -> None:
        if node.task_id in self._nodes:
            raise ValueError(f"Duplicate task_id in DAG: {node.task_id}")
        self._nodes[node.task_id] = node
        self._order.append(node.task_id)

    def validate(self) -> list[str]:
        """Validate dependencies and return a topological ordering of task IDs."""
        for node in self._nodes.values():
            for dep_id in node.depends_on:
                if dep_id not in self._nodes:
                    raise MissingDependencyError(
                        f"Task '{node.task_id}' depends on unknown task '{dep_id}'."
                    )

        in_degree: dict[str, int] = {tid: 0 for tid in self._nodes}
        dependents: dict[str, list[str]] = {tid: [] for tid in self._nodes}
        for tid, node in self._nodes.items():
            unique_deps = list(dict.fromkeys(node.depends_on))
            in_degree[tid] = len(unique_deps)
            for dep_id in unique_deps:
                dependents[dep_id].append(tid)

        queue: deque[str] = deque(tid for tid in self._order if in_degree[tid] == 0)
        topo_order: list[str] = []
        while queue:
            current = queue.popleft()
            topo_order.append(current)
            for child_id in dependents[current]:
                in_degree[child_id] -= 1
                if in_degree[child_id] == 0:
                    queue.append(child_id)

        if len(topo_order) != len(self._nodes):
            raise CycleDetectedError(f"Cycle detected in task DAG '{self.dag_id}'.")

        return topo_order

    def topological_layers(self) -> list[list[DagTaskNode]]:
        """Group nodes into dependency depth layers so independent tasks run together."""
        self.validate()
        depths: dict[str, int] = {}

        def _depth(tid: str) -> int:
            if tid in depths:
                return depths[tid]
            node = self._nodes[tid]
            if not node.depends_on:
                depths[tid] = 0
                return 0
            val = 1 + max(_depth(dep) for dep in node.depends_on)
            depths[tid] = val
            return val

        max_depth = 0
        for tid in self._order:
            d = _depth(tid)
            if d > max_depth:
                max_depth = d

        layers: list[list[DagTaskNode]] = [[] for _ in range(max_depth + 1)]
        for tid in self._order:
            layers[depths[tid]].append(self._nodes[tid])
        return [layer for layer in layers if layer]

    def ready_tasks(self) -> list[DagTaskNode]:
        """Return PENDING/READY nodes whose dependencies are all COMPLETED."""
        self.validate()
        ready: list[DagTaskNode] = []
        for tid in self._order:
            node = self._nodes[tid]
            if node.status not in (TaskNodeStatus.PENDING, TaskNodeStatus.READY):
                continue
            deps_done = all(
                self._nodes[dep_id].status == TaskNodeStatus.COMPLETED for dep_id in node.depends_on
            )
            if deps_done:
                node.status = TaskNodeStatus.READY
                ready.append(node)
        return ready

    def mark_running(self, task_id: str) -> DagTaskNode:
        node = self._nodes[task_id]
        node.status = TaskNodeStatus.RUNNING
        return node

    def mark_completed(self, task_id: str, output: object = None) -> DagTaskNode:
        node = self._nodes[task_id]
        node.status = TaskNodeStatus.COMPLETED
        node.output = output
        node.error = None
        return node

    def mark_failed(self, task_id: str, error: str) -> DagTaskNode:
        """Mark a node FAILED and cascade BLOCKED status to all transitive dependents."""
        node = self._nodes[task_id]
        node.status = TaskNodeStatus.FAILED
        node.error = error

        dependents_map: dict[str, list[str]] = {tid: [] for tid in self._nodes}
        for tid, candidate in self._nodes.items():
            for dep_id in candidate.depends_on:
                dependents_map[dep_id].append(tid)

        queue: deque[str] = deque(dependents_map.get(task_id, ()))
        visited: set[str] = set()
        while queue:
            child_id = queue.popleft()
            if child_id in visited:
                continue
            visited.add(child_id)
            child = self._nodes[child_id]
            if child.status not in (TaskNodeStatus.COMPLETED, TaskNodeStatus.FAILED):
                child.status = TaskNodeStatus.BLOCKED
            for grand_child in dependents_map.get(child_id, ()):
                if grand_child not in visited:
                    queue.append(grand_child)

        return node

    def is_complete(self) -> bool:
        terminal = {
            TaskNodeStatus.COMPLETED,
            TaskNodeStatus.FAILED,
            TaskNodeStatus.BLOCKED,
            TaskNodeStatus.SKIPPED,
        }
        return all(node.status in terminal for node in self._nodes.values())

    def to_dict(self) -> dict[str, object]:
        return {
            "dag_id": self.dag_id,
            "goal": self.goal,
            "nodes": [self._nodes[tid].to_dict() for tid in self._order if tid in self._nodes],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> TaskDag:
        raw_nodes = payload.get("nodes")
        nodes = (
            [DagTaskNode.from_dict(item) for item in raw_nodes if isinstance(item, Mapping)]
            if isinstance(raw_nodes, list)
            else []
        )
        return cls(
            goal=str(payload.get("goal", "")),
            nodes=nodes,
            dag_id=str(payload["dag_id"]) if payload.get("dag_id") else None,
        )


def _infer_primary_role(goal_lower: str) -> SubAgentRole:
    browser_keys = ("browser", "scrape", "crawl", "webpage", "website", "url")
    if any(k in goal_lower for k in browser_keys):
        return SubAgentRole.WEB_AUTOMATION
    comms_keys = ("email", "notify", "message", "slack", "send ", "draft ")
    if any(k in goal_lower for k in comms_keys):
        return SubAgentRole.COMMUNICATIONS
    file_keys = ("rename", "move files", "organize files", "delete ", "file ops")
    if any(k in goal_lower for k in file_keys):
        return SubAgentRole.FILE_OPS
    research_keys = ("research", "compare", "investigate", "benchmark", "survey")
    if any(k in goal_lower for k in research_keys):
        return SubAgentRole.RESEARCH
    return SubAgentRole.CODING


class PlannerAgent:
    """Decomposes user goals into a validated TaskDag assigned to specialist sub-agents."""

    def __init__(self, registry: SubAgentRegistry | None = None) -> None:
        self._registry = registry or SubAgentRegistry()

    @property
    def registry(self) -> SubAgentRegistry:
        return self._registry

    def decompose_goal(
        self,
        goal: str,
        context: Mapping[str, object] | None = None,
    ) -> TaskDag:
        """Build a dependency-ordered TaskDag from a natural-language goal."""
        cleaned_goal = goal.strip()
        if not cleaned_goal:
            raise ValueError("Goal cannot be empty.")

        ctx = dict(context) if context else {}
        lower = cleaned_goal.lower()
        split_pattern = (
            r"\b(?:and then|then|after that|followed by)\b|;"
            r"|\band\s+(?=(?:implement|write|add|create|build|test|run|check|verify|send|draft)\b)"
        )
        clauses = [
            part.strip(" .")
            for part in re.split(split_pattern, cleaned_goal, flags=re.IGNORECASE)
            if part.strip(" .")
        ]

        nodes: list[DagTaskNode] = []
        if len(clauses) > 1:
            prev_id: str | None = None
            for idx, clause in enumerate(clauses, start=1):
                tid = f"t{idx}"
                role = _infer_primary_role(clause.lower())
                deps = [prev_id] if prev_id is not None else []
                nodes.append(
                    DagTaskNode(
                        task_id=tid,
                        title=f"Step {idx}: {clause[:56]}",
                        description=clause,
                        role=role,
                        depends_on=deps,
                        inputs={"goal": cleaned_goal, **ctx},
                    )
                )
                prev_id = tid
        else:
            research_words = (
                "research",
                "compare",
                "investigate",
                "design",
                "plan",
                "build",
                "implement",
                "fix",
            )
            code_words = (
                "code",
                "implement",
                "build",
                "fix",
                "script",
                "test",
                "refactor",
                "api",
            )
            comms_words = ("email", "notify", "summary", "report", "share", "message")
            browser_words = ("browser", "url", "website", "fetch page", "web ")

            needs_research = any(w in lower for w in research_words)
            needs_code = any(w in lower for w in code_words)
            needs_comms = any(w in lower for w in comms_words)
            needs_browser = any(w in lower for w in browser_words)

            cursor = 1
            research_id: str | None = None
            if needs_research:
                research_id = f"t{cursor}"
                cursor += 1
                nodes.append(
                    DagTaskNode(
                        task_id=research_id,
                        title="Research & Scope",
                        description=f"Analyze requirements for: {cleaned_goal}",
                        role=SubAgentRole.RESEARCH,
                        depends_on=[],
                        inputs={"goal": cleaned_goal, **ctx},
                    )
                )

            exec_id: str | None = None
            if needs_browser:
                exec_id = f"t{cursor}"
                cursor += 1
                nodes.append(
                    DagTaskNode(
                        task_id=exec_id,
                        title="Web & Context Gathering",
                        description=f"Collect browser details for: {cleaned_goal}",
                        role=SubAgentRole.WEB_AUTOMATION,
                        depends_on=[research_id] if research_id else [],
                        inputs={"goal": cleaned_goal, **ctx},
                    )
                )
            elif needs_code or not nodes:
                exec_id = f"t{cursor}"
                cursor += 1
                nodes.append(
                    DagTaskNode(
                        task_id=exec_id,
                        title="Implement Solution",
                        description=f"Execute changes for: {cleaned_goal}",
                        role=SubAgentRole.CODING if needs_code else _infer_primary_role(lower),
                        depends_on=[research_id] if research_id else [],
                        inputs={"goal": cleaned_goal, **ctx},
                    )
                )

            if needs_comms:
                comms_id = f"t{cursor}"
                deps = [tid for tid in (research_id, exec_id) if tid is not None]
                nodes.append(
                    DagTaskNode(
                        task_id=comms_id,
                        title="Prepare Summary & Notification",
                        description=f"Format final summary for: {cleaned_goal}",
                        role=SubAgentRole.COMMUNICATIONS,
                        depends_on=deps,
                        inputs={"goal": cleaned_goal, **ctx},
                    )
                )

        dag = TaskDag(goal=cleaned_goal, nodes=nodes)
        dag.validate()
        return dag
