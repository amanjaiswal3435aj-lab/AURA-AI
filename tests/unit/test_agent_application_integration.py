"""End-to-end integration tests for Phase 5 tools, policy, audit, and Application wiring."""

import json
import logging
from pathlib import Path

import httpx
import pytest

from aura.agent import (
    AgentEngine,
    AgentTaskStatus,
    AuditRepository,
    PolicyEngine,
    StepStatus,
    ToolExecutor,
)
from aura.ai.providers.ollama import OllamaProvider, OllamaProviderConfig
from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState
from aura.tools import (
    ReadTextFileInput,
    ReadTextFileTool,
    SearchFilesInput,
    SearchFilesTool,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolRegistry,
)


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path, **overrides)


@pytest.mark.asyncio
async def test_builtin_filesystem_tools_enforce_approved_boundaries_and_safety(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "notes"
    outside = tmp_path / "private"
    approved.mkdir()
    outside.mkdir()

    py_notes = approved / "python_notes.md"
    py_notes.write_text("# Python Notes\nLists, generators, and asyncio.", encoding="utf-8")
    binary_file = approved / "image.bin"
    binary_file.write_bytes(b"\x00\x01\x02binary")
    secret_file = outside / "secret.txt"
    secret_file.write_text("TOP SECRET", encoding="utf-8")

    search_tool = SearchFilesTool((approved,))
    read_tool = ReadTextFileTool((approved,))

    found = await search_tool.execute(SearchFilesInput(query="Python"))
    assert len(found.matches) == 1
    assert found.matches[0].name == "python_notes.md"
    assert found.matches[0].matched_in == "filename_and_content"

    read_ok = await read_tool.execute(ReadTextFileInput(path=str(py_notes)))
    assert "generators" in read_ok.content
    assert read_ok.truncated is False

    with pytest.raises(ToolExecutionError, match="outside approved directories"):
        await read_tool.execute(ReadTextFileInput(path=str(secret_file)))

    with pytest.raises(ToolExecutionError, match="parent traversal"):
        await read_tool.execute(ReadTextFileInput(path="../private/secret.txt"))

    with pytest.raises(ToolExecutionError, match="binary"):
        await read_tool.execute(ReadTextFileInput(path=str(binary_file)))


def test_settings_parses_approved_directories_from_semicolon_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "notes"
    dir_b = tmp_path / "docs"
    dir_a.mkdir()
    dir_b.mkdir()

    monkeypatch.setenv("AURA_AGENT_APPROVED_DIRECTORIES", f"{dir_a};{dir_b}")
    monkeypatch.setenv("AURA_AGENT_MAX_STEPS_PER_TASK", "8")
    monkeypatch.setenv("AURA_AGENT_MAX_TOOL_CALLS_PER_TASK", "9")

    settings = _make_settings(tmp_path)
    assert settings.agent_approved_directories == (dir_a.resolve(), dir_b.resolve())
    assert settings.to_policy_config().approved_directories == (
        dir_a.resolve(),
        dir_b.resolve(),
    )
    assert settings.to_execution_limits().max_steps_per_task == 8
    assert settings.to_execution_limits().max_tool_calls_per_task == 9


@pytest.mark.asyncio
async def test_application_end_to_end_find_python_notes_and_summarize_with_audit(
    tmp_path: Path,
) -> None:
    notes_dir = tmp_path / "approved_notes"
    notes_dir.mkdir()
    doc1 = notes_dir / "python_decorators.md"
    doc2 = notes_dir / "python_generators.md"
    doc1.write_text(
        "# Python Decorators\nDecorators wrap functions to extend behavior cleanly.",
        encoding="utf-8",
    )
    doc2.write_text(
        "# Python Generators\nGenerators yield values lazily using yield.",
        encoding="utf-8",
    )

    captured_prompts: list[str] = []

    async def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["messages"][-1]["content"])
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": (
                            "Important Python concepts found in your notes:\n"
                            "- Decorators wrap functions cleanly (python_decorators.md).\n"
                            "- Generators yield values lazily (python_generators.md)."
                        )
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 40,
                    "eval_count": 25,
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    settings = _make_settings(
        tmp_path,
        ai_default_model="qwen2.5:3b",
        agent_approved_directories=(notes_dir,),
    )
    logger = logging.getLogger("test.aura.phase5.e2e")
    app = Application(settings, logger)

    assert ToolRegistry in app.registered_service_keys
    assert PolicyEngine in app.registered_service_keys
    assert AuditRepository in app.registered_service_keys
    assert ToolExecutor in app.registered_service_keys
    assert AgentEngine in app.registered_service_keys

    names = app._lifecycle.component_names
    assert names.index("conversation_engine") < names.index("agent_engine")
    assert names.index("agent_engine") < names.index("task_manager")

    app.ai_manager._providers["ollama"] = OllamaProvider(
        OllamaProviderConfig(),
        transport=httpx.MockTransport(ollama_handler),
    )

    await app.start()
    try:
        assert app.state is LifecycleState.RUNNING
        session = await app.session_manager.create_session()
        result = await app.agent_engine.run(
            "Find my Python notes and summarize the important concepts.",
            session_id=session.session_id,
        )

        assert result.status is AgentTaskStatus.COMPLETED
        assert result.tool_calls_used == 3
        assert [step.status for step in result.steps] == [
            StepStatus.SUCCEEDED,
            StepStatus.SUCCEEDED,
            StepStatus.SUCCEEDED,
        ]
        assert str(doc1.resolve()) in result.sources
        assert str(doc2.resolve()) in result.sources
        assert "Decorators" in result.final_response
        assert "Generators" in result.final_response
        assert result.gaps == ()
        assert len(captured_prompts) == 1
        assert "yield values lazily" in captured_prompts[0]

        records = await app.audit_repository.list_records(task_id=result.task_id)
        assert len(records) == 3
        assert all(r.execution_status is ToolExecutionStatus.SUCCEEDED for r in records)
        assert {r.tool_name for r in records} == {"search_files", "read_text_file"}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_application_denies_filesystem_tools_by_default_and_persists_audit(
    tmp_path: Path,
) -> None:
    settings = _make_settings(
        tmp_path,
        agent_use_llm_synthesis=False,
    )
    app = Application(settings, logging.getLogger("test.aura.phase5.deny"))
    await app.start()
    try:
        result = await app.agent_engine.run(
            "Find my Python notes and summarize the important concepts."
        )
        assert result.status is AgentTaskStatus.DENIED
        assert result.sources == ()
        assert any("no approved directories" in gap.lower() for gap in result.gaps)

        audits = await app.audit_repository.list_records(task_id=result.task_id)
        assert len(audits) == 1
        assert audits[0].execution_status is ToolExecutionStatus.DENIED
    finally:
        await app.shutdown()
