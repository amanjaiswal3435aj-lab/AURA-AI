"""Unit tests for Section 8 communication tools (Items 77, 79, 80)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.communication import create_communication_tools
from aura.tools.exceptions import ToolExecutionError


@pytest.mark.asyncio
async def test_section8_communication_tools(tmp_path: Path) -> None:
    tools = {
        t.metadata.name: t
        for t in create_communication_tools(
            approved_directories=(tmp_path,),
            data_dir=tmp_path / "data",
        )
    }
    assert len(tools) == 3

    # Item 77: Attachment & link safety scanner
    scanner = tools["scan_attachment_and_links_safety"]

    clean_pdf = tmp_path / "syllabus.pdf"
    clean_pdf.write_bytes(b"%PDF-1.4\n")
    ok_res = await scanner.execute(
        scanner.input_model(
            file_path=str(clean_pdf),
            urls=("https://docs.python.org/3/",),
        )
    )
    assert ok_res.safe_to_open is True and ok_res.risk_verdict == "safe"

    disguised_zip = tmp_path / "notes.zip"
    with zipfile.ZipFile(disguised_zip, "w") as zf:
        zf.writestr("invoice.pdf.exe", b"MZ")

    bad_res = await scanner.execute(
        scanner.input_model(
            file_path=str(disguised_zip),
            message_text="Verify account at http://xn--pple-43d.com/login now!",
        )
    )
    assert bad_res.safe_to_open is False
    assert bad_res.risk_verdict == "high_risk"
    assert bad_res.urls_scanned == 1
    assert len(bad_res.findings) >= 3

    # Item 79: Reusable message templates
    tpl = tools["manage_message_templates"]
    saved = await tpl.execute(
        tpl.input_model(
            action="save_template",
            template_name="project_outreach",
            subject_template="Collaboration on {project_name}",
            body_template="Hi {recipient}, sharing notes for {project_name}.",
        )
    )
    assert saved.templates[0].required_variables == ("project_name", "recipient")

    with pytest.raises(ToolExecutionError, match="recipient"):
        await tpl.execute(
            tpl.input_model(
                action="render_template",
                template_name="project_outreach",
                variables={"project_name": "AURA"},
            )
        )

    rendered = await tpl.execute(
        tpl.input_model(
            action="render_template",
            template_name="project_outreach",
            variables={"project_name": "AURA {v1}", "recipient": "Aman"},
        )
    )
    assert rendered.rendered_subject == "Collaboration on AURA {v1}"
    assert rendered.rendered_body == "Hi Aman, sharing notes for AURA {v1}."

    # Item 80: Consent-gated live call & transcription controller
    call_tool = tools["manage_live_call_session"]
    engine = PolicyEngine(PolicyConfig())
    decision = engine.evaluate(
        call_tool.metadata,
        {"action": "join_call", "participant_consent_confirmed": True},
    )
    assert decision.decision is not PolicyDecisionKind.ALLOW

    with pytest.raises(ToolExecutionError, match="participant_consent_confirmed"):
        await call_tool.execute(
            call_tool.input_model(
                action="start_live_transcription",
                meeting_title="Design Sync",
                participant_consent_confirmed=False,
            )
        )

    started = await call_tool.execute(
        call_tool.input_model(
            action="start_live_transcription",
            meeting_title="Design Sync",
            meeting_url="https://meet.example.com/abc-defg-hij",
            participants=("Aman", "Varun"),
            participant_consent_confirmed=True,
        )
    )
    assert started.active is True and started.participant_consent_confirmed is True

    stopped = await call_tool.execute(call_tool.input_model(action="stop_session"))
    assert stopped.active is False
