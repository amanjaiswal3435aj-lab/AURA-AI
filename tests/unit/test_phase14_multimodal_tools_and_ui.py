"""Unit & UI tests for Phase 14C multimodal tools, VisionView, and MainWindow."""

from __future__ import annotations

import logging
import struct
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.multimodal import MultimodalEngine
from aura.tools.contracts import ToolExecutionStatus, ToolInvocationRequest
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.widgets.vision_view import VisionView


def _qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _sample_png(width: int = 320, height: int = 200) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\xaeB`\x82"
    return sig + ihdr + iend


@pytest.mark.asyncio
async def test_phase14c_application_registers_66_tools_and_executes_multimodal_tools(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    png = _sample_png(800, 600)
    img_path = approved / "screen_error.png"
    img_path.write_bytes(png)
    pdf_path = approved / "guide.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n" + png + b"\n%%EOF\n")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.phase14c"))
    await app.start()
    try:
        names = {m.name for m in app.tool_registry.list_metadata()}
        assert len(names) == 72
        for expected in (
            "multimodal_analyze_image",
            "multimodal_analyze_screenshot",
            "multimodal_analyze_pdf_page",
            "multimodal_voice_image_workflow",
            "multimodal_approve_fix_action",
        ):
            assert expected in names

        # 1. Read-only approved image QA succeeds through ToolExecutor
        img_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_image",
                arguments={"file_path": str(img_path), "prompt": "What is in this image?"},
            )
        )
        assert img_res.status is ToolExecutionStatus.SUCCEEDED
        assert img_res.output is not None
        assert img_res.output["allowed"] is True
        assert img_res.output["provider_locality"] == "local"

        # 2. Unauthorized screenshot is denied cleanly
        unauth_shot = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_screenshot",
                arguments={
                    "prompt": "Explain the error shown on my screen.",
                    "authorized": False,
                    "screenshot_path": str(img_path),
                },
            )
        )
        assert unauth_shot.status is ToolExecutionStatus.SUCCEEDED
        assert unauth_shot.output is not None
        assert unauth_shot.output["allowed"] is False

        # 3. Authorized screenshot explains error and proposes approval-gated fix
        auth_shot = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_screenshot",
                arguments={
                    "prompt": "Explain the error shown on my screen.",
                    "authorized": True,
                    "screenshot_path": str(img_path),
                    "window_title": "VS Code Terminal",
                },
            )
        )
        assert auth_shot.status is ToolExecutionStatus.SUCCEEDED
        assert auth_shot.output is not None
        assert auth_shot.output["allowed"] is True
        assert auth_shot.output["error_count"] >= 1
        fix_ids = auth_shot.output["proposed_fix_ids"]
        assert len(fix_ids) == 1

        # 4. PDF page analysis tool preserves page provenance
        pdf_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_pdf_page",
                arguments={
                    "pdf_path": str(pdf_path),
                    "page_number": 1,
                    "prompt": "Describe the diagram on page 1.",
                },
            )
        )
        assert pdf_res.status is ToolExecutionStatus.SUCCEEDED
        assert pdf_res.output is not None
        assert pdf_res.output["allowed"] is True
        assert "page=1" in pdf_res.output["input_scope"]

        # 5. Voice+image workflow tool returns spoken summary
        vi_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_voice_image_workflow",
                arguments={
                    "voice_transcript": "Explain the error shown on my screen.",
                    "file_path": str(img_path),
                    "is_screenshot": True,
                    "authorized": True,
                },
            )
        )
        assert vi_res.status is ToolExecutionStatus.SUCCEEDED
        assert vi_res.output is not None
        assert vi_res.output["allowed"] is True
        assert vi_res.output["spoken_summary"]

        # 6. Proposed fix tool fails closed without approval=True and succeeds with approval=True
        fix_tool = app.tool_registry.get("multimodal_approve_fix_action")
        unapp_fix = await fix_tool.execute(
            fix_tool.input_model(action_id=fix_ids[0], approved=False)
        )
        assert unapp_fix.allowed is False
        assert unapp_fix.status == "approval_required"

        app_fix = await fix_tool.execute(fix_tool.input_model(action_id=fix_ids[0], approved=True))
        assert app_fix.allowed is True
        assert app_fix.status == "approved_and_executed"
    finally:
        await app.shutdown()


def test_phase14c_vision_view_and_main_window_end_to_end(tmp_path: Path) -> None:
    app_qt = _qapp()
    approved = tmp_path / "workspace"
    approved.mkdir()
    img_path = approved / "screen.png"
    img_path.write_bytes(_sample_png(640, 400))

    standalone = VisionView()
    standalone.sync_from_engine(MultimodalEngine(approved_directories=(approved,)))
    assert "1 local / 0 cloud providers" in standalone._provider_status_label.text()
    standalone.deleteLater()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.phase14c.mw"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:

        def _wait_until(predicate, timeout_s: float = 5.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                app_qt.processEvents()
                if predicate():
                    return
                time.sleep(0.02)
            raise AssertionError("Timed out waiting for MainWindow VisionView update.")

        _wait_until(lambda: bridge.is_running)
        window.select_page("vision")
        _wait_until(
            lambda: (
                "1 local / 0 cloud providers" in window.vision_view._provider_status_label.text()
            )
        )

        window.vision_view._task_combo.setCurrentText("screenshot_understanding")
        window.vision_view._file_input.setText(str(img_path))
        window.vision_view._prompt_input.setText("Explain the error shown on my screen.")
        window.vision_view._auth_checkbox.setChecked(True)
        window.vision_view._analyze_button.click()

        _wait_until(lambda: window.vision_view.pending_fix_count == 1)
        assert window.vision_view._approve_fix_button.isEnabled() is True
        assert "Detected Errors:" in window.vision_view._output_box.toPlainText()

        window.vision_view._approve_fix_button.click()
        _wait_until(lambda: window.vision_view.pending_fix_count == 0)
        assert window.vision_view.audit_row_count >= 2
    finally:
        window.close()
        window.deleteLater()
        app_qt.processEvents()
        bridge.stop()
