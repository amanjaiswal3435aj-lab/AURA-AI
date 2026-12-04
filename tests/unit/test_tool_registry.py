"""Unit tests for ToolRegistry, ToolMetadata, strict input schemas, and output validation."""

import pytest
from pydantic import BaseModel, Field, ValidationError

from aura.tools import (
    FunctionTool,
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolNotFoundError,
    ToolRegistrationError,
    ToolRegistry,
    ToolResultValidationError,
    ToolRiskLevel,
    ToolValidationError,
)


class _SearchInput(StrictToolModel):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=50)


class _SearchOutput(StrictToolModel):
    matches: tuple[str, ...]


class _NonStrictInput(BaseModel):
    query: str


async def _search_handler(params: _SearchInput) -> _SearchOutput:
    return _SearchOutput(matches=(f"note:{params.query}",))


def _make_search_tool(
    name: str = "search_notes",
    risk: ToolRiskLevel = ToolRiskLevel.READ_ONLY,
    category: ToolCategory = ToolCategory.FILESYSTEM,
) -> FunctionTool[_SearchInput, _SearchOutput]:
    return FunctionTool(
        metadata=ToolMetadata(
            name=name,
            description="Search approved directories for matching notes.",
            category=category,
            risk_level=risk,
            side_effects=risk is not ToolRiskLevel.READ_ONLY,
        ),
        input_model=_SearchInput,
        output_model=_SearchOutput,
        handler=_search_handler,
    )


@pytest.mark.parametrize("bad_name", ["A", "UpperCase", "has space", "1starts_digit", "a/b"])
def test_tool_metadata_rejects_invalid_names(bad_name: str) -> None:
    with pytest.raises(ValidationError):
        ToolMetadata(name=bad_name, description="Valid description text.")


def test_registry_enforces_strict_extra_forbid_input_schema() -> None:
    async def bad_handler(params: _NonStrictInput) -> _SearchOutput:
        return _SearchOutput(matches=(params.query,))

    with pytest.raises(ToolRegistrationError, match="extra='forbid'"):
        FunctionTool(
            metadata=ToolMetadata(
                name="unsafe_tool",
                description="Tool missing extra forbid on input schema.",
            ),
            input_model=_NonStrictInput,
            output_model=_SearchOutput,
            handler=bad_handler,
        )


def test_registry_rejects_sync_handler_and_duplicate_names() -> None:
    def sync_handler(params: _SearchInput) -> _SearchOutput:
        return _SearchOutput(matches=(params.query,))

    with pytest.raises(ToolRegistrationError, match="async function"):
        FunctionTool(
            metadata=ToolMetadata(name="sync_tool", description="Sync handler test."),
            input_model=_SearchInput,
            output_model=_SearchOutput,
            handler=sync_handler,  # type: ignore[arg-type]
        )

    registry = ToolRegistry()
    registry.register(_make_search_tool("search_notes"))

    with pytest.raises(ToolRegistrationError, match="already registered"):
        registry.register(_make_search_tool("search_notes"))


def test_registry_validates_strict_arguments_and_rejects_unknown_fields() -> None:
    registry = ToolRegistry()
    registry.register(_make_search_tool("search_notes"))

    validated = registry.validate_arguments("search_notes", {"query": "Python", "limit": 3})
    assert isinstance(validated, _SearchInput)
    assert validated.query == "Python"
    assert validated.limit == 3

    # Unknown/undeclared fields from a model must be rejected strictly.
    with pytest.raises(ToolValidationError, match="search_notes"):
        registry.validate_arguments(
            "search_notes",
            {"query": "Python", "shell_cmd": "rm -rf /"},
        )

    with pytest.raises(ToolValidationError):
        registry.validate_arguments("search_notes", {"query": "", "limit": 100})

    with pytest.raises(ToolNotFoundError):
        registry.validate_arguments("missing_tool", {})


def test_registry_validates_tool_results_strictly() -> None:
    registry = ToolRegistry()
    registry.register(_make_search_tool("search_notes"))

    ok_model = registry.validate_result("search_notes", _SearchOutput(matches=("a.md",)))
    assert isinstance(ok_model, _SearchOutput)

    ok_dict = registry.validate_result("search_notes", {"matches": ["b.md"]})
    assert isinstance(ok_dict, _SearchOutput)
    assert ok_dict.matches == ("b.md",)

    with pytest.raises(ToolResultValidationError):
        registry.validate_result("search_notes", {"unexpected": True})

    with pytest.raises(ToolResultValidationError):
        registry.validate_result("search_notes", "raw string output")


def test_registry_filters_metadata_and_exports_json_schemas() -> None:
    registry = ToolRegistry()
    registry.register(_make_search_tool("search_notes", ToolRiskLevel.READ_ONLY))
    registry.register(
        _make_search_tool(
            "delete_file",
            ToolRiskLevel.DESTRUCTIVE,
            ToolCategory.FILESYSTEM,
        )
    )
    registry.register(
        _make_search_tool(
            "summarize_topic",
            ToolRiskLevel.READ_ONLY,
            ToolCategory.KNOWLEDGE,
        )
    )

    read_only = registry.list_metadata(max_risk=ToolRiskLevel.READ_ONLY)
    assert [m.name for m in read_only] == ["search_notes", "summarize_topic"]

    knowledge = registry.list_metadata(category=ToolCategory.KNOWLEDGE)
    assert [m.name for m in knowledge] == ["summarize_topic"]

    specs = registry.list_specs(max_risk=ToolRiskLevel.READ_ONLY)
    assert len(specs) == 2
    assert specs[0].input_schema["additionalProperties"] is False
    assert "query" in specs[0].input_schema["properties"]

    registry.unregister("delete_file")
    assert not registry.has("delete_file")
    with pytest.raises(ToolNotFoundError):
        registry.unregister("delete_file")
