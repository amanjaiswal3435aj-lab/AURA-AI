"""Unit tests for vault_ops (AES-256-GCM vault) and upgraded search_files date/ext filters."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.exceptions import ToolExecutionError
from aura.tools.filesystem import SearchFilesInput, SearchFilesTool
from aura.tools.vault_ops import (
    create_vault_ops_tools,
    decrypt_vault_blob,
    encrypt_bytes_to_vault_blob,
)


def test_vault_aes_gcm_roundtrip_and_tamper_detection() -> None:
    payload = b"Top secret tax return PDF bytes"
    blob = encrypt_bytes_to_vault_blob(
        payload,
        passphrase="Strong-Password-2026!",
        original_name="tax_2026.pdf",
        iterations=100_000,
    )
    recovered, meta = decrypt_vault_blob(blob, passphrase="Strong-Password-2026!")
    assert recovered == payload
    assert meta["original_name"] == "tax_2026.pdf"

    with pytest.raises(ToolExecutionError, match="incorrect passphrase"):
        decrypt_vault_blob(blob, passphrase="Wrong-Password-2026!")

    tampered = bytearray(blob)
    tampered[-1] ^= 0xFF
    with pytest.raises(ToolExecutionError, match="tampered"):
        decrypt_vault_blob(bytes(tampered), passphrase="Strong-Password-2026!")


@pytest.mark.asyncio
async def test_vault_tools_lock_list_unlock_and_policy(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    vault_dir = tmp_path / "vault"
    docs_dir.mkdir()

    secret_file = docs_dir / "private_notes.txt"
    secret_file.write_text("Personal banking notes", encoding="utf-8")

    tools = {
        t.metadata.name: t
        for t in create_vault_ops_tools(
            approved_directories=(docs_dir,),
            vault_directory=vault_dir,
        )
    }
    assert len(tools) == 3

    locked = await tools["vault_lock_file"].execute(
        tools["vault_lock_file"].input_model(
            source_path=str(secret_file),
            passphrase="MyVaultPassphrase123",
            remove_original=True,
        )
    )
    assert locked.original_removed is True
    assert not secret_file.exists()
    assert Path(locked.vault_file_path).exists()

    listed = await tools["vault_list_files"].execute(tools["vault_list_files"].input_model())
    assert listed.count == 1
    assert listed.items[0].original_name == "private_notes.txt"

    restored_path = docs_dir / "restored_notes.txt"
    unlocked = await tools["vault_unlock_file"].execute(
        tools["vault_unlock_file"].input_model(
            vault_filename=locked.vault_filename,
            passphrase="MyVaultPassphrase123",
            output_path=str(restored_path),
        )
    )
    assert unlocked.original_name == "private_notes.txt"
    assert restored_path.read_text(encoding="utf-8") == "Personal banking notes"

    # Policy checks: list is ALLOW, lock/unlock REQUIRE_APPROVAL, unapproved path is DENY
    policy = PolicyEngine(PolicyConfig(approved_directories=(docs_dir,)))
    assert (
        policy.evaluate(tools["vault_list_files"].metadata, {}).decision is PolicyDecisionKind.ALLOW
    )
    assert (
        policy.evaluate(
            tools["vault_lock_file"].metadata,
            {"source_path": str(restored_path), "passphrase": "MyVaultPassphrase123"},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        policy.evaluate(
            tools["vault_unlock_file"].metadata,
            {
                "vault_filename": locked.vault_filename,
                "passphrase": "MyVaultPassphrase123",
                "output_path": str(tmp_path / "unapproved.txt"),
            },
        ).decision
        is PolicyDecisionKind.DENY
    )


@pytest.mark.asyncio
async def test_search_files_date_extension_and_sort_filters(tmp_path: Path) -> None:
    recent_pdf = tmp_path / "lecture_notes.pdf"
    old_pdf = tmp_path / "old_archive.pdf"
    recent_txt = tmp_path / "todo.txt"
    recent_pdf.write_bytes(b"%PDF-1.4 recent")
    old_pdf.write_bytes(b"%PDF-1.4 old")
    recent_txt.write_text("Buy milk", encoding="utf-8")

    # Backdate old_pdf by 30 days
    old_ts = time.time() - (30 * 86400)
    os.utime(old_pdf, (old_ts, old_ts))

    tool = SearchFilesTool(approved_directories=(tmp_path,))
    out = await tool.execute(
        SearchFilesInput(
            directory=str(tmp_path),
            extension="pdf",
            modified_after="7d",
            sort_by="modified_desc",
        )
    )
    assert len(out.matches) == 1
    assert out.matches[0].name == "lecture_notes.pdf"
    assert out.matches[0].modified_utc is not None

    # Empty query without any filter must still fail validation
    with pytest.raises(ValidationError):
        SearchFilesInput(query="")
