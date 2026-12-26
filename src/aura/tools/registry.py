"""Central registry for validated AURA tools, metadata, and JSON schemas."""

import inspect
from collections.abc import Collection, Mapping
from typing import Any

from pydantic import BaseModel

from aura.tools.base import (
    Tool,
    build_tool_spec,
    validate_tool_input,
    validate_tool_output,
    validate_tool_schemas,
)
from aura.tools.contracts import (
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
    ToolSpec,
    risk_level_rank,
)
from aura.tools.exceptions import ToolNotFoundError, ToolRegistrationError


class ToolRegistry:
    """Store, inspect, and validate registered tools without executing them."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._specs: dict[str, ToolSpec] = {}
        self._all_specs_cache: tuple[ToolSpec, ...] | None = None

    @property
    def tool_names(self) -> tuple[str, ...]:
        """Return registered tool names in registration order."""
        return tuple(self._tools)

    def has(self, tool_name: str) -> bool:
        """Return whether a tool with the given name is registered."""
        return tool_name in self._tools

    def register(self, tool: Tool) -> None:
        """Validate and register one tool."""
        if not isinstance(tool, Tool):
            raise ToolRegistrationError("Object does not implement the Tool protocol.")

        metadata = tool.metadata
        if not isinstance(metadata, ToolMetadata):
            raise ToolRegistrationError("Tool must expose a valid ToolMetadata instance.")

        if metadata.name in self._tools:
            raise ToolRegistrationError(f"Tool '{metadata.name}' is already registered.")

        validate_tool_schemas(metadata.name, tool.input_model, tool.output_model)

        execute_fn = getattr(tool, "execute", None)
        if not callable(execute_fn) or not inspect.iscoroutinefunction(execute_fn):
            raise ToolRegistrationError(
                f"Tool '{metadata.name}' must implement an async execute() method."
            )

        self._tools[metadata.name] = tool
        self._specs[metadata.name] = build_tool_spec(tool)
        self._all_specs_cache = None

    def unregister(self, tool_name: str) -> None:
        """Remove a registered tool by name."""
        if tool_name not in self._tools:
            raise ToolNotFoundError(tool_name)
        del self._tools[tool_name]
        self._specs.pop(tool_name, None)
        self._all_specs_cache = None

    def get(self, tool_name: str) -> Tool:
        """Return a registered tool or raise ToolNotFoundError."""
        try:
            return self._tools[tool_name]
        except KeyError as exc:
            raise ToolNotFoundError(tool_name) from exc

    def list_metadata(
        self,
        *,
        category: ToolCategory | None = None,
        max_risk: ToolRiskLevel | None = None,
    ) -> tuple[ToolMetadata, ...]:
        """List metadata for registered tools with optional category and risk filters."""
        max_rank = risk_level_rank(max_risk) if max_risk is not None else None
        results: list[ToolMetadata] = []
        for tool in self._tools.values():
            meta = tool.metadata
            if category is not None and meta.category is not category:
                continue
            if max_rank is not None and risk_level_rank(meta.risk_level) > max_rank:
                continue
            results.append(meta)
        return tuple(results)

    def list_specs(
        self,
        *,
        allowed_names: Collection[str] | None = None,
        max_risk: ToolRiskLevel | None = None,
    ) -> tuple[ToolSpec, ...]:
        """Export cached planner-facing ToolSpec JSON schemas for registered tools."""
        if allowed_names is None and max_risk is None:
            if self._all_specs_cache is None:
                self._all_specs_cache = tuple(
                    self._specs.get(name) or build_tool_spec(tool)
                    for name, tool in self._tools.items()
                )
            return self._all_specs_cache

        allowed_set = set(allowed_names) if allowed_names is not None else None
        max_rank = risk_level_rank(max_risk) if max_risk is not None else None
        specs: list[ToolSpec] = []
        for name, tool in self._tools.items():
            if allowed_set is not None and name not in allowed_set:
                continue
            if max_rank is not None and risk_level_rank(tool.metadata.risk_level) > max_rank:
                continue
            spec = self._specs.get(name)
            if spec is None:
                spec = build_tool_spec(tool)
                self._specs[name] = spec
            specs.append(spec)
        return tuple(specs)

    def validate_arguments(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> BaseModel:
        """Validate raw invocation arguments against a registered tool's input schema."""
        tool = self.get(tool_name)
        return validate_tool_input(tool, arguments)

    def validate_result(
        self,
        tool_name: str,
        raw_output: Any,
    ) -> BaseModel:
        """Validate a tool's output against its declared output schema."""
        tool = self.get(tool_name)
        return validate_tool_output(tool, raw_output)
