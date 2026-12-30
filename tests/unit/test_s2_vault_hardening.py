"""Section 2.1 (SEC-002) hardening regression tests for LocalEncryptedTokenVault."""

from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import sys
from pathlib import Path

import pytest

from aura.integrations.contracts import IntegrationProviderId
from aura.integrations.vault import LocalEncryptedTokenVault


def test_dpapi_vault_roundtrip_tamper_and_missing_secret_fail_closed(tmp_path: Path) -> None:
    vault = LocalEncryptedTokenVault(tmp_path)
    secret = "gho_Sec002HardeningToken9876543210"
    token_id = vault.store_token(
        IntegrationProviderId.GITHUB,
        secret,
        ("public_repo:read",),
    )

    raw_disk = vault.vault_file.read_text(encoding="utf-8")
    assert secret not in raw_disk
    disk_data = json.loads(raw_disk)
    if sys.platform == "win32":
        assert disk_data[token_id]["encrypted_secret"]["scheme"] == "win32_dpapi"
        assert not (tmp_path / ".vault.key").exists()

    reloaded = LocalEncryptedTokenVault(tmp_path)
    assert reloaded.get_access_token(token_id) == secret
    assert reloaded.has_active_token("tok-nonexistent") is False
    assert reloaded.get_access_token("tok-nonexistent") is None
    assert reloaded.has_active_token(None) is False
    assert reloaded.get_access_token(None) is None

    # Tampering with ciphertext must fail closed and return None
    raw_blob = bytearray(base64.b64decode(disk_data[token_id]["encrypted_secret"]["blob"]))
    raw_blob[-1] ^= 0xFF
    disk_data[token_id]["encrypted_secret"]["blob"] = base64.b64encode(bytes(raw_blob)).decode(
        "ascii"
    )
    vault.vault_file.write_text(json.dumps(disk_data), encoding="utf-8")

    tampered = LocalEncryptedTokenVault(tmp_path)
    assert tampered.get_access_token(token_id) is None

    assert tampered.revoke_token(token_id) is True
    assert tampered.has_active_token(token_id) is False
    assert tampered.get_access_token(token_id) is None


@pytest.mark.parametrize(
    "payload",
    [
        b'{"tok-1": {"provider_id": ',
        b'["not-an-object"]',
        b"null",
        b"\x00\xff\xfe\x80\x81corrupt",
    ],
)
def test_corrupt_vault_files_are_quarantined_and_fail_closed(
    tmp_path: Path,
    payload: bytes,
) -> None:
    (tmp_path / "tokens.vault.json").write_bytes(payload)
    vault = LocalEncryptedTokenVault(tmp_path)
    assert vault.corrupt_backup_path is not None
    assert vault.corrupt_backup_path.is_file()
    assert vault.list_active_token_ids() == ()
    assert vault.has_active_token("tok-1") is False
    assert vault.get_access_token("tok-1") is None


def test_malformed_non_dict_entries_fail_closed_without_crashing(tmp_path: Path) -> None:
    (tmp_path / "tokens.vault.json").write_text(
        json.dumps({"tok-str": "corrupt", "tok-null": None, "tok-list": [1, 2]}),
        encoding="utf-8",
    )
    vault = LocalEncryptedTokenVault(tmp_path)
    for bad_id in ("tok-str", "tok-null", "tok-list"):
        assert vault.has_active_token(bad_id) is False
        assert vault.get_access_token(bad_id) is None
        assert vault.revoke_token(bad_id) is False
    assert vault.list_active_token_ids() == ()


def test_persist_fsyncs_before_replace_and_retries_transient_windows_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = LocalEncryptedTokenVault(tmp_path)
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace
    replace_attempts = 0

    def _spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal replace_attempts
        replace_attempts += 1
        if replace_attempts < 3:
            raise PermissionError("Simulated Windows lock")
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    monkeypatch.setattr(os, "replace", _flaky_replace)

    token_id = vault.store_token(
        IntegrationProviderId.GITHUB, "gho_retry_secret", ("public_repo:read",)
    )
    assert events == ["fsync", "replace"]
    assert replace_attempts == 3
    assert vault.get_access_token(token_id) == "gho_retry_secret"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tokens.vault.json"]


def test_store_and_revoke_rollback_in_memory_state_when_persist_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = LocalEncryptedTokenVault(tmp_path)
    existing_id = vault.store_token(
        IntegrationProviderId.GITHUB, "gho_existing_secret", ("public_repo:read",)
    )

    def _fail_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError("Simulated disk full")

    monkeypatch.setattr(os, "replace", _fail_replace)

    with pytest.raises(OSError, match="Simulated disk full"):
        vault.store_token(IntegrationProviderId.GITHUB, "gho_new_secret", ("public_repo:read",))
    assert vault.list_active_token_ids() == (existing_id,)

    with pytest.raises(OSError, match="Simulated disk full"):
        vault.revoke_token(existing_id)
    assert vault.has_active_token(existing_id) is True
    assert vault.get_access_token(existing_id) == "gho_existing_secret"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tokens.vault.json"]


def test_concurrent_multithreaded_store_and_read_stress(tmp_path: Path) -> None:
    vault = LocalEncryptedTokenVault(tmp_path)

    def _worker(tid: int) -> list[tuple[str, str]]:
        created: list[tuple[str, str]] = []
        for idx in range(10):
            secret = f"gho_thread_{tid}_item_{idx}_secret"
            token_id = vault.store_token(
                IntegrationProviderId.GITHUB,
                secret,
                ("public_repo:read",),
            )
            assert vault.get_access_token(token_id) == secret
            created.append((token_id, secret))
        return created

    all_created: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for batch in [fut.result() for fut in [pool.submit(_worker, t) for t in range(4)]]:
            all_created.extend(batch)

    assert len(all_created) == 40
    assert len(vault.list_active_token_ids()) == 40
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tokens.vault.json"]

    reloaded = LocalEncryptedTokenVault(tmp_path)
    for token_id, secret in all_created:
        assert reloaded.get_access_token(token_id) == secret
