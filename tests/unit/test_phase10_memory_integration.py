"""Integration tests for Phase 10B MemoryService, Settings, and cross-session retrieval."""

import logging
from pathlib import Path

import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState
from aura.memory import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryOrigin,
    MemoryWriteAuthority,
    MemoryWriteRequest,
)
from aura.memory.tools import memory_propose, memory_search, memory_summarize


@pytest.mark.asyncio
async def test_phase10b_settings_and_application_wires_memory_service(tmp_path: Path) -> None:
    db_path = tmp_path / "aura.db"
    settings = Settings(
        data_dir=tmp_path,
        database_path=db_path,
        memory_working_ttl_hours=12,
        memory_min_auto_confidence=0.9,
        memory_default_retrieval_limit=5,
        memory_enable_auto_expiration=True,
    )
    mem_cfg = settings.to_memory_config()
    assert mem_cfg.retention.working_ttl_hours == 12
    assert mem_cfg.retention.min_auto_confidence == 0.9
    assert mem_cfg.default_retrieval_limit == 5

    app = Application(settings=settings, logger=logging.getLogger("aura.test.phase10b"))
    await app.start()
    try:
        assert app.state is LifecycleState.RUNNING
        assert app.memory_service is not None
        assert app.memory_service.is_started

        write_res = await app.memory_service.write_memory(
            MemoryWriteRequest(
                category=MemoryCategory.PREFERENCE,
                title="Preferred shell",
                content="Use PowerShell on Windows 11",
                origin=MemoryOrigin.EXPLICIT_USER,
                authority=MemoryWriteAuthority.USER_DIRECT,
                importance=0.85,
            )
        )
        assert write_res.created is True
        assert write_res.record.approval_status == MemoryApprovalStatus.APPROVED

        prop = await memory_propose(
            app.memory_service,
            category="semantic",
            title="Tentative inference",
            content="User might prefer dark theme everywhere",
            confidence=0.6,
            uncertainty_note="Single session observation",
        )
        assert prop["approval_status"] == "pending_review"
        assert prop["requires_user_review"] is True

        ctx_block = await app.memory_service.build_context_block("PowerShell Windows")
        assert "Use PowerShell on Windows 11" in ctx_block
        assert "dark theme everywhere" not in ctx_block

        search_out = await memory_search(app.memory_service, query="PowerShell")
        assert search_out["count"] == 1
        assert search_out["items"][0]["title"] == "Preferred shell"

        sum_out = await memory_summarize(app.memory_service, category="preference")
        assert sum_out["approved_count"] == 1
    finally:
        await app.shutdown()

    app2 = Application(settings=settings, logger=logging.getLogger("aura.test.phase10b.2"))
    await app2.start()
    try:
        hits = await app2.memory_service.retrieve("PowerShell")
        assert len(hits) == 1
        assert hits[0].record.content == "Use PowerShell on Windows 11"
    finally:
        await app2.shutdown()
