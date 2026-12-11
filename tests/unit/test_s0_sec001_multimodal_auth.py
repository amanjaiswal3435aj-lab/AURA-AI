"""Stage 0 (SEC-001) security regression tests for multimodal screenshot authorization."""

from __future__ import annotations

import logging
import struct
from pathlib import Path

import pytest

from aura.agent.policy import SENSITIVE_LOCAL_DATA_TOOLS, ApprovalDecision, ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools.contracts import (
    ToolExecutionStatus,
    ToolInvocationRequest,
    is_current_execution_approved,
)


def _sample_png(width: int = 320, height: int = 200) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\xaeB`\x82"
    return sig + ihdr + iend


class _VerifiedApproveHandler:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            decided_by="security_test_user",
            note="Explicitly approved in SEC-001 test.",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


def test_sec001_screenshot_tools_classified_as_sensitive_local_data() -> None:
    assert "multimodal_analyze_screenshot" in SENSITIVE_LOCAL_DATA_TOOLS
    assert "multimodal_voice_image_workflow" in SENSITIVE_LOCAL_DATA_TOOLS


@pytest.mark.asyncio
async def test_sec001_screenshot_tools_cannot_self_authorize_and_require_approval(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    img_ok = approved / "screen.png"
    img_ok.write_bytes(_sample_png())
    img_outside = outside / "secret.png"
    img_outside.write_bytes(_sample_png())

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.s0.sec001"))
    await app.start()
    try:
        # 1. Caller/LLM cannot pass authorized=True (strict schema rejects unknown field)
        for tool_name, bad_args in (
            (
                "multimodal_analyze_screenshot",
                {"prompt": "Read screen", "authorized": True, "screenshot_path": str(img_ok)},
            ),
            (
                "multimodal_voice_image_workflow",
                {
                    "voice_transcript": "Read screen",
                    "file_path": str(img_ok),
                    "is_screenshot": True,
                    "authorized": True,
                },
            ),
        ):
            bad_res = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=bad_args)
            )
            assert bad_res.status is not ToolExecutionStatus.SUCCEEDED
            assert bad_res.output is None
            assert bad_res.error is not None
            assert "authorized" in bad_res.error

        # 2. Without ApprovalHandler, both screenshot tools fail closed with APPROVAL_REQUIRED
        shot_unapproved = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_screenshot",
                arguments={"prompt": "Read screen", "screenshot_path": str(img_ok)},
            )
        )
        assert shot_unapproved.status is ToolExecutionStatus.APPROVAL_REQUIRED

        vi_unapproved = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_voice_image_workflow",
                arguments={
                    "voice_transcript": "Read screen",
                    "file_path": str(img_ok),
                    "is_screenshot": True,
                },
            )
        )
        assert vi_unapproved.status is ToolExecutionStatus.APPROVAL_REQUIRED

        # 3. PolicyEngine denies unapproved paths BEFORE approval prompt
        approver = _VerifiedApproveHandler()
        for tool_name, path_args in (
            (
                "multimodal_analyze_screenshot",
                {"prompt": "Read outside", "screenshot_path": str(img_outside)},
            ),
            (
                "multimodal_voice_image_workflow",
                {
                    "voice_transcript": "Read outside",
                    "file_path": str(img_outside),
                    "is_screenshot": True,
                },
            ),
            (
                "multimodal_voice_image_workflow",
                {
                    "voice_transcript": "Read outside local",
                    "file_path": str(img_outside),
                    "is_screenshot": False,
                },
            ),
        ):
            denied_path = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=path_args),
                approval_handler=approver,
            )
            assert denied_path.status is ToolExecutionStatus.DENIED
        assert len(approver.requests) == 0

        # 4. Direct tool.execute() bypassing ToolExecutor still fails closed
        assert is_current_execution_approved() is False
        shot_tool = app.tool_registry.get("multimodal_analyze_screenshot")
        direct_shot = await shot_tool.execute(
            shot_tool.input_model(prompt="Bypass attempt", screenshot_path=str(img_ok))
        )
        assert direct_shot.allowed is False
        assert direct_shot.status == "denied"

        vi_tool = app.tool_registry.get("multimodal_voice_image_workflow")
        direct_vi = await vi_tool.execute(
            vi_tool.input_model(
                voice_transcript="Bypass attempt",
                file_path=str(img_ok),
                is_screenshot=True,
            )
        )
        assert direct_vi.allowed is False
        assert direct_vi.status == "denied"

        # 5. Verified ApprovalHandler authorizes execution and resets ContextVar afterwards
        shot_ok = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_analyze_screenshot",
                arguments={"prompt": "Explain error", "screenshot_path": str(img_ok)},
            ),
            approval_handler=approver,
        )
        assert shot_ok.status is ToolExecutionStatus.SUCCEEDED
        assert shot_ok.output is not None and shot_ok.output["allowed"] is True
        assert is_current_execution_approved() is False

        vi_ok = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_voice_image_workflow",
                arguments={
                    "voice_transcript": "Explain error",
                    "file_path": str(img_ok),
                    "is_screenshot": True,
                },
            ),
            approval_handler=approver,
        )
        assert vi_ok.status is ToolExecutionStatus.SUCCEEDED
        assert vi_ok.output is not None and vi_ok.output["allowed"] is True
        assert len(approver.requests) == 2
        assert is_current_execution_approved() is False

        # 6. Non-screenshot local approved file in voice+image workflow works read-only
        vi_local = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="multimodal_voice_image_workflow",
                arguments={
                    "voice_transcript": "Describe image",
                    "file_path": str(img_ok),
                    "is_screenshot": False,
                },
            )
        )
        assert vi_local.status is ToolExecutionStatus.SUCCEEDED
        assert vi_local.output is not None and vi_local.output["allowed"] is True
    finally:
        await app.shutdown()
