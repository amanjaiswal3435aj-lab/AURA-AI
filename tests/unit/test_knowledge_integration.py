"""Application, Settings, persistence-across-restart, and policy tests for Phase 9A."""

import logging
from pathlib import Path

import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent import ApprovalDecision, ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolExecutionStatus, ToolInvocationRequest


class _ApproveAll:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="phase9_integration",
        )


def test_settings_parses_knowledge_config_defaults_and_overrides(tmp_path: Path) -> None:
    default_settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    cfg = default_settings.to_knowledge_config()
    assert cfg.chunk_max_chars == 1200
    assert cfg.chunk_overlap_chars == 180
    assert cfg.embedding_dimensions == 256
    assert cfg.enable_image_vision is False

    custom = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        knowledge_chunk_max_chars=900,
        knowledge_chunk_overlap_chars=120,
        knowledge_embedding_dimensions=128,
        knowledge_embedding_model="nomic-embed-text",
        knowledge_enable_image_vision=True,
        knowledge_vision_model="llava",
    )
    custom_cfg = custom.to_knowledge_config()
    assert custom_cfg.chunk_max_chars == 900
    assert custom_cfg.chunk_overlap_chars == 120
    assert custom_cfg.embedding_dimensions == 128
    assert custom_cfg.embedding_model == "nomic-embed-text"
    assert custom_cfg.enable_image_vision is True
    assert custom_cfg.vision_model == "llava"


@pytest.mark.asyncio
async def test_application_wires_knowledge_service_51_tools_and_persists_across_restart(
    tmp_path: Path,
) -> None:
    notes_dir = tmp_path / "approved_kb"
    notes_dir.mkdir()
    (notes_dir / "pkm_notes.md").write_text(
        "# PKM Architecture\n\n"
        "## Hybrid Search\n"
        "AURA combines SQLite FTS5 BM25 keyword scores with cosine semantic scores via RRF.\n",
        encoding="utf-8",
    )

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(notes_dir,),
        knowledge_enable_llm_synthesis=False,
    )

    app1 = Application(settings, logging.getLogger("test.aura.p9.run1"))
    await app1.start()
    try:
        names = {meta.name for meta in app1.tool_registry.list_metadata()}
        assert len(names) == EXPECTED_REGISTERED_TOOL_COUNT
        expected_knowledge_tools = {
            "knowledge_status",
            "knowledge_list_documents",
            "knowledge_search",
            "knowledge_ask",
            "knowledge_summarize_document",
            "knowledge_compare_documents",
            "knowledge_index_directory",
            "knowledge_refresh_index",
            "knowledge_delete_document",
        }
        assert expected_knowledge_tools <= names
        assert app1.knowledge_service.is_started is True

        # Index approved folder through ToolExecutor with approval
        idx_res = await app1.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="knowledge_index_directory",
                arguments={"directory": str(notes_dir)},
            ),
            approval_handler=_ApproveAll(),
        )
        assert idx_res.status is ToolExecutionStatus.SUCCEEDED
        assert idx_res.output["report"]["added"] == 1
    finally:
        await app1.shutdown()

    # Restart Application on same SQLite database and verify index & citations survive
    app2 = Application(settings, logging.getLogger("test.aura.p9.run2"))
    await app2.start()
    try:
        ask_res = await app2.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="knowledge_ask",
                arguments={"question": "How does AURA combine keyword and semantic scores?"},
            )
        )
        assert ask_res.status is ToolExecutionStatus.SUCCEEDED
        result = ask_res.output["result"]
        assert result["grounded"] is True
        assert result["citations"]
        assert result["citations"][0]["relative_path"] == "pkm_notes.md"
        assert "Hybrid Search" in result["citations"][0]["location_label"]

        audits = await app2.audit_repository.list_records(limit=10)
        assert any(rec.tool_name == "knowledge_index_directory" for rec in audits)
        assert any(rec.tool_name == "knowledge_ask" for rec in audits)
    finally:
        await app2.shutdown()
