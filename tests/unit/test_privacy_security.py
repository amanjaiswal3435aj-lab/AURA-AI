"""Unit tests for Section 10 privacy_security tools (Items 91-100)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.exceptions import ToolExecutionError
from aura.tools.privacy_security import (
    create_privacy_security_tools,
    is_privacy_incognito_active,
)


@pytest.mark.asyncio
async def test_section10_privacy_security_tools(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    tools = {
        t.metadata.name: t
        for t in create_privacy_security_tools(
            approved_directories=(tmp_path,),
            data_dir=data_dir,
        )
    }
    assert len(tools) == 4

    # Item 99: Privacy / Incognito Pause toggle
    incog = tools["manage_privacy_incognito_mode"]
    assert is_privacy_incognito_active(data_dir) is False
    on_res = await incog.execute(
        incog.input_model(action="enable", reason="Reviewing private credentials")
    )
    assert on_res.active is True
    assert on_res.freeze_screen_context is True
    assert on_res.freeze_background_indexing is True
    assert on_res.freeze_history_logging is True
    assert is_privacy_incognito_active(data_dir) is True

    off_res = await incog.execute(incog.input_model(action="disable"))
    assert off_res.active is False and is_privacy_incognito_active(data_dir) is False

    # Items 91, 92, 93: Approval-gated webcam/mic/screen/cloud egress + .env/SSH file block
    guard = tools["guard_media_and_egress_capture"]
    engine = PolicyEngine(PolicyConfig(approved_directories=(tmp_path,)))
    pol_res = engine.evaluate(
        guard.metadata,
        {
            "action": "activate_webcam",
            "destination": "local_preview",
            "purpose": "test",
        },
    )
    assert pol_res.decision is not PolicyDecisionKind.ALLOW

    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_KEY=abc\n", encoding="utf-8")
    with pytest.raises(ToolExecutionError, match="Blocked sensitive credential"):
        await guard.execute(
            guard.input_model(
                action="transmit_file_to_cloud",
                destination="https://api.example.com/upload",
                file_path=str(env_file),
                purpose="backup",
            )
        )

    notes_file = tmp_path / "study_notes.md"
    notes_file.write_text("# AVL Trees\n", encoding="utf-8")
    ok_tx = await guard.execute(
        guard.input_model(
            action="transmit_file_to_cloud",
            destination="https://api.example.com/upload",
            file_path=str(notes_file),
            purpose="sync study notes",
        )
    )
    assert ok_tx.authorized is True and len(ok_tx.audit_receipt_id) == 12

    # Item 94: Automatic secret & PII redaction
    redactor = tools["redact_sensitive_payload"]
    r_res = await redactor.execute(
        redactor.input_model(
            text=(
                "Token sk-1234567890abcdefghijklmnop for user aman@example.com "
                "from 192.168.1.42 call +1 555-234-5678"
            )
        )
    )
    assert r_res.secrets_redacted is True
    assert r_res.pii_replacements_count == 3
    assert "[REDACTED]" in r_res.redacted_text
    assert "[REDACTED_EMAIL]" in r_res.redacted_text
    assert "[REDACTED_IP]" in r_res.redacted_text
    assert "[REDACTED_PHONE]" in r_res.redacted_text

    # Item 96: SHA-256 hash-chained tamper-evident audit ledger
    audit = tools["manage_tamper_evident_audit"]
    e1 = await audit.execute(
        audit.input_model(
            action="append_event",
            event_kind="tool_execution",
            tool_name="write_text_file",
            decision="allow",
            target=str(notes_file),
            summary="Created study notes with api_key=sk-1234567890abcdefghij",
        )
    )
    assert e1.total_entries == 1 and "[REDACTED]" in e1.entries[0].summary

    e2 = await audit.execute(
        audit.input_model(
            action="append_event",
            event_kind="permission_decision",
            tool_name="guard_media_and_egress_capture",
            decision="require_approval",
            target="activate_webcam",
            summary="Prompted user before webcam access",
        )
    )
    assert e2.total_entries == 2

    verified = await audit.execute(audit.input_model(action="verify_chain"))
    assert verified.chain_valid is True and verified.total_entries == 2

    # Tamper with line 1 and confirm hash-chain detection catches sequence 1
    ledger = Path(verified.ledger_path)
    raw_lines = ledger.read_text(encoding="utf-8").splitlines()
    tampered_obj = json.loads(raw_lines[0])
    tampered_obj["decision"] = "deny"
    raw_lines[0] = json.dumps(tampered_obj)
    ledger.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    tamper_check = await audit.execute(audit.input_model(action="verify_chain"))
    assert tamper_check.chain_valid is False
    assert tamper_check.tampered_sequence == 1
