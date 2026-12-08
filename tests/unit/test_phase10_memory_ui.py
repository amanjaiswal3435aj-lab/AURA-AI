"""Headless PySide6 UI and end-to-end tests for Phase 10C Memory Dashboard."""

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.memory import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryOrigin,
    MemoryWriteAuthority,
    MemoryWriteRequest,
)
from aura.ui import AsyncBackendBridge, MainWindow


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _pump_until(
    qt_app: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 5.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qt_app.processEvents()
    return predicate()


def test_phase10c_memory_dashboard_review_edit_export_delete_and_screen_fit(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    app = Application(settings, logging.getLogger("test.aura.phase10c.ui"))
    bridge = AsyncBackendBridge(app)
    bridge.start()

    window = MainWindow(bridge, enable_tray=False)
    try:
        # Layout must stay compact so it never overflows standard laptop screens.
        assert window.memory_dashboard.minimumSizeHint().width() <= 800

        # Seed one pending agent proposal and verify it appears for user review.
        async def _seed_pending(_emit) -> str:
            res = await app.memory_service.write_memory(
                MemoryWriteRequest(
                    category=MemoryCategory.PREFERENCE,
                    title="Editor theme",
                    content="User might prefer clean white backgrounds for slides",
                    origin=MemoryOrigin.INFERRED,
                    authority=MemoryWriteAuthority.AGENT_PROPOSAL,
                    confidence=0.72,
                    uncertainty_note="Inferred from recent slide edits",
                    importance=0.8,
                )
            )
            return res.record.memory_id

        seed_h = bridge.submit(_seed_pending)
        assert _pump_until(qt_app, lambda: seed_h.is_done)

        refresh_h = window.refresh_memory_dashboard()
        assert _pump_until(qt_app, lambda: refresh_h.is_done)
        assert window.memory_dashboard.memory_item_count == 1

        window.memory_dashboard.select_memory_row(0)
        selected = window.memory_dashboard.selected_memory_record
        assert selected is not None
        assert selected.approval_status == MemoryApprovalStatus.PENDING_REVIEW

        # 1. User approves the pending inferred memory via MainWindow.
        approve_h = window.review_memory_item(selected.memory_id, approve=True)
        assert _pump_until(qt_app, lambda: approve_h.is_done)
        assert _pump_until(
            qt_app,
            lambda: (
                window.memory_dashboard.memory_item_count == 1
                and window.memory_dashboard._memory_records[0].approval_status
                == MemoryApprovalStatus.APPROVED
            ),
        )

        # 2. User adds an explicit project memory via MainWindow.
        add_h = window.create_memory_item(
            {
                "category": "project",
                "title": "AURA Phase 10",
                "content": "Finish advanced memory dashboard and verify.",
                "importance": 0.9,
                "tags": ("aura", "phase10"),
                "project_key": "aura-ai",
            }
        )
        assert _pump_until(qt_app, lambda: add_h.is_done)
        assert _pump_until(qt_app, lambda: window.memory_dashboard.memory_item_count == 2)

        # 3. User edits the approved preference memory.
        edit_h = window.update_memory_item(
            selected.memory_id,
            {
                "category": "preference",
                "title": "Slide background preference",
                "content": "Always use clean white backgrounds for presentation decks.",
                "importance": 0.95,
                "tags": ("slides", "ui"),
                "project_key": None,
            },
        )
        assert _pump_until(qt_app, lambda: edit_h.is_done)
        assert _pump_until(
            qt_app,
            lambda: any(
                r.title == "Slide background preference"
                for r in window.memory_dashboard._memory_records
            ),
        )

        # 4. User exports approved memories to JSON and Markdown files.
        json_out = tmp_path / "export.json"
        md_out = tmp_path / "export.md"
        exp_json_h = window.export_memory_items("json", str(json_out))
        assert _pump_until(qt_app, lambda: exp_json_h.is_done)
        parsed = json.loads(json_out.read_text(encoding="utf-8"))
        assert parsed["count"] == 2

        exp_md_h = window.export_memory_items("markdown", str(md_out))
        assert _pump_until(qt_app, lambda: exp_md_h.is_done)
        assert "Slide background preference" in md_out.read_text(encoding="utf-8")

        # 5. User deletes one memory permanently.
        del_h = window.delete_memory_item(selected.memory_id)
        assert _pump_until(qt_app, lambda: del_h.is_done)
        assert _pump_until(qt_app, lambda: window.memory_dashboard.memory_item_count == 1)
    finally:
        window.close()
        bridge.stop()

    # 6. Verify remaining approved memory persists across a fresh Application restart.
    app2 = Application(settings, logging.getLogger("test.aura.phase10c.restart"))
    bridge2 = AsyncBackendBridge(app2)
    bridge2.start()
    try:

        async def _verify_cross_session(_emit) -> int:
            hits = await app2.memory_service.retrieve("advanced memory dashboard")
            return len(hits)

        res_box: list[int] = []
        check_h = bridge2.submit(_verify_cross_session, on_succeeded=lambda n: res_box.append(n))
        assert _pump_until(qt_app, lambda: check_h.is_done and len(res_box) == 1)
        assert res_box[0] == 1
    finally:
        bridge2.stop()
