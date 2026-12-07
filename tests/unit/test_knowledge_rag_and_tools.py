"""End-to-end tests for PKM indexing, hybrid search, RAG citations, privacy guard, and 9 tools."""

from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.ai import (
    AIProviderManager,
    GenerationRequest,
    GenerationResponse,
    ModelMetadata,
    ProviderCapabilities,
)
from aura.knowledge import KnowledgeConfig, KnowledgeService, SearchMode
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    create_knowledge_tools,
)


class _ApproveAllHandler:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="pytest_user",
        )


class _StubRemoteProvider:
    def __init__(self) -> None:
        self.called = False

    @property
    def provider_id(self) -> str:
        return "openai_compatible"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            text_generation=True,
            streaming=False,
            structured_output=False,
            model_listing=False,
        )

    @property
    def is_initialized(self) -> bool:
        return True

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.called = True
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content="Remote answer [S1]",
        )

    async def stream(self, request: GenerationRequest) -> Any:
        raise NotImplementedError

    async def generate_structured(self, request: Any) -> Any:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_knowledge_index_search_rag_summarize_compare_refresh_and_delete(
    tmp_path: Path,
) -> None:
    docs_dir = tmp_path / "my_docs"
    docs_dir.mkdir()

    (docs_dir / "algorithms.md").write_text(
        "# Data Structures\n\n"
        "## AVL Trees\n"
        "An AVL tree keeps the balance factor of every node in {-1, 0, +1} using rotations.\n\n"
        "## Binary Search Trees\n"
        "In-order traversal of a binary search tree visits keys in ascending sorted order.\n",
        encoding="utf-8",
    )
    (docs_dir / "networking.md").write_text(
        "# Computer Networks\n\n"
        "## Transport Layer\n"
        "TCP provides reliable ordered delivery with congestion control and three-way handshake.\n"
        "An AVL tree is not used in TCP congestion control, unlike balanced data structures.\n",
        encoding="utf-8",
    )
    (docs_dir / "solver.py").write_text(
        '"""PDE utilities."""\n\n'
        "def solve_lagrange_pde(p_coeff: float, q_coeff: float) -> str:\n"
        '    """Compute auxiliary equation ratios for Lagrange linear PDEs."""\n'
        '    return f"dx/{p_coeff} = dy/{q_coeff}"\n',
        encoding="utf-8",
    )
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Deadlines"
    ws.append(["Course", "Task", "DueDate"])
    ws.append(["Engineering Math", "Lagrange PDE Assignment", "2026-12-15"])
    wb.save(str(docs_dir / "schedule.xlsx"))

    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "pkm.db"))
    await db.start()
    service = KnowledgeService(
        db,
        KnowledgeConfig(enable_llm_synthesis=False),
        approved_directories=(docs_dir,),
    )
    await service.start()

    try:
        # 1. Index directory
        report = await service.index_directory(docs_dir)
        assert report.scanned == 4
        assert report.added == 4
        assert report.errors == ()

        stats = await service.get_stats()
        assert stats.document_count == 4
        assert stats.chunk_count >= 5
        assert stats.formats["markdown"] == 2
        assert stats.formats["python"] == 1
        assert stats.formats["xlsx"] == 1

        # 2. Keyword, semantic, and hybrid search
        kw_hits = await service.search("balance factor rotations", mode=SearchMode.KEYWORD)
        assert kw_hits
        assert kw_hits[0].relative_path == "algorithms.md"
        assert "AVL Trees" in kw_hits[0].location_label

        sem_hits = await service.search("Lagrange PDE auxiliary equation", mode=SearchMode.SEMANTIC)
        assert sem_hits
        assert any(h.relative_path == "solver.py" for h in sem_hits)

        hyb_hits = await service.search(
            "Lagrange PDE Assignment 2026-12-15", mode=SearchMode.HYBRID
        )
        assert hyb_hits
        assert any(
            h.relative_path == "schedule.xlsx" and "Deadlines" in h.location_label for h in hyb_hits
        )

        # 3. Grounded Q&A with exact file and location citations
        qa = await service.ask("What balance factor does an AVL tree maintain?")
        assert qa.grounded is True
        assert qa.citations
        assert qa.citations[0].relative_path == "algorithms.md"
        assert "AVL Trees" in qa.citations[0].location_label
        assert "algorithms.md" in qa.answer

        # 4. Honest ungrounded response when nothing matches
        miss = await service.ask("quantum superconducting banana recipe xyz123")
        assert miss.grounded is False
        assert miss.citations == ()
        assert "could not find" in miss.answer.lower()

        # 5. Document summarization with citations
        summary = await service.summarize_document("algorithms.md", focus="AVL")
        assert summary.relative_path == "algorithms.md"
        assert summary.citations
        assert any("AVL" in pt for pt in summary.key_points)

        # 6. Multi-document comparison
        comp = await service.compare_documents(["algorithms.md", "networking.md"])
        assert set(comp.documents) == {"algorithms.md", "networking.md"}
        assert comp.citations
        assert comp.differences

        # 7. Incremental refresh: modify one file, delete one file, keep others unchanged
        (docs_dir / "networking.md").write_text(
            "# Computer Networks\n\n## QUIC\nQUIC runs over UDP with built-in TLS 1.3.\n",
            encoding="utf-8",
        )
        (docs_dir / "schedule.xlsx").unlink()

        refresh_reports = await service.refresh_index()
        assert len(refresh_reports) == 1
        ref = refresh_reports[0]
        assert ref.updated == 1
        assert ref.unchanged == 2
        assert ref.removed == 1

        quic_qa = await service.ask("What protocol does QUIC run over?")
        assert quic_qa.grounded is True
        assert any(c.relative_path == "networking.md" for c in quic_qa.citations)

        # 8. Explicit single-document deletion from index (source file on disk untouched)
        deleted = await service.delete_document(file_path=docs_dir / "solver.py")
        assert deleted is True
        assert (docs_dir / "solver.py").is_file()
        remaining = await service.list_documents()
        assert all(d.relative_path != "solver.py" for d in remaining)
    finally:
        await service.stop()
        await db.stop()


@pytest.mark.asyncio
async def test_rag_blocks_sending_personal_documents_to_remote_cloud_provider_by_default(
    tmp_path: Path,
) -> None:
    docs_dir = tmp_path / "private_docs"
    docs_dir.mkdir()
    (docs_dir / "diary.txt").write_text(
        "Personal tax note: keep invoice receipts for five years.",
        encoding="utf-8",
    )

    ai_manager = AIProviderManager()
    remote = _StubRemoteProvider()
    ai_manager.register_provider(remote)
    ai_manager.register_model(
        ModelMetadata(
            provider_id="openai_compatible",
            model_id="cloud-gpt",
            capabilities=remote.capabilities,
        )
    )
    ai_manager.set_default_model("openai_compatible", "cloud-gpt")
    ai_manager.select_model("openai_compatible", "cloud-gpt")

    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "privacy.db"))
    await db.start()
    service = KnowledgeService(
        db,
        KnowledgeConfig(enable_llm_synthesis=True),
        approved_directories=(docs_dir,),
        ai_manager=ai_manager,
        allow_cloud_sensitive_data=False,
    )
    await service.start()
    try:
        await service.index_directory(docs_dir)
        ans = await service.ask("How long should I keep invoice receipts?")
        assert ans.grounded is True
        assert ans.used_llm is False
        assert remote.called is False
        assert any("Blocked sending personal document excerpts" in w for w in ans.warnings)
    finally:
        await service.stop()
        await db.stop()


@pytest.mark.asyncio
async def test_all_9_knowledge_tools_execute_with_policy_and_approval_gates(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()
    (approved / "doc_a.md").write_text(
        "# Doc A\nSQLite WAL improves concurrency.", encoding="utf-8"
    )
    (approved / "doc_b.md").write_text(
        "# Doc B\nSQLite FTS5 enables BM25 search.", encoding="utf-8"
    )

    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "tools.db"))
    await db.start()
    service = KnowledgeService(
        db,
        KnowledgeConfig(enable_llm_synthesis=False),
        approved_directories=(approved,),
    )
    await service.start()

    registry = ToolRegistry()
    for tool in create_knowledge_tools(service):
        registry.register(tool)

    policy = PolicyEngine(PolicyConfig(approved_directories=(approved,)))
    executor = ToolExecutor(registry, policy, require_audit_for_protected=False)
    approver = _ApproveAllHandler()

    try:
        # 1. Outside approved directory is DENIED by PolicyEngine without prompting
        outside_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="knowledge_index_directory",
                arguments={"directory": str(outside)},
            ),
            approval_handler=approver,
        )
        assert outside_res.status is ToolExecutionStatus.DENIED

        # 2. Inside approved directory requires approval and succeeds when approved
        idx_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="knowledge_index_directory",
                arguments={"directory": str(approved)},
            ),
            approval_handler=approver,
        )
        assert idx_res.status is ToolExecutionStatus.SUCCEEDED
        assert idx_res.output["report"]["added"] == 2

        # 3. Read-only status, list, search, ask, summarize, compare run without approval
        for tool_name, args in (
            ("knowledge_status", {}),
            ("knowledge_list_documents", {}),
            ("knowledge_search", {"query": "FTS5 BM25"}),
            ("knowledge_ask", {"question": "What enables BM25 search?"}),
            ("knowledge_summarize_document", {"document": "doc_a.md"}),
            ("knowledge_compare_documents", {"documents": ["doc_a.md", "doc_b.md"]}),
        ):
            res = await executor.execute(ToolInvocationRequest(tool_name=tool_name, arguments=args))
            assert res.status is ToolExecutionStatus.SUCCEEDED, f"{tool_name} failed: {res.error}"

        # 4. Refresh and delete require approval
        ref_res = await executor.execute(
            ToolInvocationRequest(tool_name="knowledge_refresh_index", arguments={}),
            approval_handler=approver,
        )
        assert ref_res.status is ToolExecutionStatus.SUCCEEDED

        del_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="knowledge_delete_document",
                arguments={"file_path": str(approved / "doc_b.md")},
            ),
            approval_handler=approver,
        )
        assert del_res.status is ToolExecutionStatus.SUCCEEDED
        assert del_res.output["deleted"] is True
    finally:
        await service.stop()
        await db.stop()
