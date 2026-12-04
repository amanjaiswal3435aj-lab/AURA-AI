"""Base Tool protocol and helper wrapper enforcing strict Pydantic schemas."""

import inspect
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from aura.tools.contracts import ToolMetadata, ToolSpec
from aura.tools.exceptions import (
    ToolRegistrationError,
    ToolResultValidationError,
    ToolValidationError,
)


@runtime_checkable
class Tool(Protocol):
    """Structural contract implemented by every AURA tool."""

    @property
    def metadata(self) -> ToolMetadata:
        """Return immutable tool metadata."""
        ...

    @property
    def input_model(self) -> type[BaseModel]:
        """Return the strict Pydantic input schema class."""
        ...

    @property
    def output_model(self) -> type[BaseModel]:
        """Return the Pydantic output schema class."""
        ...

    async def execute(self, params: Any) -> BaseModel:
        """Execute the tool with a validated input model instance."""
        ...


def validate_tool_schemas(
    tool_name: str,
    input_model: Any,
    output_model: Any,
) -> None:
    """Verify input and output models are strict Pydantic v2 BaseModel subclasses."""
    if not inspect.isclass(input_model) or not issubclass(input_model, BaseModel):
        raise ToolRegistrationError(
            f"Tool '{tool_name}' input_model must be a Pydantic BaseModel subclass."
        )
    if input_model.model_config.get("extra") != "forbid":
        raise ToolRegistrationError(
            f"Tool '{tool_name}' input_model '{input_model.__name__}' must set "
            "model_config extra='forbid' to reject undeclared parameters."
        )
    if not inspect.isclass(output_model) or not issubclass(output_model, BaseModel):
        raise ToolRegistrationError(
            f"Tool '{tool_name}' output_model must be a Pydantic BaseModel subclass."
        )


def validate_tool_input(
    tool: Tool,
    arguments: Mapping[str, Any],
) -> BaseModel:
    """Validate raw invocation arguments against the tool's strict input_model."""
    if not isinstance(arguments, Mapping):
        raise ToolValidationError(
            f"Tool '{tool.metadata.name}' arguments must be a mapping."
        )
    try:
        return tool.input_model.model_validate(dict(arguments))
    except ValidationError as exc:
        raise ToolValidationError(
            f"Invalid arguments for tool '{tool.metadata.name}': {exc}"
        ) from exc


def validate_tool_output(
    tool: Tool,
    raw_output: Any,
) -> BaseModel:
    """Validate a tool's return value against its declared output_model."""
    if isinstance(raw_output, tool.output_model):
        return raw_output
    if isinstance(raw_output, Mapping):
        try:
            return tool.output_model.model_validate(dict(raw_output))
        except ValidationError as exc:
            raise ToolResultValidationError(
                f"Output validation failed for tool '{tool.metadata.name}': {exc}"
            ) from exc
    raise ToolResultValidationError(
        f"Tool '{tool.metadata.name}' must return '{tool.output_model.__name__}', "
        f"got {type(raw_output).__name__}."
    )


def build_tool_spec(tool: Tool) -> ToolSpec:
    """Export a planner-facing JSON Schema descriptor for a tool."""
    meta = tool.metadata
    return ToolSpec(
        name=meta.name,
        description=meta.description,
        category=meta.category,
        risk_level=meta.risk_level,
        side_effects=meta.side_effects,
        idempotent=meta.idempotent,
        input_schema=tool.input_model.model_json_schema(),
        output_schema=tool.output_model.model_json_schema(),
    )


class BaseTool[InputModelT: BaseModel, OutputModelT: BaseModel](ABC):
    """Convenient abstract base class for typed async AURA tools."""

    @property
    @abstractmethod
    def metadata(self) -> ToolMetadata:
        """Return immutable tool metadata."""

    @property
    @abstractmethod
    def input_model(self) -> type[InputModelT]:
        """Return strict Pydantic input schema class."""

    @property
    @abstractmethod
    def output_model(self) -> type[OutputModelT]:
        """Return Pydantic output schema class."""

    @abstractmethod
    async def execute(self, params: InputModelT) -> OutputModelT:
        """Execute the tool with validated parameters."""


class FunctionTool[InputModelT: BaseModel, OutputModelT: BaseModel](
    BaseTool[InputModelT, OutputModelT]
):
    """Wrap an async coroutine function as a strictly typed Tool."""

    def __init__(
        self,
        *,
        metadata: ToolMetadata,
        input_model: type[InputModelT],
        output_model: type[OutputModelT],
        handler: Callable[[InputModelT], Awaitable[OutputModelT]],
    ) -> None:
        if not isinstance(metadata, ToolMetadata):
            raise ToolRegistrationError("FunctionTool requires a ToolMetadata instance.")
        validate_tool_schemas(metadata.name, input_model, output_model)
        if not callable(handler) or not inspect.iscoroutinefunction(handler):
            raise ToolRegistrationError(
                f"FunctionTool '{metadata.name}' handler must be an async function."
            )

        self._metadata = metadata
        self._input_model = input_model
        self._output_model = output_model
        self._handler = handler

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[InputModelT]:
        return self._input_model

    @property
    def output_model(self) -> type[OutputModelT]:
        return self._output_model

    async def execute(self, params: InputModelT) -> OutputModelT:
        return await self._handler(params)
