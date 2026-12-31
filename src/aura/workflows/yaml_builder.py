"""YAML workflow builder, validator, and compiler onto WorkflowDefinition."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from aura.workflows.contracts import (
    WorkflowDefinition,
    WorkflowFailurePolicy,
    WorkflowStepSpec,
)
from aura.workflows.exceptions import WorkflowGraphError


class YamlWorkflowError(ValueError):
    """Raised when a YAML workflow definition is malformed or invalid."""


@dataclass(frozen=True)
class WorkflowTriggerSpec:
    """Declarative trigger entry in a YAML workflow specification."""

    kind: str
    schedule: str | None = None
    path: str | None = None
    extensions: tuple[str, ...] = ()
    hotkey: str | None = None
    mode: str | None = None


@dataclass(frozen=True)
class WorkflowConditionSpec:
    """Declarative pre-execution condition for a YAML workflow."""

    field: str
    operator: str
    value: Any


@dataclass(frozen=True)
class CompiledYamlWorkflow:
    """Compiled workflow combining DAG definition, triggers, and conditions."""

    definition: WorkflowDefinition
    triggers: tuple[WorkflowTriggerSpec, ...]
    conditions: tuple[WorkflowConditionSpec, ...]
    ai_step_ids: frozenset[str]
    tool_step_ids: frozenset[str]


def _parse_scalar(raw: str) -> Any:
    token = raw.strip()
    if token == "" or token.lower() in {"null", "~"}:
        return None
    if token.lower() == "true":
        return True
    if token.lower() == "false":
        return False
    if (token.startswith('"') and token.endswith('"')) or (
        token.startswith("'") and token.endswith("'")
    ):
        return token[1:-1]
    if token.startswith("[") or token.startswith("{"):
        try:
            return json.loads(token)
        except json.JSONDecodeError:
            return token
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if re.fullmatch(r"-?\d+\.\d+", token):
        return float(token)
    return token


def _parse_simple_yaml(yaml_text: str) -> dict[str, Any]:
    """Parse structured indentation-based workflow YAML without external deps."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise YamlWorkflowError("Workflow YAML content cannot be empty.")

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(0, root)]
    lines = yaml_text.splitlines()

    for idx, raw_line in enumerate(lines, 1):
        stripped_comment = _strip_yaml_comment(raw_line)
        if not stripped_comment.strip():
            continue
        indent = len(stripped_comment) - len(stripped_comment.lstrip(" "))
        content = stripped_comment.strip()

        while len(stack) > 1 and indent < stack[-1][0]:
            stack.pop()

        container = stack[-1][1]

        if content.startswith("- "):
            item_body = content[2:].strip()
            if not isinstance(container, list):
                raise YamlWorkflowError(f"Line {idx}: list item outside list container.")
            if not item_body:
                new_dict: dict[str, Any] = {}
                container.append(new_dict)
                stack.append((indent + 2, new_dict))
            elif ":" in item_body and not item_body.startswith(("http://", "https://")):
                k_part, v_part = item_body.split(":", 1)
                key = k_part.strip()
                val_str = v_part.strip()
                new_dict = {}
                if val_str == "":
                    nested_list: list[Any] = []
                    new_dict[key] = nested_list
                    container.append(new_dict)
                    stack.append((indent + 2, new_dict))
                    stack.append((indent + 2, nested_list))
                else:
                    new_dict[key] = _parse_scalar(val_str)
                    container.append(new_dict)
                    stack.append((indent + 2, new_dict))
            else:
                container.append(_parse_scalar(item_body))
            continue

        if ":" not in content:
            raise YamlWorkflowError(f"Line {idx}: expected 'key: value' mapping, got '{content}'.")

        key_raw, val_raw = content.split(":", 1)
        key = key_raw.strip()
        val_str = val_raw.strip()
        if not key:
            raise YamlWorkflowError(f"Line {idx}: empty key in mapping.")
        if not isinstance(container, dict):
            raise YamlWorkflowError(f"Line {idx}: mapping key '{key}' inside non-mapping.")

        if val_str == "":
            # Peek next non-empty line to decide between list and dict
            next_indent: int | None = None
            next_content = ""
            for lookahead in lines[idx:]:
                clean_la = _strip_yaml_comment(lookahead)
                if clean_la.strip():
                    next_indent = len(clean_la) - len(clean_la.lstrip(" "))
                    next_content = clean_la.strip()
                    break
            if next_indent is not None and next_indent >= indent and next_content.startswith("- "):
                new_list: list[Any] = []
                container[key] = new_list
                stack.append((next_indent, new_list))
            else:
                new_dict = {}
                container[key] = new_dict
                stack.append((indent + 2, new_dict))
        else:
            container[key] = _parse_scalar(val_str)

    return root


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i]
    return line


def evaluate_conditions(
    conditions: tuple[WorkflowConditionSpec, ...],
    context: dict[str, Any],
) -> bool:
    """Evaluate all workflow conditions against execution context."""
    for cond in conditions:
        actual = context.get(cond.field)
        op = cond.operator.lower().strip()
        expected = cond.value
        if op in {"eq", "==", "equals"}:
            if actual != expected:
                return False
        elif op in {"ne", "!="}:
            if actual == expected:
                return False
        elif op in {"in"}:
            if isinstance(expected, (list, tuple, set, frozenset)):
                if actual not in expected:
                    return False
            else:
                return False
        elif op in {"not_in"}:
            if isinstance(expected, (list, tuple, set, frozenset)):
                if actual in expected:
                    return False
            else:
                return False
        elif op in {"gt", ">"}:
            if actual is None:
                return False
            try:
                if not (actual > expected):
                    return False
            except TypeError:
                return False
        elif op in {"lt", "<"}:
            if actual is None:
                return False
            try:
                if not (actual < expected):
                    return False
            except TypeError:
                return False
        elif op in {"truthy", "is_true"}:
            if not bool(actual):
                return False
        else:
            raise YamlWorkflowError(f"Unsupported condition operator: '{cond.operator}'.")
    return True


def compile_workflow_yaml(
    yaml_text: str,
    *,
    ai_tool_name: str = "llm_summarize",
    default_step_resolver: Callable[[str, dict[str, Any]], str] | None = None,
) -> CompiledYamlWorkflow:
    """Parse and compile a YAML workflow into a validated WorkflowDefinition."""
    data = _parse_simple_yaml(yaml_text)
    name = str(data.get("name") or "").strip()
    if not name:
        raise YamlWorkflowError("Workflow YAML requires a non-empty 'name'.")

    workflow_id = str(data.get("id") or data.get("workflow_id") or f"wf-{uuid4().hex[:12]}").strip()
    description = str(data.get("description") or "").strip()

    raw_policy = str(
        data.get("failure_policy") or WorkflowFailurePolicy.SKIP_DEPENDENTS.value
    ).strip()
    try:
        failure_policy = WorkflowFailurePolicy(raw_policy)
    except ValueError as exc:
        raise YamlWorkflowError(f"Invalid failure_policy '{raw_policy}'.") from exc

    require_plan_approval = bool(data.get("require_plan_approval", True))
    raw_tags = data.get("tags")
    if raw_tags is None:
        tags: tuple[str, ...] = ()
    elif isinstance(raw_tags, list):
        tags = tuple(str(t).strip() for t in raw_tags if str(t).strip())
    else:
        raise YamlWorkflowError("'tags' must be a list of strings.")

    raw_triggers = data.get("triggers") or []
    if not isinstance(raw_triggers, list):
        raise YamlWorkflowError("'triggers' must be a list.")
    triggers: list[WorkflowTriggerSpec] = []
    for t_item in raw_triggers:
        if not isinstance(t_item, dict) or not str(t_item.get("kind") or "").strip():
            raise YamlWorkflowError("Each trigger entry must define a non-empty 'kind'.")
        raw_exts = t_item.get("extensions") or []
        exts = tuple(str(e).strip().lower() for e in raw_exts) if isinstance(raw_exts, list) else ()
        triggers.append(
            WorkflowTriggerSpec(
                kind=str(t_item["kind"]).strip(),
                schedule=str(t_item["schedule"]).strip() if t_item.get("schedule") else None,
                path=str(t_item["path"]).strip() if t_item.get("path") else None,
                extensions=exts,
                hotkey=str(t_item["hotkey"]).strip() if t_item.get("hotkey") else None,
                mode=str(t_item["mode"]).strip() if t_item.get("mode") else None,
            )
        )

    raw_conditions = data.get("conditions") or []
    if not isinstance(raw_conditions, list):
        raise YamlWorkflowError("'conditions' must be a list.")
    conditions: list[WorkflowConditionSpec] = []
    for c_item in raw_conditions:
        if not isinstance(c_item, dict):
            raise YamlWorkflowError("Each condition must be a mapping.")
        field_name = str(c_item.get("field") or "").strip()
        operator = str(c_item.get("operator") or "eq").strip()
        if not field_name or "value" not in c_item:
            raise YamlWorkflowError("Each condition requires 'field' and 'value'.")
        conditions.append(
            WorkflowConditionSpec(
                field=field_name,
                operator=operator,
                value=c_item["value"],
            )
        )

    raw_ai_steps = data.get("ai_steps") or []
    raw_tool_actions = data.get("tool_actions") or []
    if not isinstance(raw_ai_steps, list):
        raise YamlWorkflowError("'ai_steps' must be a list.")
    if not isinstance(raw_tool_actions, list):
        raise YamlWorkflowError("'tool_actions' must be a list.")

    compiled_steps: list[WorkflowStepSpec] = []
    ai_step_ids: set[str] = set()
    tool_step_ids: set[str] = set()
    prev_step_id: str | None = None

    for idx, item in enumerate(raw_ai_steps, 1):
        if not isinstance(item, dict):
            raise YamlWorkflowError("Each AI step must be a mapping.")
        step_id = str(item.get("id") or item.get("step_id") or f"ai_{idx}").strip()
        title = str(item.get("title") or item.get("name") or f"AI Step {idx}").strip()
        prompt = str(item.get("prompt") or item.get("instruction") or "").strip()
        if not prompt:
            raise YamlWorkflowError(f"AI step '{step_id}' requires a non-empty 'prompt'.")
        tool_name = str(item.get("tool_name") or ai_tool_name).strip()
        if default_step_resolver is not None:
            tool_name = default_step_resolver(tool_name, item)

        deps = item.get("depends_on")
        if deps is None:
            resolved_deps = (prev_step_id,) if prev_step_id else ()
        elif isinstance(deps, list):
            resolved_deps = tuple(str(d).strip() for d in deps if str(d).strip())
        else:
            raise YamlWorkflowError(f"Step '{step_id}' depends_on must be a list.")

        args = dict(item.get("arguments") or {})
        args.setdefault("prompt", prompt)
        if "sources" in item and isinstance(item["sources"], list):
            args.setdefault("sources", list(item["sources"]))

        compiled_steps.append(
            WorkflowStepSpec(
                step_id=step_id,
                title=title,
                tool_name=tool_name,
                arguments=args,
                depends_on=resolved_deps,
                max_retries=int(item.get("max_retries", 1)),
                retry_delay_seconds=float(item.get("retry_delay_seconds", 0.05)),
                optional=bool(item.get("optional", False)),
            )
        )
        ai_step_ids.add(step_id)
        prev_step_id = step_id

    for idx, item in enumerate(raw_tool_actions, 1):
        if not isinstance(item, dict):
            raise YamlWorkflowError("Each tool action must be a mapping.")
        step_id = str(item.get("id") or item.get("step_id") or f"action_{idx}").strip()
        tool_name = str(item.get("tool") or item.get("tool_name") or "").strip()
        if not tool_name:
            raise YamlWorkflowError(f"Tool action '{step_id}' requires a non-empty 'tool'.")
        title = str(item.get("title") or item.get("name") or f"Action: {tool_name}").strip()

        deps = item.get("depends_on")
        if deps is None:
            resolved_deps = (prev_step_id,) if prev_step_id else ()
        elif isinstance(deps, list):
            resolved_deps = tuple(str(d).strip() for d in deps if str(d).strip())
        else:
            raise YamlWorkflowError(f"Step '{step_id}' depends_on must be a list.")

        args = dict(item.get("arguments") or item.get("args") or {})
        compiled_steps.append(
            WorkflowStepSpec(
                step_id=step_id,
                title=title,
                tool_name=tool_name,
                arguments=args,
                depends_on=resolved_deps,
                max_retries=int(item.get("max_retries", 1)),
                retry_delay_seconds=float(item.get("retry_delay_seconds", 0.05)),
                optional=bool(item.get("optional", False)),
            )
        )
        tool_step_ids.add(step_id)
        prev_step_id = step_id

    if not compiled_steps:
        raise YamlWorkflowError(
            "Workflow YAML must define at least one entry in 'ai_steps' or 'tool_actions'."
        )

    try:
        definition = WorkflowDefinition(
            workflow_id=workflow_id,
            name=name,
            description=description,
            steps=tuple(compiled_steps),
            failure_policy=failure_policy,
            require_plan_approval=require_plan_approval,
            tags=tags,
        )
    except WorkflowGraphError as exc:
        raise YamlWorkflowError(str(exc)) from exc

    return CompiledYamlWorkflow(
        definition=definition,
        triggers=tuple(triggers),
        conditions=tuple(conditions),
        ai_step_ids=frozenset(ai_step_ids),
        tool_step_ids=frozenset(tool_step_ids),
    )
